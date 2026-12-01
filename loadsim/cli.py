"""loadsim 命令行（FR-14）。

命令覆盖：validate / run / start / stop / pause / resume / status / segment /
export / serve / doctor / freq / cleanup / scenarios / runs / init-config / version。
"""

import argparse
import http.client
import json
import os
import ssl
import sys
import time

from . import __version__
from .daemon import load_base_config, find_config
from .errors import LoadsimError
from .util import access_urls, from_iso, to_iso

DEFAULT_CONFIG_YAML = """# loadsim 服务配置
# 数据目录：存放 SQLite 数据库与运行记录
data_dir: /var/lib/loadsim
# 日志目录
log_dir: /var/log/loadsim
# 导出目录（留空则使用 <data_dir>/exports）
export_dir: ""
log_level: INFO
retention_days: 30
api:
  # 0.0.0.0 表示局域网内其他计算机可通过浏览器访问；仅本机使用可改为 127.0.0.1
  host: 0.0.0.0
  port: 8088
  # 登录账号：优先读取 <data_dir>/auth.json（安装脚本与 Web 用户管理写入）；
  # 也可在此直接配置 users 列表（password_hash 由 loadsim passwd 生成，勿写明文）。
  # 若两者都未配置，服务将启用内置默认账号 admin（默认口令见部署手册）。
  users:
    - username: admin
      password_hash: ""
      role: admin
  # 会话有效期（分钟）
  session_ttl_min: 480
  # 允许访问的网段，留空表示不限制；示例：["192.168.0.0/16", "10.0.0.0/8"]
  allowed_networks: []
  # 脚本 / CLI 访问令牌（可选，与浏览器登录并存）
  token: ""
  # ---------------- HTTPS ----------------
  # 证书存在且此处未显式写 false 时自动启用 HTTPS；
  # 首次部署可执行 loadsim tls init 生成自签名证书（SAN 覆盖本机 IP 与主机名）。
  tls: true
  tls_port: 8443
  # 证书与私钥路径，留空则使用 <data_dir>/tls/server.crt 与 server.key
  tls_cert: ""
  tls_key: ""
  # 纯 HTTP 端口（8088）上浏览器请求的处理方式：browser（仅导航请求跳转，默认）/
  # always（所有请求跳转）/ off（不跳转）。接口调用始终不受影响。
  tls_redirect: off
"""


