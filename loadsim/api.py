"""REST API 与 Web UI（FR-14）。

前缀 /api/v1，JSON 传输，时间 ISO 8601 带时区，耗时微秒整数。

访问控制：
* 默认监听 0.0.0.0，供局域网终端浏览器访问；
* 口令模式：浏览器登录后使用 HttpOnly 会话 Cookie，写操作校验 CSRF；
* 令牌模式：脚本 / CLI 使用 ``Authorization: Bearer <token>``；
* 仅本机调试时可关闭认证（mode=none）。
"""

import json
import mimetypes
import os
import socket
import ssl
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__, yamlite
from . import units
from .analysis import METRIC_LABELS, SERIES_WINDOWS, compare_table, segment_stats, series
from .auth import (
    AuthManager,
    clear_cookie_header,
    cookie_header,
    csrf_cookie_header,
)
from .errors import HTTP_STATUS, ErrorCode, LoadsimError
from .jobs import JobManager
from .logutil import get_logger
from .util import from_iso, is_loopback, now_iso, to_iso

WEB_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")
MAX_BODY = 8 * 1024 * 1024
SESSION_COOKIE = "loadsim_session"
UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
#: 只读账号（viewer）也能做的“写”接口：退出登录、改自己的口令
WRITE_EXEMPT = ("/api/v1/auth/logout", "/api/v1/auth/password")
PUBLIC_API = ("/api/v1/health", "/api/v1/auth/login", "/api/v1/auth/status",
              "/api/v1/version", "/api/v1/tls")


def _whole_run_window(store, run_id, metric, task_id=None):
    """“全程”粒度的窗口长度：从该运行首批采样到结束时刻，最少 5 分钟。

    前端正常会自己算好 window_sec 传上来；这里兜住“只传 window=all”的调用方
    （老缓存页面、脚本、监控），否则会退回“取 50 万条再抽稀”的老路径——
    6 天窗口要 3 秒，而且点数不准。
    """
    from .analysis import series_end

    end = series_end(store, run_id)
    first = None
    try:
        first, _last = store.sample_range(run_id, metric, task_id)
    except Exception:                                            # noqa: BLE001
        first = None
    if not first:
        try:
            run = store.get_run(run_id) or {}
            start = run.get("start_ts") or run.get("start_unix")
            if start is not None:
                from datetime import datetime
                first = float(start)
            else:
                first = end - 300.0
        except Exception:                                        # noqa: BLE001
            first = end - 300.0
    return max(300, int(round(float(end) - float(first))))


#: 自定义文本块可插入的位置（封面后 / 各章后 / 全文末尾）
_TEMPLATE_POSITION_LABELS = {
    "cover": "封面之后（测试概述之前）",
    "hardware": "本服务器主要配置情况 之后",
    "config": "本次模拟负载的配置详情 之后",
    "periods": "分时段业务表现与 CPU 运行主频 之后",
    "freq_stats": "CPU 主频变化统计分析 之后",
    "freq_corr": "耗时与主频关联性分析 之后",
    "curves_live": "实时曲线 之后",
    "curves_res": "资源利用率曲线 之后",
    "overhead": "软件自身开销附录 之后",
    "end": "全文末尾（报告结束之前）",
}


def _template_positions(ctx):
    labels = dict(ctx.exports.REPORT_SECTIONS)
    items = [("cover", _TEMPLATE_POSITION_LABELS["cover"])]
    for key, label in ctx.exports.REPORT_SECTIONS:
        items.append((key, _TEMPLATE_POSITION_LABELS.get(key, label + " 之后")))
    items.append(("end", _TEMPLATE_POSITION_LABELS["end"]))
    return items


def _run_compare(ctx, run_id, ranges, job):
    """在后台线程里逐段统计，边做边汇报进度。"""
    from .analysis import ensure_unit_bins, segment_stats

    total = len(ranges) or 1
    job.report(1.0, "正在准备统计缓存", "首次统计该任务需要汇总历史业务单元数据，请稍候")
    ensure_unit_bins(ctx.store, run_id,
                     progress=lambda frac, bins, tid: job.report(
                         1.0 + 24.0 * (frac or 0), "正在准备统计缓存",
                         "已汇总 %d 个 5 分钟格（%s）" % (bins, tid)),
                     should_stop=job.should_stop)
    items = []
    for idx, (s_val, e_val) in enumerate(ranges):
        if job.should_stop():
            return {"items": items, "stopped": True}
        base = 25.0 + 75.0 * idx / total
        job.report(base, "正在统计时间段 %d/%d" % (idx + 1, total),
                   "单元数、平均耗时、P95、吞吐与成功率")
        stats = segment_stats(ctx.store, run_id, None, s_val, e_val, with_resources=False)
        stats["index"] = idx + 1
        stats["name"] = "时间段 %d" % (idx + 1)
        items.append(stats)
        job.report(25.0 + 75.0 * (idx + 1) / total,
                   "已完成时间段 %d/%d" % (idx + 1, total), "")
    return {"items": items}


class ApiContext(object):
    def __init__(self, runtime, store, export_service, base_config, token="", auth=None,
                 examples_dir="", jobs=None):
        self.runtime = runtime
        self.store = store
        self.exports = export_service
        self.base = base_config
        api_cfg = dict((base_config or {}).get("api") or {})
        if token:
            api_cfg["token"] = token
        self.token = api_cfg.get("token") or ""
        self.auth = auth or AuthManager(api_cfg, (base_config or {}).get("data_dir") or ".")
        self.examples_dir = examples_dir or _default_examples_dir()
        self.live_collector = None
        self.live_sample = None
        self.live_ts = 0.0
        #: 异步作业（多时间段对比等），由守护进程注入；单独构造时自建一个
        self.jobs = jobs if jobs is not None else JobManager()


def _default_examples_dir():
    candidates = [
        os.path.join(os.path.dirname(WEB_ROOT), "examples"),
        "/usr/share/doc/loadsim/examples",
        os.path.join(os.getcwd(), "examples"),
    ]
    for path in candidates:
        if os.path.isdir(path):
            return path
    return ""


def _json_bytes(payload, status=200):
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    return status, body


def _parse_ts(value, default=None):
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        return from_iso(str(value))
    except ValueError:
        raise LoadsimError(ErrorCode.BAD_REQUEST, "时间格式不合法：%s（应为 ISO 8601 或 Unix 秒）" % value)