# --------------------------------------------------------------------- 客户端
class Client(object):
    def __init__(self, base):
        from . import tls as tls_mod

        self.host = base["api"].get("host") or "127.0.0.1"
        if self.host in ("0.0.0.0", "::"):
            self.host = "127.0.0.1"
        self.port = int(base["api"].get("port") or 8088)
        self.token = base["api"].get("token") or os.environ.get("LOADSIM_TOKEN", "")
        self.tls = tls_mod.settings(base)
        self.use_tls = bool(self.tls)

    def _connection(self, timeout):
        if self.use_tls and self.tls:
            context = ssl.create_default_context(cafile=self.tls["cert"])
            return http.client.HTTPSConnection(self.host, int(self.tls["port"]),
                                               timeout=timeout, context=context)
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def request(self, method, path, body=None, timeout=120):
        headers = {"Content-Type": "application/json", "X-Loadsim-Actor": "cli"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        payload = json.dumps(body) if body is not None else None
        attempts = [(True, "HTTPS")] if self.use_tls else [(False, "HTTP")]
        if self.use_tls:
            attempts.append((False, "HTTP"))
        last_error = None
        for secure, _label in attempts:
            conn = self._connection(timeout) if secure else http.client.HTTPConnection(
                self.host, self.port, timeout=timeout)
            try:
                conn.request(method, path, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
            except ConnectionRefusedError:
                last_error = LoadsimError(
                    "DAEMON_UNREACHABLE",
                    "无法连接 loadsimd（%s:%d）。请先执行：systemctl start loadsimd 或 loadsimd"
                    % (self.host, self.port))
                continue
            except (ssl.SSLError, OSError) as exc:
                last_error = LoadsimError("DAEMON_UNREACHABLE", "连接 loadsimd 失败：%s" % exc)
                continue
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            return self._decode(resp, raw)
        raise last_error or LoadsimError("DAEMON_UNREACHABLE", "无法连接 loadsimd")

    def _decode(self, resp, raw):
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            data = {"raw": raw.decode("utf-8", "replace")}
        if resp.status >= 400:
            err = data.get("error") or {}
            raise LoadsimError(err.get("code", "HTTP_%d" % resp.status),
                               err.get("message") or data.get("raw") or "请求失败",
                               field=err.get("field"))
        return data

    def health(self):
        return self.request("GET", "/api/v1/health", timeout=5)


# --------------------------------------------------------------------- 输出
def _print_table(headers, rows, widths=None):
    if not rows:
        print("（无数据）")
        return
    widths = widths or [max(len(str(h)), *(len(str(r[i])) for r in rows)) for i, h in enumerate(headers)]
    widths = [min(w, 48) for w in widths]
    line = "  ".join(str(h).ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("-" * len(line))
    for row in rows:
        print("  ".join(_clip(str(row[i]), widths[i]).ljust(widths[i]) for i in range(len(headers))))


def _clip(text, width):
    return text if len(text) <= width else text[: width - 1] + "…"


def _fmt_ts(value):
    if not value:
        return "-"
    return str(value).replace("T", " ")[:19]


def _resolve_run(client, identifier):
    if not identifier:
        raise LoadsimError("BAD_REQUEST", "请指定 run_id 或 scenario_id")
    if identifier.startswith("run-"):
        return identifier
    data = client.request("GET", "/api/v1/runs?limit=200")
    for row in data.get("items", []):
        if row["scenario_id"] == identifier:
            return row["id"]
    raise LoadsimError("RUN_NOT_FOUND", "未找到场景 %s 的最近运行记录" % identifier)


# --------------------------------------------------------------------- 命令
def _unit_text(task):
    """业务单元的可读描述（固定业务量）。"""
    from . import units as unit_defs

    wu = task.get("work_unit") or {}
    kind = task.get("type")
    if kind == "compute":
        return "%s 次模乘累加（固定）" % unit_defs.human_count(
            wu.get("unit_ops") or unit_defs.COMPUTE_UNIT_OPS)
    if kind == "io":
        return "%s 次 4 KiB 随机写" % unit_defs.human_count(
            wu.get("unit_ops") or unit_defs.IO_UNIT_OPS)
    if kind == "network":
        return "%s 次 HTTP GET" % (wu.get("unit_reqs") or unit_defs.NET_UNIT_REQS)
    total = int(wu.get("unit_bytes") or unit_defs.MEMORY_UNIT_BYTES)
    return "对 %s 连续块顺序读写一遍（%s 访存量）" % (
        unit_defs.human_bytes(total // 2), unit_defs.human_bytes(total))


def cmd_validate(args):
    from .config import load_file
    from .schedule import Schedule

    try:
        cfg = load_file(args.file)
    except LoadsimError as exc:
        print("校验失败：%s" % exc, file=sys.stderr)
        return 1
    print("配置校验通过")
    print("  场景 ID   : %s" % cfg["scenario_id"])
    print("  名称      : %s" % cfg["name"])
    print("  主机标识  : %s" % cfg["host_id"])
    print("  时区      : %s" % (cfg["timezone"] or "系统默认"))
    print("  采样/控制 : %ss / %ss" % (cfg["sample_interval_sec"], cfg["control_interval_sec"]))
    print("  调度      : %s" % Schedule(cfg["schedule"], cfg["timezone"]).describe())
    print("  配置哈希  : %s" % cfg["config_hash"])
    plat = cfg.get("platform") or {}
    if plat:
        print("  平台画像  : %s（NUMA 策略 %s）"
              % (plat.get("resolved_profile") or "自动识别", plat.get("numa_policy") or "auto"))
    print("  任务      :")
    for task in cfg["tasks"]:
        print("    - %-10s %-8s 业务单元=%s" % (task["task_id"], task["type"], _unit_text(task)))
    for warn in cfg.get("warnings") or []:
        print("  ! %s" % warn)
    return 0


def cmd_run(args):
    from .config import load_file

    cfg = load_file(args.file)
    if args.foreground:
        return _run_foreground(cfg, args)
    base = load_base_config(find_config(args.config))
    client = Client(base)
    body = {"scenario": cfg, "note": args.note or "", "auto_start": True}
    data = client.request("POST", "/api/v1/runs", body)
    run_id = data.get("run_id") or data.get("id")
    print("已创建运行：%s（%s）" % (run_id, data.get("status")))
    if args.wait:
        _wait_run(client, run_id, args.duration)
    return 0


def _run_foreground(cfg, args):
    from .daemon import Daemon

    base = load_base_config(find_config(args.config))
    base["log_level"] = args.log_level or base.get("log_level", "INFO")
    from .logutil import setup_logging

    setup_logging(base["log_dir"], base["log_level"], console=True)
    daemon = Daemon(base)
    daemon.exports.start()
    daemon.runtime.start()
    try:
        summary = daemon.runtime.create_run(cfg, note=args.note or "", actor="cli")
        run_id = summary["run_id"]
        print("前台运行中：%s（Ctrl+C 停止）" % run_id)
        deadline = time.time() + args.duration if args.duration else None
        try:
            while True:
                time.sleep(1.0)
                s = daemon.runtime.get_run_summary(run_id)
                if s.get("status") in ("completed", "stopped", "error"):
                    break
                if deadline and time.time() >= deadline:
                    print("达到指定时长，停止运行")
                    break
        except KeyboardInterrupt:
            print("\n收到中断，正在停止…")
        daemon.runtime.stop_run(run_id, actor="cli")
        if args.export:
            for fmt in args.export:
                exp = daemon.exports.submit(run_id, fmt, actor="cli")
                deadline = time.time() + 120
                while time.time() < deadline:
                    row = daemon.store.get_export(exp["id"])
                    if row["status"] in ("done", "failed"):
                        print("导出 %s：%s %s" % (fmt, row["status"], row.get("path") or row.get("message") or ""))
                        break
                    time.sleep(0.5)
        return 0
    finally:
        daemon.runtime.shutdown(stop_runs=False)
        daemon.exports.shutdown()
        daemon.store.close()


def _wait_run(client, run_id, duration=None):
    deadline = time.time() + duration if duration else None
    last = None
    try:
        while True:
            data = client.request("GET", "/api/v1/runs/%s" % run_id)
            status = data.get("status")
            tasks = data.get("tasks") or []
            line = "  ".join("%s=%s(%s/%s)" % (
                t.get("task_id"), t.get("status"),
                t.get("actual_value") if t.get("actual_value") is not None else "-",
                t.get("target_value") if t.get("target_value") is not None else "-") for t in tasks)
            if line != last:
                print("[%s] %s  %s" % (time.strftime("%H:%M:%S"), status, line))
                last = line
            if status in ("completed", "stopped", "error"):
                return
            if deadline and time.time() >= deadline:
                client.request("POST", "/api/v1/runs/%s/stop" % run_id)
                return
            time.sleep(3)
    except KeyboardInterrupt:
        print("\n中断，正在停止运行…")
        client.request("POST", "/api/v1/runs/%s/stop" % run_id)


def cmd_lifecycle(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    run_id = _resolve_run(client, args.target)
    data = client.request("POST", "/api/v1/runs/%s/%s" % (run_id, args.command))
    print("%s 成功：%s 当前状态 %s" % (args.command, run_id, data.get("status")))
    return 0


def cmd_status(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    health = client.health()
    runs = client.request("GET", "/api/v1/runs?limit=50").get("items", [])
    if args.json:
        print(json.dumps({"health": health, "runs": runs}, ensure_ascii=False, indent=2))
        return 0
    print("loadsimd %s  运行 %.0fs  数据库 %s" % (
        health.get("version"), health.get("uptime_sec", 0), health.get("db")))
    rows = []
    for row in runs[:20]:
        detail = client.request("GET", "/api/v1/runs/%s" % row["id"]) if args.detail else {}
        tasks = detail.get("tasks") or []
        rows.append([
            row["id"], row["scenario_id"], row.get("status"),
            _fmt_ts(row.get("start_ts") or row.get("created_at")),
            len(tasks) if tasks else "-",
            detail.get("units_total", "-"),
        ])
    _print_table(["RUN ID", "场景", "状态", "开始时间", "任务数", "业务单元"], rows)
    if args.detail:
        for row in runs[:5]:
            detail = client.request("GET", "/api/v1/runs/%s" % row["id"])
            print("\n[%s] %s" % (detail.get("run_id"), detail.get("status")))
            for task in detail.get("tasks") or []:
                print("  %-10s %-8s %-10s 目标=%s 实际=%s 稳定=%s" % (
                    task.get("task_id"), task.get("load_type"), task.get("status"),
                    task.get("target_value"), task.get("actual_value"),
                    "是" if task.get("stable") else "否"))
    return 0


def cmd_segment(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    run_id = _resolve_run(client, args.run)
    if args.action == "add":
        body = {"name": args.name, "start": args.start, "end": args.end, "task_id": args.task}
        data = client.request("POST", "/api/v1/runs/%s/segments" % run_id, body)
        print("对比段已创建：%s  %s ~ %s" % (data["name"], data["start_ts"], data["end_ts"]))
        return 0
    if args.action == "list":
        items = client.request("GET", "/api/v1/runs/%s/segments" % run_id).get("items", [])
        _print_table(["对比段", "任务", "开始", "结束", "自动"],
                     [[s["name"], s.get("task_id") or "全部", _fmt_ts(s["start_ts"]),
                       _fmt_ts(s["end_ts"]), "是" if s.get("auto") else "否"] for s in items])
        return 0
    if args.action == "rm":
        client.request("DELETE", "/api/v1/runs/%s/segments/%s" % (run_id, args.name))
        print("已删除对比段 %s" % args.name)
        return 0
    if args.action == "compare":
        items = client.request("GET", "/api/v1/runs/%s/compare" % run_id).get("items", [])
        _print_table(["对比段", "单元数", "平均(us)", "P95(us)", "吞吐(个/s)", "成功率(%)"],
                     [[s["name"], s["count"], s["avg_us"], s["p95_us"], s["throughput"], s["success_rate"]]
                      for s in items])
        return 0
    return 1


def cmd_export(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    run_id = _resolve_run(client, args.run)
    formats = args.format or ["xlsx"]
    for fmt in formats:
        data = client.request("POST", "/api/v1/runs/%s/exports" % run_id, {"format": fmt})
        exp_id = data["id"]
        if not args.wait:
            print("已提交导出任务：%s（%s）" % (exp_id, fmt))
            continue
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            row = client.request("GET", "/api/v1/exports/%s" % exp_id)
            if row["status"] in ("done", "failed"):
                print("%s -> %s %s" % (fmt.upper(), row["status"],
                                       row.get("path") or row.get("message") or ""))
                break
            time.sleep(1.0)
        else:
            print("%s 导出超时" % fmt)
    return 0


def cmd_serve(args):
    from .daemon import main as daemon_main

    argv = []
    if args.config:
        argv += ["-c", args.config]
    if args.host:
        argv += ["--host", args.host]
    if args.port:
        argv += ["--port", str(args.port)]
    if getattr(args, "username", None):
        argv += ["--username", args.username]
    if getattr(args, "password", None):
        argv += ["--password", args.password]
    if getattr(args, "allowed_networks", None):
        argv += ["--allowed-networks", args.allowed_networks]
    if getattr(args, "tls", None) is not None:
        argv += ["--tls"] if args.tls else ["--no-tls"]
    if getattr(args, "tls_port", None):
        argv += ["--tls-port", str(args.tls_port)]
    if getattr(args, "tls_cert", None):
        argv += ["--tls-cert", args.tls_cert]
    if getattr(args, "tls_key", None):
        argv += ["--tls-key", args.tls_key]
    return daemon_main(argv)


def cmd_tls(args):
    """HTTPS 证书管理：生成自签名证书 / 查看证书状态。"""
    from . import tls as tls_mod

    base = load_base_config(find_config(args.config))
    action = getattr(args, "action", None) or "info"
    cert, key = tls_mod.paths(base)
    if action == "init":
        hosts = None
        if getattr(args, "hosts", None):
            hosts = [x.strip() for x in args.hosts.replace(";", ",").split(",") if x.strip()]
        info = tls_mod.generate(base, hosts=hosts, force=args.force, days=args.days)
        print("证书已生成：%s" % info["path"])
        print("私钥      ：%s（权限 0600）" % key)
        print("通用名    ：%s" % info["subject"])
        print("SAN       ：%s" % ", ".join(info["alt_names"]))
        print("有效期至  ：%s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info["not_after"])))
        print("指纹SHA256：%s" % info["fingerprint"])
        print("")
        print("下一步：")
        _tls_port = (tls_mod.settings(base) or {}).get("port") or tls_mod.DEFAULT_TLS_PORT
        for line in tls_mod.trust_steps(cert, int((base.get("api") or {}).get("port") or 8088),
                                        int(_tls_port)):
            print("  " + line)
        print("  · 若服务已在运行，请执行：systemctl restart loadsimd")
        return 0

    info = tls_mod.describe(cert)
    if not info:
        print("未找到可用证书或无权读取（%s）。\n可执行 sudo loadsim tls init 生成自签名证书。" % cert)
        return 1
    settings = tls_mod.settings(base)
    print("证书文件  ：%s" % info["path"])
    print("通用名    ：%s" % info["subject"])
    print("颁发者    ：%s" % info["issuer"])
    print("自签名    ：%s" % ("是" if info["self_signed"] else "否"))
    print("SAN       ：%s" % ", ".join(info["alt_names"]))
    print("有效期至  ：%s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info["not_after"])))
    print("指纹SHA256：%s" % info["fingerprint"])
    print("HTTPS     ：%s" % ("已启用，端口 %d" % settings["port"] if settings else "未启用"))
    if settings:
        for url in access_urls((base.get("api") or {}).get("host") or "0.0.0.0", settings["port"],
                               scheme="https"):
            print("访问地址  ：%s" % url)
    return 0


def cmd_passwd(args):
    """生成 / 重置 Web 登录口令（写入 <data_dir>/auth.json，0600）。"""
    from .auth import AuthManager, random_password
    from .util import ensure_dir

    base = load_base_config(find_config(args.config))
    ensure_dir(base["data_dir"])
    manager = AuthManager(base.get("api") or {}, base["data_dir"])
    password = args.password or random_password(args.length)
    manager.reset_password(password, username=args.user)
    from . import tls as tls_mod

    _settings = tls_mod.settings(base)
    if _settings:
        _addr = "https://<服务器IP>:%s/\n证书下载: http://<服务器IP>:%s/loadsim.crt" % (
            _settings["port"], int((base.get("api") or {}).get("port") or 8088))
    else:
        _addr = "http://<服务器IP>:%s/" % int((base.get("api") or {}).get("port") or 8088)
    content = "登录地址: %s\n用户名  : %s\n口令    : %s\n生成时间: %s\n" % (
        _addr, manager.username, password, time.strftime("%Y-%m-%d %H:%M:%S"))
    saved = []
    targets = [os.path.join(base["data_dir"], "admin-password")]
    if os.path.isdir("/etc/loadsim"):
        targets.append("/etc/loadsim/admin-password")
    for path in targets:
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.chmod(path, 0o600)
            if hasattr(os, "chown") and hasattr(os, "geteuid") and os.geteuid() == 0:
                st = os.stat(base["data_dir"])
                os.chown(path, st.st_uid, st.st_gid)
            saved.append(path)
        except OSError:
            continue
    print("登录用户名：%s" % manager.username)
    print("登录口令  ：%s" % password)
    for path in saved:
        print("已保存到  ：%s（权限 0600，请妥善保管）" % path)
    print("如服务正在运行，请执行：systemctl restart loadsimd")
    return 0


def cmd_users(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    action = getattr(args, "action", None)
    if action == "list":
        data = client.request("GET", "/api/v1/users").get("items", [])
        _print_table(["用户名", "角色"], [[u["username"], u["role"]] for u in data])
        return 0
    if action == "add":
        data = client.request("POST", "/api/v1/users", {
            "username": args.username, "password": args.password, "role": args.role})
        print("已新增用户：%s（角色 %s）" % (data["username"], data["role"]))
        return 0
    if action == "remove":
        data = client.request("DELETE", "/api/v1/users/%s" % args.username)
        print("已删除用户：%s" % data.get("deleted"))
        return 0
    if action == "reset":
        data = client.request("POST", "/api/v1/users/reset/%s" % args.username,
                              {"password": args.password} if args.password else {})
        print("已重置用户 %s 口令：%s" % (data["username"], data["password"]))
        return 0
    print("请指定 users 子命令：list | add | remove | reset", file=sys.stderr)
    return 1


def cmd_doctor(args):
    from .selfcheck import run_checks, summarize

    base = load_base_config(find_config(args.config))
    checks = run_checks(base)
    if args.json:
        print(json.dumps({"checks": checks, "summary": summarize(checks)}, ensure_ascii=False, indent=2))
    else:
        print("loadsim %s 环境自检\n" % __version__)
        mark = {"ok": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]"}
        for item in checks:
            print("%s %-14s %s" % (mark.get(item["status"], "[ ?? ]"), item["name"], item["detail"]))
            if item["hint"]:
                print("        -> %s" % item["hint"])
        counts = summarize(checks)
        print("\n合计：通过 %d，警告 %d，失败 %d" % (counts["ok"], counts["warn"], counts["fail"]))
    counts = summarize(checks)
    return 0 if counts["fail"] == 0 else 1


def cmd_cleanup(args):
    from .engines.io import cleanup_files
    from .store import open_store

    base = load_base_config(find_config(args.config))
    removed = 0
    freed = 0
    for directory in args.dir or []:
        r, f = cleanup_files(directory, run_id=args.run)
        removed += r
        freed += f
        print("目录 %s：清理 %d 个文件，释放 %.1f MiB" % (directory, r, f / 1048576.0))
    if args.purge_days:
        store = open_store(base["db_path"])
        result = store.purge_old_data(args.purge_days)
        print("按保留期清理：%s" % result)
        store.close()
    if not args.dir and not args.purge_days:
        print("未指定清理目标。用法：loadsim cleanup --dir /data/loadsim-test [--run <run_id>] [--purge-days 30]")
    return 0


def cmd_scenarios(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    items = client.request("GET", "/api/v1/scenarios").get("items", [])
    _print_table(["场景 ID", "名称", "时区", "更新时间"],
                 [[s["id"], s["name"], s["timezone"] or "-", _fmt_ts(s["updated_at"])] for s in items])
    return 0


def cmd_runs(args):
    base = load_base_config(find_config(args.config))
    client = Client(base)
    items = client.request("GET", "/api/v1/runs?limit=%d" % args.limit).get("items", [])
    _print_table(["RUN ID", "场景", "状态", "创建时间", "备注"],
                 [[r["id"], r["scenario_id"], r["status"], _fmt_ts(r["created_at"]), r.get("note") or ""]
                  for r in items])
    return 0


def cmd_init_config(args):
    path = args.path or "/etc/loadsim/loadsim.yaml"
    if os.path.exists(path) and not args.force:
        print("配置文件已存在：%s（使用 --force 覆盖）" % path, file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(DEFAULT_CONFIG_YAML)
    print("已生成服务配置：%s" % path)
    return 0


def cmd_freq(args):
    """打印逐核实时主频与数据来源（现场确认"能不能采到真实频率"用）。"""
    from .cpufreq import reader

    rd = reader(refresh=True)
    count = max(1, int(args.count))
    interval = max(0.2, float(args.interval))
    for i in range(count):
        info = rd.read()
        cores = info.get("cores") or []
        known = [v for v in cores if v is not None]
        if args.json:
            print(json.dumps({
                "source": info.get("source"), "source_label": info.get("source_label"),
                "nominal": info.get("nominal"), "base": info.get("base"),
                "driver": info.get("driver"), "governor": info.get("governor"),
                "frozen": info.get("frozen"), "note": info.get("note"),
                "cores": cores,
            }, ensure_ascii=False))
        elif i == 0 and not args.quiet:
            print("数据源        : %s（%s）" % (info.get("source_label"), info.get("source")))
            print("标称最高主频  : %s MHz" % (info.get("nominal") or "-"))
            print("基准主频      : %s MHz" % (info.get("base") or "-"))
            print("调频驱动/策略 : %s / %s" % ("有" if info.get("driver") else "无",
                                             info.get("governor") or "-"))
            print("核数          : %d" % len(cores))
            if info.get("note"):
                print("说明          : %s" % info["note"])
            print("")
        if known:
            line = "均值 %7.0f MHz  最低 %7.0f  最高 %7.0f%s" % (
                sum(known) / len(known), min(known), max(known),
                "  [恒定值告警]" if info.get("frozen") else "")
            if args.per_core:
                line += "\n  逐核：" + " ".join("%.0f" % v if v is not None else "-" for v in cores)
            print(line)
        elif not args.json:
            print("本次读取不到主频：%s" % (info.get("note") or "-"))
        if i + 1 < count:
            time.sleep(interval)
    return 0


def cmd_version(args):
    print("loadsim %s（Python %s）" % (__version__, sys.version.split()[0]))
    return 0


# --------------------------------------------------------------------- 入口
def build_parser():
    parser = argparse.ArgumentParser(
        prog="loadsim",
        description="服务器业务负载模拟与性能记录测试软件（loadsim %s）" % __version__)
    parser.add_argument("-c", "--config", help="服务配置文件路径")
    parser.add_argument("--version", action="version", version="loadsim " + __version__)
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("validate", help="校验场景配置文件")
    p.add_argument("-f", "--file", required=True, help="场景配置文件（YAML/JSON）")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("run", help="按场景配置创建并启动运行")
    p.add_argument("-f", "--file", required=True)
    p.add_argument("--note", default="", help="运行备注")
    p.add_argument("--foreground", action="store_true", help="不连接守护进程，直接在前台运行")
    p.add_argument("--duration", type=int, default=0, help="前台运行时最长运行秒数")
    p.add_argument("--wait", action="store_true", help="创建后阻塞并打印运行状态")
    p.add_argument("--export", nargs="*", choices=["csv", "xlsx", "docx", "json"],
                   help="前台运行结束后自动导出")
    p.add_argument("--log-level", default=None)
    p.set_defaults(func=cmd_run)

    for name in ("start", "stop", "pause", "resume"):
        p = sub.add_parser(name, help="%s 指定运行" % name)
        p.add_argument("target", help="run_id 或 scenario_id")
        p.set_defaults(func=cmd_lifecycle, command=name)

    p = sub.add_parser("status", help="查看运行状态")
    p.add_argument("--json", action="store_true")
    p.add_argument("--detail", action="store_true", help="展示各任务目标与实际值")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("segment", help="对比段管理")
    seg_sub = p.add_subparsers(dest="action")
    a = seg_sub.add_parser("add")
    a.add_argument("--run", required=True)
    a.add_argument("--name", required=True)
    a.add_argument("--start", required=True, help="开始时间（ISO 8601 或 Unix 秒）")
    a.add_argument("--end", required=True)
    a.add_argument("--task", default=None)
    b = seg_sub.add_parser("list")
    b.add_argument("--run", required=True)
    c = seg_sub.add_parser("rm")
    c.add_argument("--run", required=True)
    c.add_argument("--name", required=True, help="对比段 ID")
    d = seg_sub.add_parser("compare")
    d.add_argument("--run", required=True)
    p.set_defaults(func=cmd_segment, task=None)

    p = sub.add_parser("export", help="导出测试数据与报告")
    p.add_argument("--run", required=True)
    p.add_argument("--format", nargs="+", choices=["csv", "xlsx", "docx", "json"], default=["xlsx"])
    p.add_argument("--wait", action="store_true", default=True)
    p.add_argument("--timeout", type=int, default=300)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("serve", help="前台启动 REST API 与 Web UI")
    p.add_argument("--host", help="监听地址，0.0.0.0 表示局域网可访问")
    p.add_argument("--port", type=int)
    p.add_argument("--username", help="Web 登录用户名")
    p.add_argument("--password", help="Web 登录口令（本次启动生效）")
    p.add_argument("--allowed-networks", help="允许访问的网段，逗号分隔")
    p.add_argument("--tls", dest="tls", action="store_true", default=None, help="启用 HTTPS")
    p.add_argument("--no-tls", dest="tls", action="store_false", help="禁用 HTTPS")
    p.add_argument("--tls-port", type=int, help="HTTPS 监听端口（默认 8443）")
    p.add_argument("--tls-cert", help="证书文件路径")
    p.add_argument("--tls-key", help="私钥文件路径")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("tls", help="HTTPS 证书管理（init / info）")
    ts = p.add_subparsers(dest="action")
    i = ts.add_parser("init", help="生成自签名证书（SAN 覆盖本机 IP 与主机名）")
    i.add_argument("--hosts", help="追加写入证书的名称/IP，逗号分隔")
    i.add_argument("--days", type=int, default=3650, help="有效期天数，默认 3650")
    i.add_argument("--force", action="store_true", help="强制重新生成")
    j = ts.add_parser("info", help="查看当前证书信息")
    p.set_defaults(func=cmd_tls, target=None)

    p = sub.add_parser("passwd", help="生成或重置 Web 登录口令")
    p.add_argument("--user", help="登录用户名（默认沿用配置）")
    p.add_argument("--password", help="指定口令（默认随机生成）")
    p.add_argument("--length", type=int, default=12, help="随机口令长度，默认 12")
    p.set_defaults(func=cmd_passwd)

    p = sub.add_parser("users", help="用户管理（增加/列出/删除/重置）")
    us = p.add_subparsers(dest="action")
    a = us.add_parser("list", help="列出用户")
    b = us.add_parser("add", help="新增用户")
    b.add_argument("--username", required=True)
    b.add_argument("--password", required=True)
    b.add_argument("--role", choices=["admin", "operator", "viewer"], default="operator")
    c = us.add_parser("remove", help="删除用户")
    c.add_argument("--username", required=True)
    d = us.add_parser("reset", help="重置用户口令")
    d.add_argument("--username", required=True)
    d.add_argument("--password", help="新口令（默认随机生成）")
    p.set_defaults(func=cmd_users, target=None)

    p = sub.add_parser("doctor", help="环境自检")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("freq", help="查看逐核实时 CPU 主频与数据来源")
    p.add_argument("--count", type=int, default=5, help="采样次数（默认 5 次）")
    p.add_argument("--interval", type=float, default=1.0, help="采样间隔秒（默认 1 秒）")
    p.add_argument("--per-core", action="store_true", help="同时打印每核数值")
    p.add_argument("--json", action="store_true", help="以 JSON 输出（脚本解析用）")
    p.add_argument("--quiet", action="store_true", help="不打印表头信息")
    p.set_defaults(func=cmd_freq)

    p = sub.add_parser("cleanup", help="清理 IO 测试文件与过期数据")
    p.add_argument("--dir", action="append", help="测试目录，可多次指定")
    p.add_argument("--run", help="仅清理指定 run 的测试文件")
    p.add_argument("--purge-days", type=int, help="按数据保留天数清理数据库")
    p.set_defaults(func=cmd_cleanup)

    p = sub.add_parser("scenarios", help="列出已保存场景")
    p.set_defaults(func=cmd_scenarios)

    p = sub.add_parser("runs", help="列出运行记录")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_runs)

    p = sub.add_parser("init-config", help="生成服务配置文件模板")
    p.add_argument("path", nargs="?")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init_config)

    p = sub.add_parser("version", help="显示版本")
    p.set_defaults(func=cmd_version)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    if args.command == "segment" and not getattr(args, "action", None):
        print("请指定 segment 子命令：add | list | rm | compare", file=sys.stderr)
        return 1
    try:
        return getattr(args, "func")(args) or 0
    except LoadsimError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