class Handler(BaseHTTPRequestHandler):
    server_version = "loadsim/" + __version__
    # 使用 HTTP/1.1（支持 keep-alive，部分代理/老浏览器对 HTTP/1.0 响应处理不佳，
    # 会出现“curl 正常但浏览器打不开”的现象）；空闲连接 30 秒后回收，避免线程堆积。
    protocol_version = "HTTP/1.1"
    timeout = 30
    ctx = None  # 由 make_server 注入

    # ------------------------------------------------------------------ 基础
    def log_message(self, fmt, *args):
        get_logger().debug("HTTP %s - %s", self.address_string(), fmt % args)

    def _send(self, status, body, content_type="application/json; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; font-src 'self' data:",
        )
        if extra:
            items = extra.items() if isinstance(extra, dict) else extra
            for key, value in items:
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, payload, status=200, extra=None):
        status, body = _json_bytes(payload, status)
        self._send(status, body, extra=extra)

    def _error(self, exc, extra=None):
        status = HTTP_STATUS.get(exc.code, 500)
        headers = list(extra or [])
        if status == 401:
            headers.append(("WWW-Authenticate", 'Bearer realm="loadsim"'))
        self._json({"error": exc.to_dict(), "ts": now_iso()}, status, headers)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise LoadsimError(ErrorCode.BAD_REQUEST, "请求体过大（上限 %d 字节）" % MAX_BODY)
        raw = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").lower()
        text = raw.decode("utf-8", errors="replace")
        # 供异常日志使用（截断，避免日志膨胀）
        self._body_preview = text if len(text) <= 800 else text[:800] + "…"
        if "json" in ctype or text.strip().startswith(("{", "[")):
            try:
                return json.loads(text)
            except ValueError as exc:
                raise LoadsimError(ErrorCode.BAD_REQUEST, "JSON 解析失败：%s" % exc)
        # 支持直接提交 YAML/文本场景（Content-Type: application/x-yaml）
        from .config import validate as validate_cfg

        try:
            data = yamlite.loads(text)
        except yamlite.YamlError as exc:
            raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "YAML 解析失败：%s" % exc)
        if not isinstance(data, dict):
            raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "场景内容应为映射对象")
        return validate_cfg(data)

    # --------------------------------------------------------------- 身份
    def _cookies(self):
        raw = self.headers.get("Cookie") or ""
        out = {}
        for part in raw.split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                out[key.strip()] = value.strip()
        return out

    def _client_ip(self):
        api_cfg = (self.ctx.base or {}).get("api") or {}
        if api_cfg.get("trust_forwarded_for"):
            forwarded = self.headers.get("X-Forwarded-For") or ""
            if forwarded:
                return forwarded.split(",")[0].strip()
        return self.client_address[0] if self.client_address else ""

    def _identity(self):
        """返回 (identity, via_session)；未认证返回 (None, False)。"""
        auth = self.ctx.auth
        sid = self._cookies().get(SESSION_COOKIE)
        session = auth.check_session(sid)
        if session:
            return {"username": session.username, "auth": "session"}, True
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer "):
            ident = auth.check_token(header[7:].strip())
            if ident:
                return ident, False
        token = self.headers.get("X-Loadsim-Token")
        if token:
            ident = auth.check_token(token)
            if ident:
                return ident, False
        return None, False

    def _auth_ok(self):
        if not self.ctx.auth.auth_required:
            return True
        ident, _ = self._identity()
        return ident is not None

    def _check_role(self, ident, method, path):
        """按角色拦截写操作（1.10.0）：viewer 只读，operator / admin / 令牌可写。

        以前只做了“用户管理仅 admin”，于是 operator 与 viewer 在业务接口上完全一样，
        现场给运维开的只读账号其实能启停生产负载、能删运行记录。这里在路由之前统一拦，
        不依赖每个接口各自记得判断；被拒的请求同样写审计，便于事后追查。
        """
        if ident is None or ident.get("auth") == "token":
            return
        role = self.ctx.auth.role_of(ident.get("username") or "")
        if role in ("", "admin", "operator", "token"):
            return
        if path in WRITE_EXEMPT:
            return
        try:
            self.ctx.store.audit("permission_denied", path,
                                 {"method": method, "role": role},
                                 actor=ident.get("username"))
        except Exception:                                     # noqa: BLE001
            pass
        raise LoadsimError(
            ErrorCode.PERMISSION_DENIED,
            "只读账号（viewer）不能执行该操作；如需启停负载或生成报告，请联系管理员调整角色")

    def _check_write_guard(self, ident, via_session):
        """Cookie 会话的写操作必须带 CSRF；跨站 Origin 一律拒绝。"""
        if not via_session:
            return
        session = self.ctx.auth.check_session(self._cookies().get(SESSION_COOKIE))
        if not session:
            raise LoadsimError(ErrorCode.AUTH_REQUIRED, "会话已失效，请重新登录")
        header = self.headers.get("X-Loadsim-CSRF") or ""
        if not header or header != session.csrf:
            raise LoadsimError(ErrorCode.PERMISSION_DENIED, "CSRF 校验失败，请刷新页面后重试")
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host") or ""
            if not origin.endswith("//" + host):
                raise LoadsimError(ErrorCode.PERMISSION_DENIED, "请求来源与本站不一致，已拒绝")

    # --------------------------------------------------------------- 分发
    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_HEAD(self):
        self._handle("GET")

    def _handle(self, method):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if not self.ctx.auth.allow_ip(self._client_ip()):
            return self._json(
                {"error": {"code": ErrorCode.PERMISSION_DENIED,
                           "message": "来源地址 %s 不在允许访问的网段内" % self._client_ip()}},
                403,
            )

        if self._maybe_redirect(path):
            return

        if not path.startswith("/api/"):
            if method in UNSAFE_METHODS:
                return self._json({"error": {"code": ErrorCode.BAD_REQUEST, "message": "静态资源不支持该请求方法"}}, 405)
            return self._static(path)

        is_public = path in PUBLIC_API
        ident, via_session = self._identity()
        self.identity = ident
        if not is_public and self.ctx.auth.auth_required and ident is None:
            return self._json(
                {"error": {"code": ErrorCode.AUTH_REQUIRED, "message": "请先登录后再操作"}},
                401,
                [("WWW-Authenticate", 'Bearer realm="loadsim"')],
            )
        trace_id = uuid.uuid4().hex[:12]
        started = time.monotonic()
        try:
            if method in UNSAFE_METHODS:
                self._check_write_guard(ident, via_session)
                self._check_role(ident, method, path)
            result = self._route(method, path, query, ident)
            if result is None:  # 已直接输出（静态文件 / 附件下载）
                return
            status, payload, extra = (list(result) + [None])[:3]
            if status == 204:
                self.send_response(204)
                self.end_headers()
                return
            self._json(payload, status, extra)
        except LoadsimError as exc:
            self._log_failure(exc, method, path, query, ident, trace_id, started, exc_info=False)
            self._error(exc, extra=[("X-Loadsim-Trace", trace_id)])
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            self._log_failure(exc, method, path, query, ident, trace_id, started, exc_info=True)
            self._json(
                {"error": {"code": ErrorCode.INTERNAL_ERROR,
                           "message": "%s（trace_id=%s，详见服务器 loadsim-error.log）" % (exc, trace_id),
                           "trace_id": trace_id}},
                500,
                [("X-Loadsim-Trace", trace_id)],
            )
        finally:
            cost = (time.monotonic() - started) * 1000.0
            if cost >= 1000.0:
                get_logger().warning("慢请求 %.0f ms：%s %s（trace=%s）", cost, method, path, trace_id)

    def _log_failure(self, exc, method, path, query, ident, trace_id, started, exc_info=False):
        """把请求上下文（方法、路径、查询、来源、用户、耗时、请求体摘要）一并写入日志。"""
        cost = (time.monotonic() - started) * 1000.0
        status = HTTP_STATUS.get(getattr(exc, "code", None), 500) if hasattr(exc, "code") else 500
        body = getattr(self, "_body_preview", None)
        if isinstance(ident, dict):
            ident = ident.get("username") or ("token" if ident.get("auth") == "token" else "-")
        detail = ("API 失败 trace=%s %s %s?%s status=%s user=%s client=%s cost=%.1fms body=%s error=%s: %s"
                  % (trace_id, method, path,
                     "&".join("%s=%s" % (k, ",".join(str(x) for x in v)) for k, v in sorted(query.items()))[:200],
                     status, ident or "-", self._client_ip(), cost,
                     (body or "-")[:500], type(exc).__name__, exc))
        log = get_logger()
        if status >= 500 or not hasattr(exc, "code"):
            log.error(detail, exc_info=exc_info)
        else:
            log.warning(detail)

    def _route(self, method, path, query, ident=None):
        ctx = self.ctx
        rt = ctx.runtime
        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) < 2 or parts[0] != "api" or parts[1] != "v1":
            raise LoadsimError(ErrorCode.BAD_REQUEST, "未知接口：%s" % path)
        rest = parts[2:]

        if not rest:
            return 200, {"name": "loadsim", "version": __version__, "endpoints": _endpoints()}

        head = rest[0]
        if head == "health":
            return 200, self._health()
        if head == "jobs":
            # 异步作业进度（多时间段对比等）：页面按 0.6~1 秒轮询这里
            if len(rest) < 2:
                return 200, {"items": ctx.jobs.list(_q(query, "run_id"),
                                                    int(_q(query, "limit", 20))),
                             "lanes": ctx.jobs.lane_status()}
            if rest[1] == "lanes":
                return 200, {"items": ctx.jobs.lane_status()}
            job = ctx.jobs.get(rest[1])
            if not job:
                raise LoadsimError(ErrorCode.BAD_REQUEST, "作业不存在或已过期：%s" % rest[1])
            if len(rest) >= 3 and rest[2] == "stop" and method == "POST":
                job = ctx.jobs.cancel(rest[1]) or job
            return 200, job
        if head == "version":
            return 200, {"version": __version__, "schema": "1.0", "api": "v1"}
        if head == "tls":
            return 200, self._tls_info()
        if head == "auth":
            return self._route_auth(method, rest[1:], ident)
        if head == "users":
            return self._route_users(method, rest[1:], ident)
        if head == "profiles":
            if method == "GET":
                return 200, self._profile_caps()
            if method == "POST":
                from .profile import build_scenario
                from .collector import capability_probe

                body = self._read_body()
                result = build_scenario(body, capability_probe())
                return 200, result
        if head == "system":
            if len(rest) > 1 and rest[1] == "live":
                return 200, self._system_live()
            return 200, self._system()
        if head == "stats":
            # 按时间段统计（近 1 小时 / 12 小时 / 24 小时 / 1 周 / 30 天）：
            # 各类型业务单元平均完成耗时与系统资源均值，供概览与运行实例页展示
            if len(rest) > 1 and rest[1] == "history":
                from .analysis import history_stats

                rk = _q(query, "range", "1h")
                hs = _qf(query, "start")
                he = _qf(query, "end")
                return 200, history_stats(ctx.store, rk, start_ts=hs, end_ts=he)
            return 200, {"items": [
                {"key": "history", "path": "/api/v1/stats/history?range=1h"}]}
        if head == "guidance":
            # 各业务类型低 / 中 / 高三档的建议加载速度（考虑混合加载对 CPU 的挤占）
            from .profile import reference_rates

            mix = {}
            raw_mix = _q(query, "mix") or ""
            for item in raw_mix.split(","):
                if not item.strip():
                    continue
                key, _, value = item.partition(":")
                key = key.strip().lower()
                try:
                    number = float(value or 0)
                except ValueError:
                    continue
                if key in ("compute", "memory", "io", "network") and number > 0:
                    mix[key] = number
            caps = {}
            try:
                from .collector import capability_probe

                caps = {"cores": capability_probe().get("cores")}
            except Exception:                               # noqa: BLE001
                caps = {}
            measured = {}
            try:
                from .analysis import measured_unit_seconds

                measured = measured_unit_seconds(ctx.store)
            except Exception:                           # noqa: BLE001
                measured = {}
            return 200, reference_rates(mix, caps, measured=measured)
        if head == "config":
            return 200, _public_config(ctx.base)
        if head == "metrics":
            return 200, {"labels": METRIC_LABELS}
        if head == "templates":
            return 200, {"items": self._templates()}
        if head == "report" and len(rest) >= 2 and rest[1] == "template":
            # 报告模版（1.10.0）：封面字段 / 自定义文本块 / 默认章节与单位时间
            from . import reportcfg

            if method == "GET":
                return 200, {
                    "template": ctx.exports.template_config(),
                    "sections": [{"key": k, "label": lb} for k, lb in ctx.exports.REPORT_SECTIONS],
                    "periods": list(reportcfg.PERIOD_KEYS),
                    "positions": [{"key": k, "label": lb} for k, lb in _template_positions(ctx)],
                    "limits": reportcfg.LIMITS,
                }
            if method in ("PUT", "POST"):
                body = self._read_body()
                raw = body.get("template") if isinstance(body, dict) and "template" in body else body
                clean = ctx.exports.save_template(raw)
                actor = _actor(self)
                ctx.store.audit("report_template_save", "report_template",
                                {"sections": len(clean.get("sections") or []),
                                 "blocks": len(clean.get("blocks") or [])}, actor=actor)
                return 200, {"template": clean}
            if method == "DELETE":
                clean = ctx.exports.reset_template()
                ctx.store.audit("report_template_reset", "report_template", {}, actor=_actor(self))
                return 200, {"template": clean}
        if head == "audit":
            # /api/v1/audit/export 导出全部审计记录（页面只显示最近 10 条）
            if len(rest) > 1 and rest[1] == "export":
                fmt = (_q(query, "format") or "csv").lower()
                try:
                    limit = int(_q(query, "limit", 20000))
                except ValueError:
                    limit = 20000
                path = ctx.exports.export_audit(fmt, limit)
                ctx.store.audit("audit_export", os.path.basename(path),
                                {"format": fmt, "limit": limit}, actor=_actor(self))
                return self._file(path)
            return 200, {"items": ctx.store.list_audit(int(_q(query, "limit", 200)))}

        if head == "scenarios":
            if len(rest) == 1:
                if method == "GET":
                    return 200, {"items": ctx.store.list_scenarios()}
                if method == "POST":
                    body = self._read_body()
                    from .config import validate

                    cfg = validate(body)
                    ctx.store.upsert_scenario(cfg)
                    return 201, cfg
            else:
                sid = rest[1]
                if method == "GET":
                    cfg = ctx.store.get_scenario(sid)
                    if not cfg:
                        raise LoadsimError(ErrorCode.CFG_NOT_FOUND, "场景不存在：%s" % sid, field="scenario_id")
                    return 200, cfg
                if method == "PUT":
                    body = self._read_body()
                    body["scenario_id"] = sid
                    from .config import validate

                    cfg = validate(body)
                    ctx.store.upsert_scenario(cfg)
                    return 200, cfg
                if method == "DELETE":
                    ctx.store.delete_scenario(sid)
                    ctx.store.audit("scenario_delete", sid, actor=_actor(self))
                    return 200, {"deleted": sid}

        if head == "runs":
            if len(rest) == 1:
                if method == "GET":
                    return 200, {"items": rt.list_runs(int(_q(query, "limit", 50)))}
                if method == "POST":
                    body = self._read_body()
                    from .config import validate

                    if body.get("scenario_id") and "tasks" not in body:
                        cfg = ctx.store.get_scenario(body["scenario_id"])
                        if not cfg:
                            raise LoadsimError(ErrorCode.CFG_NOT_FOUND, "场景不存在：%s" % body["scenario_id"])
                    elif body.get("profile"):
                        from .profile import build_scenario
                        from .collector import capability_probe

                        built = build_scenario(body["profile"], capability_probe())
                        if built["errors"]:
                            raise LoadsimError(
                                ErrorCode.CFG_VALIDATION_FAILED,
                                "负载画像校验失败：" + "; ".join(built["errors"]),
                                detail={"errors": built["errors"]},
                            )
                        cfg = validate(built["scenario"])
                        cfg["_profile_note"] = body.get("note") or ""
                    else:
                        cfg = validate(body.get("scenario") or body)
                    note = str(body.get("note") or "")
                    return 201, rt.create_run(cfg, note=note,
                                              auto_start=bool(body.get("auto_start", True)),
                                              actor=_actor(self))
            run_id = rest[1]
            if len(rest) == 2 and method == "GET":
                return 200, rt.get_run_summary(run_id)
            if len(rest) == 3 and rest[2] == "config" and method == "GET":
                # 供“快速开始”复用历史运行的测试任务配置（最近 10 次运行）
                row = ctx.store.get_run(run_id)
                if not row:
                    raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id, field="run_id")
                return 200, {"run_id": run_id, "scenario": row.get("config") or {}}
            if len(rest) == 2 and method == "DELETE":
                return 200, rt.delete_run(run_id, actor=_actor(self))
            if len(rest) >= 3:
                action = rest[2]
                if action == "start" and method == "POST":
                    return 200, rt.start_run(run_id, actor=_actor(self))
                if action == "stop" and method == "POST":
                    return 200, rt.stop_run(run_id, actor=_actor(self))
                if action == "pause" and method == "POST":
                    return 200, rt.pause_run(run_id, actor=_actor(self))
                if action == "resume" and method == "POST":
                    return 200, rt.resume_run(run_id, actor=_actor(self))
                if action == "targets" and method in ("POST", "PATCH"):
                    return 200, rt.update_targets(run_id, self._read_body(), actor=_actor(self))
                if action == "samples" and method == "GET":
                    rows = ctx.store.query_samples(
                        run_id, _q(query, "task_id"), _q(query, "metric"),
                        _parse_ts(_q(query, "start")), _parse_ts(_q(query, "end")),
                        int(_q(query, "limit", 20000)))
                    return 200, {"items": rows, "count": len(rows)}
                if action == "series" and method == "GET":
                    metric = _q(query, "metric") or "cpu_percent"
                    window = (_q(query, "window") or "").strip().lower()
                    window_sec = SERIES_WINDOWS.get(window)
                    if window_sec is None and _q(query, "window_sec"):
                        try:
                            window_sec = max(60, int(float(_q(query, "window_sec"))))
                        except ValueError:
                            window_sec = None
                    end_ts = None
                    if _q(query, "end_ts"):
                        try:
                            end_ts = float(_q(query, "end_ts"))
                        except ValueError:
                            end_ts = None
                    if window_sec is None and window in ("all", "full", "全程"):
                        # “全程”由服务端按该运行的实际跨度取窗口：老前端只带 window=all
                        # 时也能走正常的按窗口聚合，而不是退回“取 50 万条再抽稀”的老路径
                        window_sec = _whole_run_window(ctx.store, run_id, metric, _q(query, "task_id"))
                    return 200, series(ctx.store, run_id, metric, _q(query, "task_id"),
                                       int(_q(query, "max_points", 600)), window_sec, end_ts)
                if action == "utilization" and method == "GET":
                    from .analysis import utilization_series

                    _window = (_q(query, "window") or "").lower()
                    _win = SERIES_WINDOWS.get(_window)
                    if _win is None and _q(query, "window_sec"):
                        try:
                            _win = max(60, int(float(_q(query, "window_sec"))))
                        except ValueError:
                            _win = None
                    if _win is None and _window in ("all", "full", "全程"):
                        _win = _whole_run_window(ctx.store, run_id, "cpu_percent", None)
                    if _win is None:
                        _win = 3600
                    _end = None
                    if _q(query, "end_ts"):
                        try:
                            _end = float(_q(query, "end_ts"))
                        except ValueError:
                            _end = None
                    return 200, utilization_series(
                        ctx.store, run_id, _win, _end,
                        int(_q(query, "max_points", 240)))
                if action == "freq" and method == "GET":
                    # 逐核 CPU 主频：实时曲线“每个核 / 归一化”视图与报告主频章节共用
                    from .analysis import freq_series as _freq_series

                    win = SERIES_WINDOWS.get((_q(query, "window") or "").strip().lower())
                    end_ts = None
                    if _q(query, "end_ts"):
                        try:
                            end_ts = float(_q(query, "end_ts"))
                        except ValueError:
                            end_ts = None
                    start_ts = _parse_ts(_q(query, "start")) if _q(query, "start") else None
                    if win:
                        if end_ts is None:
                            # 已结束的实例按它自己的结束时刻取窗口，否则历史实例
                            # 的“实时（5 分钟）”永远是空的
                            from .analysis import series_end as _series_end

                            end_ts = _series_end(ctx.store, run_id)
                        start_ts = end_ts - win
                    return 200, _freq_series(
                        ctx.store, run_id, start_ts, end_ts,
                        max_points=max(16, int(_q(query, "max_points", 360))),
                        per_core=str(_q(query, "per_core", "1") or "1").lower()
                        not in ("0", "false", "no"),
                        normalized=str(_q(query, "normalized") or "").lower()
                        in ("1", "true", "yes"))
                if action == "workunits" and method == "GET":
                    rows = ctx.store.query_work_units(
                        run_id, _q(query, "task_id"), _parse_ts(_q(query, "start")),
                        _parse_ts(_q(query, "end")), int(_q(query, "limit", 1000)),
                        int(_q(query, "offset", 0)))
                    total = ctx.store.count_work_units(
                        run_id, _q(query, "task_id"), _parse_ts(_q(query, "start")),
                        _parse_ts(_q(query, "end")))
                    return 200, {"items": rows, "total": total}
                if action == "segments":
                    if method == "GET":
                        return 200, {"items": ctx.store.list_segments(run_id)}
                    if method == "POST":
                        body = self._read_body()
                        seg = rt.add_segment(
                            run_id, body.get("name"), body.get("start"), body.get("end"),
                            task_id=body.get("task_id"), actor=_actor(self))
                        return 201, seg
                if action == "segments" and method == "DELETE":
                    return 200, rt.delete_segment(run_id, rest[3], actor=_actor(self))
                if action == "compare" and method == "GET":
                    seg_ids = [s for s in (_q(query, "segments") or "").split(",") if s]
                    return 200, {"items": compare_table(ctx.store, run_id, seg_ids or None)}
                if action == "unit-count" and method == "GET":
                    # “单位时间完成单元数量”：各类型负载在 5 分钟 / 1 小时 / 12 小时 /
                    # 24 小时 / 1 周 / 自定义时段内完成的单元数（精确到个）
                    from .analysis import unit_count_table

                    custom = None
                    qs_start, qs_end = _q(query, "start"), _q(query, "end")
                    if qs_start and qs_end:
                        custom = {"start": _parse_ts(qs_start), "end": _parse_ts(qs_end)}
                    return 200, unit_count_table(ctx.store, run_id, custom=custom)
                if action == "compare" and method == "POST":
                    # 用户直接指定若干时间段，即时对比各时间段的业务单元性能（不落库）。
                    # 千万行的运行统计一次要十几秒，故改为异步作业：立即返回作业号，
                    # 页面轮询 /api/v1/jobs/{id} 显示“正在做什么、做到百分之几”，
                    # 不再靠前端干等 30 秒后报“请求超时”。
                    body = self._read_body()
                    ranges = body.get("ranges")
                    if not isinstance(ranges, list) or not ranges:
                        raise LoadsimError(ErrorCode.BAD_REQUEST, "请至少指定一个时间段", field="ranges")
                    if len(ranges) > 12:
                        raise LoadsimError(ErrorCode.BAD_REQUEST, "一次最多对比 12 个时间段", field="ranges")
                    parsed = []
                    for idx, item in enumerate(ranges):
                        if not isinstance(item, dict):
                            raise LoadsimError(ErrorCode.BAD_REQUEST,
                                               "第 %d 个时间段格式不正确" % (idx + 1), field="ranges")
                        s_val = _parse_ts(item.get("start"))
                        e_val = _parse_ts(item.get("end"))
                        if s_val is None or e_val is None or e_val <= s_val:
                            raise LoadsimError(
                                ErrorCode.BAD_REQUEST,
                                "第 %d 个时间段的结束时间必须晚于开始时间" % (idx + 1), field="ranges")
                        parsed.append((s_val, e_val))
                    job = ctx.jobs.submit("compare", run_id,
                                          lambda j: _run_compare(ctx, run_id, parsed, j),
                                          actor=_actor(self), payload={"ranges": len(parsed)})
                    return 202, {"job_id": job.id, "job": job.as_dict()}
                if action == "stats" and method == "GET":
                    return 200, segment_stats(ctx.store, run_id, _q(query, "task_id"),
                                              _parse_ts(_q(query, "start")), _parse_ts(_q(query, "end")))
                if action == "events" and method == "GET":
                    return 200, {"items": ctx.store.list_events(run_id, int(_q(query, "limit", 500)))}
                if action == "exports":
                    if method == "GET":
                        return 200, {"items": ctx.store.list_exports(run_id)}
                    if method == "POST":
                        body = self._read_body()
                        exp = ctx.exports.submit(run_id, body.get("format", "xlsx"),
                                                 actor=_actor(self), options=body.get("options"))
                        return 202, exp
                if action == "tasks" and method == "GET":
                    return 200, {"items": ctx.store.get_tasks(run_id)}

        if head == "exports" and len(rest) == 1 and method == "GET":
            # 导出队列概况（1.10.0）：报告队列与数据队列各有几个工作线程、排了几个
            return 200, {"items": ctx.exports.lane_status()}
        if head == "exports" and len(rest) >= 2:
            exp = ctx.store.get_export(rest[1])
            if not exp:
                raise LoadsimError(ErrorCode.EXPORT_NOT_FOUND, "导出任务不存在：%s" % rest[1])
            action = rest[2] if len(rest) >= 3 else ""
            if method == "GET" and action == "download":
                path = exp.get("path")
                if not path or not os.path.exists(path):
                    raise LoadsimError(ErrorCode.EXPORT_NOT_FOUND, "导出文件不存在或已被清理")
                return self._file(path)
            if action == "resume" and method == "POST":
                # 继续：pending / failed / interrupted / stopped 都能重新排进队列
                return 200, ctx.exports.resume(rest[1], actor=_actor(self))
            if action == "stop" and method == "POST":
                return 200, ctx.exports.cancel(rest[1], actor=_actor(self))
            if method == "DELETE":
                return 200, ctx.exports.delete(rest[1], actor=_actor(self))
            return 200, exp

        raise LoadsimError(ErrorCode.BAD_REQUEST, "不支持的接口或方法：%s %s" % (method, path))

    # ------------------------------------------------------------------ 认证
    def _route_auth(self, method, rest, ident):
        auth = self.ctx.auth
        action = rest[0] if rest else ""
        if action == "status" and method == "GET":
            current, _ = self._identity()
            body = {"authenticated": current is not None, "user": (current or {}).get("username", ""),
                    "mode": auth.mode, "auth_required": auth.auth_required,
                    "session_ttl_min": int(auth.session_ttl / 60)}
            if current is not None:
                body["username"] = current.get("username") or ""
                body["role"] = current.get("role") or auth.role_of(current.get("username") or "")
                body["allowed_networks"] = [str(n) for n in auth.allowed_networks]
            return 200, body
        if action == "login" and method == "POST":
            body = self._read_body()
            session = auth.login(body.get("username") or "", body.get("password") or "",
                                 client_ip=self._client_ip())
            self.ctx.store.audit("login", session.username, actor=session.username,
                                 detail={"ip": self._client_ip()})
            max_age = int(auth.session_ttl)
            cookies = [
                ("Set-Cookie", cookie_header(SESSION_COOKIE, session.sid, max_age, auth.cookie_secure)),
                ("Set-Cookie", csrf_cookie_header(session.csrf, max_age, auth.cookie_secure)),
            ]
            return 200, {
                "authenticated": True,
                "user": session.username,
                "role": session.role,
                "mode": auth.mode,
                "csrf": session.csrf,
                "expires_at": session.expires_at,
            }, cookies
        if action == "logout" and method == "POST":
            sid = self._cookies().get(SESSION_COOKIE)
            auth.logout(sid)
            if ident:
                self.ctx.store.audit("logout", ident.get("username"), actor=ident.get("username"))
            return 200, {"ok": True}, [
                ("Set-Cookie", clear_cookie_header(SESSION_COOKIE)),
                ("Set-Cookie", clear_cookie_header("loadsim_csrf")),
            ]
        if action == "me" and method == "GET":
            current, _ = self._identity()
            if not current:
                raise LoadsimError(ErrorCode.AUTH_REQUIRED, "未登录")
            return 200, {"user": current.get("username"), "role": current.get("role"),
                         "auth": current.get("auth")}
        if action == "password" and method == "POST":
            body = self._read_body()
            auth.change_password(body.get("username") or (ident or {}).get("username") or "",
                                body.get("old_password") or "", body.get("new_password") or "",
                                actor=(ident or {}).get("username", "web"))
            self.ctx.store.audit("password_change", (ident or {}).get("username"),
                                 actor=(ident or {}).get("username"))
            return 200, {"ok": True, "message": "口令已更新，请重新登录"}, [
                ("Set-Cookie", clear_cookie_header(SESSION_COOKIE)),
                ("Set-Cookie", clear_cookie_header("loadsim_csrf")),
            ]
        raise LoadsimError(ErrorCode.BAD_REQUEST, "不支持的认证接口：%s" % self.path)

    # ------------------------------------------------------------------ 用户管理
    def _require_admin(self, ident):
        if (ident or {}).get("auth") == "token":
            return
        if self.ctx.auth.role_of((ident or {}).get("username") or "") != "admin":
            raise LoadsimError(ErrorCode.PERMISSION_DENIED, "仅管理员可执行用户管理操作")

    def _route_users(self, method, rest, ident):
        auth = self.ctx.auth
        if len(rest) >= 1 and rest[0] == "me":
            current, _ = self._identity()
            if not current:
                raise LoadsimError(ErrorCode.AUTH_REQUIRED, "未登录")
            return 200, {"username": current.get("username"), "role": current.get("role")}
        if method == "GET":
            self._require_admin(ident)
            return 200, {"items": auth.list_users()}
        if len(rest) >= 1:
            username = unquote(rest[0])
            if method == "POST" and rest[0] == "reset":
                self._require_admin(ident)
                body = self._read_body() if self.headers.get("Content-Length") else {}
                new_pwd = auth.reset_password(body.get("password"), username) \
                    if body else auth.reset_password(username=username)
                return 200, {"username": username, "password": new_pwd}
            if method == "DELETE":
                self._require_admin(ident)
                result = auth.remove_user(username, actor=(ident or {}).get("username", "web"))
                self.ctx.store.audit("user_remove", username, actor=(ident or {}).get("username"))
                return 200, result
        if method == "POST":
            self._require_admin(ident)
            body = self._read_body()
            result = auth.add_user(body.get("username"), body.get("password"),
                                   body.get("role", "operator"),
                                   actor=(ident or {}).get("username", "web"))
            self.ctx.store.audit("user_add", body.get("username"), actor=(ident or {}).get("username"))
            return 201, result
        raise LoadsimError(ErrorCode.BAD_REQUEST, "不支持的用户管理接口：%s %s" % (method, self.path))

    # ------------------------------------------------------------------ 视图
    def _health(self):
        return {
            "status": "ok",
            "version": __version__,
            "ts": now_iso(),
            "uptime_sec": round(time.time() - _START_TS, 1),
            "runs_active": len([
                c for c in (getattr(self.ctx.runtime, "runs", {}) or {}).values()
                if getattr(c, "status", "") in ("running", "paused", "starting")
            ]),
            "auth": self.ctx.auth.status(include_username=False),
            # 仅做轻量存活检查：integrity_check 会全库扫描，数据量大时会把健康检查拖到超时
            "db": self.ctx.store.ping(),
            "tls": self._tls_brief(),
        }

    def _tls_brief(self):
        """证书状态摘要（用于自检与部署脚本核对）。"""
        from . import tls as tls_mod

        base = self.ctx.base or {}
        cert, _key = tls_mod.paths(base)
        info = tls_mod.describe(cert)
        if not info:
            return {"enabled": False}
        return {
            "enabled": tls_mod.enabled(base),
            "path": info.get("path"),
            "subject": info.get("subject"),
            "alt_names": info.get("alt_names"),
            "not_after": info.get("not_after"),
            "fingerprint": info.get("fingerprint"),
        }

    def _tls_info(self):
        """GET /api/v1/tls —— 证书信息、HTTPS 入口与信任安装步骤（无需登录）。"""
        from . import tls as tls_mod

        base = self.ctx.base or {}
        settings = tls_mod.settings(base) or {}
        brief = self._tls_brief()
        host = ""
        try:
            host = self.server.server_address[0]
        except (AttributeError, IndexError, TypeError):
            host = (self.ctx.base.get("api") or {}).get("host") or ""
        port = settings.get("port") or tls_mod.DEFAULT_TLS_PORT
        urls = []
        if settings:
            from .util import access_urls

            urls = access_urls(host, port, scheme="https")
        payload = {
            "enabled": bool(settings),
            "port": port,
            "urls": urls,
            "cert_url": "/loadsim.crt",
            "download_hint": "浏览器打开 http://<服务器IP>:%d/loadsim.crt 下载并安装证书"
                             % int((self.ctx.base.get("api") or {}).get("port") or 8088),
            "steps": tls_mod.trust_steps(
                brief.get("path") or "",
                int((self.ctx.base.get("api") or {}).get("port") or 8088), port),
        }
        payload.update(brief)
        return payload

    def _system(self):
        from .collector import capability_probe
        from .hostinfo import hardware

        caps = capability_probe()
        stats = self.ctx.store.stats()
        host = _hostname()
        listen_host = (self.ctx.base.get("api") or {}).get("host")
        port = int((self.ctx.base.get("api") or {}).get("port") or 8088)
        # 服务器基本配置：处理器 / 内存 / 存储 / 网络带宽 / 操作系统（概览页展示）
        hw_paths = [self.ctx.base.get("data_dir"), self.ctx.base.get("export_dir") or ""]
        try:
            hw = hardware(hw_paths)
        except Exception as exc:  # 硬件信息读取失败不应影响接口
            get_logger().warning("读取服务器配置信息失败：%s", exc)
            hw = {}
        hw["hostname"] = host
        # CPU 主频探测结果：数据来源（APERF 实测 / 驱动上报 / cpuinfo 兜底）与标称值。
        # 页面用它解释"为什么曲线是一条直线"，运维用它确认该机能否采到真实频率。
        try:
            from .cpufreq import reader as _freq_reader

            _diag = _freq_reader().diagnostics()
            hw["cpu_freq"] = dict((k, _diag.get(k)) for k in
                                  ("source", "source_label", "nominal", "base", "driver",
                                   "governor", "frozen", "note", "core_count", "msr_cores",
                                   "msr_error", "fix_hint"))
        except Exception as exc:                            # noqa: BLE001
            get_logger().debug("读取 CPU 主频探测信息失败：%s", exc)
        now = time.time()
        return {
            "host": host,
            "hardware": hw,
            "capabilities": caps,
            "storage": stats,
            "base": _public_config(self.ctx.base),
            "runtime": self.ctx.runtime.status(),
            # 被测设备系统时间（概览页展示；本地时间字符串由服务端生成，避免浏览器时区差异）
            "server_time": {
                "epoch": now,
                "iso": to_iso(now),
                "local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                "tz": time.strftime("%Z", time.localtime(now)) or time.tzname[0],
            },
            "access": {
                "listen_host": listen_host,
                "port": port,
                "urls": _access_urls(listen_host, port),
                "auth": self.ctx.auth.status(),
                "secure": bool(getattr(self.server, "tls_enabled", False)),
                "tls": self._tls_info(),
            },
        }

    def _system_live(self):
        from .collector import SystemCollector

        # 1 秒内复用同一份采样，避免多个浏览器并发刷新互相干扰差值计算
        if self.ctx.live_sample and time.time() - self.ctx.live_ts < 1.0:
            return self.ctx.live_sample
        if self.ctx.live_collector is None:
            self.ctx.live_collector = SystemCollector()
            # 首次采样只建立基线，稍后再取一次差值
        sample = self.ctx.live_collector.sample()
        if sample.get("cpu_percent") is None:
            time.sleep(0.25)
            sample = self.ctx.live_collector.sample()
        # 网络吞吐的“模拟负载部分”来自运行时的各任务实测吞吐（内核不提供按进程的网络计数）
        try:
            load_net = float(getattr(self.ctx.runtime, "load_net_mbps", 0.0) or 0.0)
        except (TypeError, ValueError):
            load_net = 0.0
        if sample.get("net_load_mbps") is None:
            total_net = (sample.get("net_rx_mbps") or 0.0) + (sample.get("net_tx_mbps") or 0.0)
            sample["net_load_mbps"] = round(load_net, 3)
            sample["net_other_mbps"] = round(max(0.0, total_net - load_net), 3)
        sample["ts"] = now_iso()
        self.ctx.live_sample = sample
        self.ctx.live_ts = time.time()
        return sample

    def _profile_caps(self):
        from .profile import (MAX_UTIL, MIN_UTIL, LOAD_TYPE_LABELS, DEFAULT_IO_CAP_MBPS,
                              DEFAULT_NET_CAP_MBPS, net_capacity_mbps, LOAD_TIERS)

        return {
            # 业务单元加载速度（个/秒）的低 / 中 / 高负载档位说明（向导中展示建议值）
            "rate_unit": "个/秒",
            "rate_controls": [
                {"key": t,
                 "unit": units.RATE_INPUT_UNIT.get(t, units.RATE_UNIT),
                 "min": units.RATE_MIN.get(t, 1),
                 "step": units.RATE_STEP.get(t, 1),
                 "scale": units.RATE_SCALE.get(t, 1)}
                for t in ("compute", "memory", "io", "network")
            ],
            "network_unit_reqs": units.NET_UNIT_REQS,
            "load_tiers": [{"key": x["key"], "label": x["label"],
                            "range": "%d%%~%d%%" % (int(x["low"] * 100), int(x["high"] * 100)),
                            "strength": x["strength"]} for x in LOAD_TIERS],
            "utilization": {"min": MIN_UTIL, "max": MAX_UTIL, "default": 50},
            "load_types": [
                {"key": t, "label": LOAD_TYPE_LABELS.get(t, t)} for t in ("compute", "memory", "io", "network")
            ],
            "schedule_modes": ["always", "absolute", "recurring"],
            "recur_cycles": ["daily", "weekly"],
            "days": list(self._days()) if hasattr(self, "_days") else ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "io_cap_mbps_default": DEFAULT_IO_CAP_MBPS,
            "net_cap_mbps_default": net_capacity_mbps(),
            "limits": {
                "max_cpu_percent": 80,
                "max_memory_percent": 80,
            },
        }

    def _days(self):
        from .util import DAYS

        return list(DAYS)

    def _templates(self):
        root = self.ctx.examples_dir
        items = []
        if not root or not os.path.isdir(root):
            return items
        for name in sorted(os.listdir(root)):
            if not name.lower().endswith((".yaml", ".yml", ".json")):
                continue
            path = os.path.join(root, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    text = fh.read()
                data = json.loads(text) if name.lower().endswith(".json") else yamlite.loads(text)
            except (OSError, ValueError, yamlite.YamlError) as exc:
                get_logger().warning("读取示例场景 %s 失败：%s", name, exc)
                continue
            if not isinstance(data, dict):
                continue
            items.append({
                "file": name,
                "scenario_id": data.get("scenario_id") or os.path.splitext(name)[0],
                "name": data.get("name") or name,
                "tasks": len(data.get("tasks") or []),
                "yaml": text,
                "config": data,
            })
        return items

    def _file(self, path):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError as exc:
            raise LoadsimError(ErrorCode.EXPORT_FAILED, "读取导出文件失败：%s" % exc)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        filename = os.path.basename(path)
        return self._send(200, body, ctype, {"Content-Disposition": 'attachment; filename="%s"' % filename})

    def _maybe_redirect(self, path):
        """纯 HTTP 端口上把浏览器请求 301 到 HTTPS（保持原有路径与查询串）。

        只对“导航类”请求生效：Accept 含 text/html 的 GET/HEAD，或根路径。
        接口调用（/api/*）与下载类请求不受影响，保证 CLI、脚本与证书下载可用。
        """
        base = getattr(self.server, "redirect_base", "") or ""
        if not base or getattr(self.server, "tls_enabled", False):
            return False
        if path.startswith("/api/") or path in ("/loadsim.crt", "/loadsim.pem"):
            return False
        if self.command not in ("GET", "HEAD"):
            return False
        accept = (self.headers.get("Accept") or "").lower()
        if "text/html" not in accept and path not in ("/", "/index.html", "/login"):
            return False
        target = base.rstrip("/") + self.path
        self._send(301, b"", "text/plain; charset=utf-8", [("Location", target)])
        return True

    def _static(self, path):
        if path in ("/loadsim.crt", "/loadsim.pem", "/tls.crt"):
            return self._send_cert()
        if path in ("/", "/index.html", "/login"):
            target = os.path.join(WEB_ROOT, "index.html")
        else:
            rel = path.lstrip("/")
            if ".." in rel:
                return self._send(403, b"forbidden", "text/plain")
            target = os.path.join(WEB_ROOT, rel)
        if not os.path.isfile(target):
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(target, "rb") as fh:
            body = fh.read()
        self._send(200, body, ctype)

    def _send_cert(self):
        """公开下载服务器证书（供内网终端导入“受信任的根证书颁发机构”）。"""
        cert = getattr(self.server, "tls_cert_path", "") or ""
        if not cert or not os.path.isfile(cert):
            return self._send(404, "未启用 HTTPS 或证书文件不存在".encode("utf-8"),
                              "text/plain; charset=utf-8")
        with open(cert, "rb") as fh:
            body = fh.read()
        self._send(200, body, "application/x-x509-ca-cert",
                   [("Content-Disposition", 'attachment; filename="loadsim.crt"')])


_START_TS = time.time()


def _hostname():
    import socket

    try:
        return socket.gethostname() or "localhost"
    except OSError:
        return "localhost"


def _access_urls(host, port):
    from .util import access_urls

    return access_urls(host, port)


def _q(query, key, default=None):
    values = query.get(key)
    if not values:
        return default
    return values[0]


def _qf(query, key, default=None):
    """与 _q 类似，但把参数值解析为 float；缺失或解析失败返回 default。"""
    v = _q(query, key)
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _actor(handler):
    ident = getattr(handler, "identity", None) or {}
    if ident.get("auth") == "session" and ident.get("username"):
        return ident["username"]
    return handler.headers.get("X-Loadsim-Actor") or handler.headers.get("X-Actor") or "web"


def _public_config(base):
    safe = {k: v for k, v in (base or {}).items() if k not in ("api_token",)}
    if "api" in safe and isinstance(safe["api"], dict):
        safe["api"] = dict(safe["api"])
        for key in ("token", "password_hash"):
            if safe["api"].get(key):
                safe["api"][key] = "***"
    return safe


def _endpoints():
    return [
        "POST   /api/v1/auth/login",
        "POST   /api/v1/auth/logout",
        "GET    /api/v1/auth/status",
        "GET    /api/v1/auth/me",
        "POST   /api/v1/auth/password",
        "GET    /api/v1/health",
        "GET    /api/v1/system",
        "GET    /api/v1/system/live",
        "GET    /api/v1/templates",
        "GET    /api/v1/report/template（报告模版：封面字段 / 自定义文本块 / 默认章节）",
        "PUT    /api/v1/report/template",
        "DELETE /api/v1/report/template（恢复出厂模版）",
        "GET    /api/v1/scenarios",
        "POST   /api/v1/scenarios",
        "GET    /api/v1/runs",
        "POST   /api/v1/runs",
        "GET    /api/v1/runs/{id}",
        "DELETE /api/v1/runs/{id}",
        "POST   /api/v1/runs/{id}/start|stop|pause|resume",
        "POST   /api/v1/runs/{id}/targets",
        "GET    /api/v1/runs/{id}/samples|series|utilization|freq|workunits|events|stats|tasks",
        "GET    /api/v1/runs/{id}/segments",
        "POST   /api/v1/runs/{id}/segments",
        "GET    /api/v1/runs/{id}/compare",
        "POST   /api/v1/runs/{id}/compare（异步作业，返回 job_id）",
        "GET    /api/v1/runs/{id}/unit-count（5m/1h/12h/24h/1w/自定义 单元数）",
        "GET    /api/v1/jobs（含各队列并发与排队）/ api/v1/jobs/lanes",
        "GET    /api/v1/jobs/{id}",
        "POST   /api/v1/jobs/{id}/stop",
        "GET    /api/v1/exports（报告 / 数据两条队列的并发与排队）",
        "POST   /api/v1/runs/{id}/exports",
        "GET    /api/v1/runs/{id}/exports",
        "GET    /api/v1/exports/{id}",
        "GET    /api/v1/exports/{id}/download",
        "POST   /api/v1/exports/{id}/resume|stop",
        "DELETE /api/v1/exports/{id}",
    ]


class QuietServer(ThreadingHTTPServer):
    """浏览器/压测客户端提前断开时不打印堆栈（连接重置属正常现象）。"""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ssl.SSLError, socket.timeout)):
            return
        super(QuietServer, self).handle_error(request, client_address)


def make_server(host, port, ctx, tls=None, redirect_base=None):
    """创建 HTTP(S) 服务实例。

    tls: {"cert": path, "key": path} —— 提供时监听 HTTPS；
    redirect_base: 例如 "https://10.0.0.10:8443" —— 纯 HTTP 端口上把浏览器
    请求 301 到 HTTPS（接口调用不受影响）。
    """
    Handler.ctx = ctx
    httpd = QuietServer((host, int(port)), Handler)
    httpd.daemon_threads = True
    httpd.redirect_base = redirect_base or ""
    httpd.tls_enabled = False
    httpd.tls_cert_path = ""
    if tls and tls.get("cert") and tls.get("key"):
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except AttributeError:                                # Python < 3.7
            pass
        try:
            ssl_ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20:DHE+AESGCM:!aNULL:!MD5")
        except ssl.SSLError:
            pass
        ssl_ctx.load_cert_chain(tls["cert"], tls["key"])
        httpd.socket = ssl_ctx.wrap_socket(httpd.socket, server_side=True)
        httpd.tls_enabled = True
        httpd.tls_cert_path = tls["cert"]
    return httpd


def serve_forever(httpd):
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
