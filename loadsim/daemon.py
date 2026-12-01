"""loadsimd 守护进程：加载配置、初始化存储、恢复运行、启动 REST + Web UI。"""

import argparse
import atexit
import json
import os
import signal
import sys
import threading
import time

from . import __version__, yamlite
from . import tls as tls_mod
from .api import ApiContext, make_server, serve_forever
from .auth import AuthManager, hash_password
from .collector import capability_probe
from .errors import ErrorCode, LoadsimError
from .exporters.service import ExportService
from .logutil import get_logger, setup_logging
from .jobs import JobManager
from .runtime import Runtime
from .store import open_store
from .util import access_urls, ensure_dir, is_loopback

DEFAULT_BASE = {
    "data_dir": "/var/lib/loadsim",
    "log_dir": "/var/log/loadsim",
    "export_dir": "",
    "log_level": "INFO",
    "retention_days": 30,
    "api": {
        "host": "0.0.0.0",
        "port": 8088,
        "username": "admin",
        "password_hash": "",
        "token": "",
        "session_ttl_min": 480,
        "allowed_networks": [],
        "cookie_secure": False,
        "trust_forwarded_for": False,
        # HTTPS：证书存在且 api.tls 未显式关闭时自动启用
        "tls": None,
        "tls_port": 8443,
        "tls_cert": "",
        "tls_key": "",
        "tls_dir": "",
        "tls_redirect": "off",
    },
    "pid_file": "",
    "export_max_rows": 1000000,
    # 导出并发（1.10.0）：报告与数据导出分队列，各自可配 1~4 个工作线程。
    # 默认各 1——单机 SQLite 只有一个写者，盲目加并发只会让两边都变慢。
    "export": {
        "report_workers": 1,
        "data_workers": 1,
    },
    # 异步作业并发（1.10.0）：comparison 作业与默认队列分开排队
    "jobs": {
        "workers": 1,
        "compare_workers": 1,
    },
}

CONFIG_PATH_CANDIDATES = (
    "/etc/loadsim/loadsim.yaml",
    "/etc/loadsim/loadsim.yml",
    "/etc/loadsim/loadsim.json",
)


def find_config(explicit=None):
    if explicit:
        return explicit
    env = os.environ.get("LOADSIM_CONFIG")
    if env:
        return env
    for path in CONFIG_PATH_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def load_base_config(path=None):
    cfg = json.loads(json.dumps(DEFAULT_BASE))
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        if path.endswith(".json"):
            data = json.loads(text)
        else:
            data = yamlite.loads(text) or {}
        if not isinstance(data, dict):
            raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "服务配置文件根节点应为映射对象")
        for key, value in data.items():
            if key == "api" and isinstance(value, dict):
                cfg["api"].update(value)
            else:
                cfg[key] = value
    # 环境变量覆盖（容器化部署常用）
    cfg["data_dir"] = os.environ.get("LOADSIM_DATA_DIR", cfg["data_dir"])
    cfg["log_dir"] = os.environ.get("LOADSIM_LOG_DIR", cfg["log_dir"])
    cfg["export_dir"] = os.environ.get("LOADSIM_EXPORT_DIR", cfg["export_dir"])
    cfg["log_level"] = os.environ.get("LOADSIM_LOG_LEVEL", cfg["log_level"])
    if os.environ.get("LOADSIM_HOST"):
        cfg["api"]["host"] = os.environ["LOADSIM_HOST"]
    if os.environ.get("LOADSIM_USERNAME"):
        cfg["api"]["username"] = os.environ["LOADSIM_USERNAME"]
    if os.environ.get("LOADSIM_PASSWORD"):
        cfg["api"]["password_hash"] = hash_password(os.environ["LOADSIM_PASSWORD"])
    if os.environ.get("LOADSIM_ALLOWED_NETWORKS"):
        cfg["api"]["allowed_networks"] = os.environ["LOADSIM_ALLOWED_NETWORKS"]
    if os.environ.get("LOADSIM_TOKEN"):
        cfg["api"]["token"] = os.environ["LOADSIM_TOKEN"]
    if os.environ.get("LOADSIM_PORT"):
        cfg["api"]["port"] = int(os.environ["LOADSIM_PORT"])
    if os.environ.get("LOADSIM_TLS"):
        cfg["api"]["tls"] = os.environ["LOADSIM_TLS"]
    if os.environ.get("LOADSIM_TLS_PORT"):
        cfg["api"]["tls_port"] = int(os.environ["LOADSIM_TLS_PORT"])
    if os.environ.get("LOADSIM_TLS_CERT"):
        cfg["api"]["tls_cert"] = os.environ["LOADSIM_TLS_CERT"]
    if os.environ.get("LOADSIM_TLS_KEY"):
        cfg["api"]["tls_key"] = os.environ["LOADSIM_TLS_KEY"]
    if not cfg.get("export_dir"):
        cfg["export_dir"] = os.path.join(cfg["data_dir"], "exports")
    if not cfg.get("pid_file"):
        cfg["pid_file"] = os.path.join(cfg["data_dir"], "loadsimd.pid")
    cfg["db_path"] = os.path.join(cfg["data_dir"], "loadsim.db")
    return cfg


class Daemon(object):
    def __init__(self, base_config, httpd_host=None, httpd_port=None):
        self.base = base_config
        self.log = get_logger()
        ensure_dir(base_config["data_dir"])
        ensure_dir(base_config["log_dir"])
        ensure_dir(base_config["export_dir"])
        self.store = open_store(base_config["db_path"], logger=self.log)
        self.exports = ExportService(self.store, base_config)
        #: 轻量异步作业（多时间段对比等）：进度可查、可取消
        #: 1.10.0 起按种类分队列，并发度取 jobs.workers / jobs.compare_workers
        self.jobs = JobManager(base_config.get("jobs") or {})
        self.runtime = Runtime(self.store, base_config, export_service=self.exports)
        self.auth = AuthManager(base_config.get("api") or {}, base_config["data_dir"], logger=self.log)
        self.httpd = None
        self.httpd_plain = None
        self.host = httpd_host or base_config["api"].get("host") or "0.0.0.0"
        self.port = int(httpd_port or base_config["api"].get("port") or 8088)
        self.tls = tls_mod.settings(base_config)
        self._stopping = threading.Event()

    def check_security(self):
        token = str(self.base["api"].get("token") or "")
        # 认证模式已由 AuthManager 依据用户表 / 令牌自动判定（self.auth.mode）。
        if not is_loopback(self.host) and self.auth.mode == "none":
            raise LoadsimError(
                ErrorCode.PERMISSION_DENIED,
                "监听非本机地址时必须启用访问认证：请配置 api.users（或遗留的 api.username + "
                "api.password_hash），或设置环境变量 LOADSIM_PASSWORD，或使用 loadsim passwd 生成口令；"
                "仅需脚本调用时也可配置 api.token。当前已拒绝启动。",
            )
        if token and len(token) < 16:
            self.log.warning("api.token 长度较短（%d 字符），建议使用 24 字符以上的随机串", len(token))

    def start(self):
        self.check_security()
        self.exports.start()
        self.runtime.start()
        ctx = ApiContext(self.runtime, self.store, self.exports, self.base,
                         token=self.base["api"].get("token") or "", auth=self.auth,
                         jobs=self.jobs)
        if self.tls:
            self._start_tls(ctx)
        else:
            self.httpd = make_server(self.host, self.port, ctx)
            threading.Thread(target=serve_forever, args=(self.httpd,), name="http", daemon=True).start()
            self.log.info("loadsimd %s 已启动：监听 %s:%d（数据目录 %s）",
                          __version__, self.host, self.port, self.base["data_dir"])
            for url in access_urls(self.host, self.port):
                self.log.info("浏览器访问入口：%s", url)
            if not is_loopback(self.host):
                self.log.warning("当前为 HTTP 访问，浏览器会提示“连接不安全”并可能拦截口令提交；"
                                 "执行 loadsim tls init 生成证书后改用 HTTPS 即可消除该提示")
        if self.auth.mode == "password":
            self.log.info("Web 登录账号：%s（口令见 /etc/loadsim/admin-password 或安装输出）",
                          self.auth.default_username)
        elif self.auth.mode == "none":
            self.log.warning("当前未启用访问认证，仅建议在本机调试时使用")
        restored = self.runtime.restore()
        self.log.info("恢复未完成运行：%d 个", restored)
        self._start_stat_backfill()
        self._start_rollup_backfill()
        self._write_pid()
        return self

    def _start_rollup_backfill(self):
        """后台为升级前的历史运行补齐 1 分钟 / 3 分钟 / 1 小时三级曲线汇总。

        1.9.18 起新采样会边采边汇总，但升级前的老数据没有汇总行，查 1 周以上的
        曲线只能回原始表（千万行级要几秒）。这里在启动后台补一次，补完这些历史
        实例的曲线也一起变快；只处理已结束的运行，运行中的交给 runtime 自己维护。
        """

        def _worker():
            try:
                n = self.store.backfill_rollups(logger=self.log)
                if n:
                    self.log.info("曲线汇总回填完成：共 %d 批", n)
            except Exception as exc:                        # noqa: BLE001
                self.log.warning("曲线汇总回填失败（不影响使用，历史曲线仍可回原始表）：%s", exc)

        threading.Thread(target=_worker, name="rollup-backfill", daemon=True).start()

    def _start_stat_backfill(self):
        """后台用已有采样回填“按时间段统计”的汇总桶（只在首次升级后做一次）。"""
        try:
            if self.store.stat_bucket_count() > 0:
                return
            row = self.store._one("SELECT COUNT(*) AS n FROM samples")
        except Exception:                                   # noqa: BLE001
            return
        if not row or not int(row["n"] or 0):
            return

        def _worker():
            try:
                self.store.backfill_stat_buckets(logger=self.log)
            except Exception as exc:                        # noqa: BLE001
                self.log.warning("历史统计回填失败（不影响使用）：%s", exc)

        threading.Thread(target=_worker, name="stat-backfill", daemon=True).start()

    def _start_tls(self, ctx):
        """启用 HTTPS：主监听为 TLS，原端口保留给接口调用并跳转浏览器请求。"""
        tls_port = int(self.tls["port"])
        self.httpd = make_server(self.host, tls_port, ctx, tls=self.tls)
        threading.Thread(target=serve_forever, args=(self.httpd,), name="https", daemon=True).start()
        self.log.info("loadsimd %s 已启动：HTTPS 监听 %s:%d（数据目录 %s）",
                      __version__, self.host, tls_port, self.base["data_dir"])
        for url in access_urls(self.host, tls_port, scheme="https"):
            self.log.info("浏览器访问入口：%s", url)
        self.log.info("HTTPS 证书：%s（下载地址 http://<服务器IP>:%d/loadsim.crt，"
                      "导入“受信任的根证书颁发机构”后浏览器不再告警）",
                      self.tls["cert"], self.port)
        redirect = self.tls["redirect"]
        target = ""
        if redirect != "off":
            target = (access_urls(self.host, tls_port, scheme="https")[0] or "").rstrip("/")
        if self.port == tls_port:
            self.log.warning("api.port 与 api.tls_port 相同（%d），HTTP 端口不可用；"
                             "接口调用与证书下载请改用 HTTPS", self.port)
            return
        # 纯 HTTP 端口始终保留：供 CLI / 脚本调用接口、以及首次访问时下载证书。
        self.httpd_plain = make_server(self.host, self.port, ctx, redirect_base=target or None)
        self.httpd_plain.tls_cert_path = self.tls["cert"]
        threading.Thread(target=serve_forever, args=(self.httpd_plain,),
                         name="http", daemon=True).start()
        if target:
            self.log.info("HTTP 端口 %d 保留用于接口调用与证书下载，浏览器请求自动跳转 %s/",
                          self.port, target)
        else:
            self.log.info("HTTP 端口 %d 保留用于接口调用与证书下载（api.tls_redirect=off，浏览器不跳转）",
                          self.port)

    def _write_pid(self):
        try:
            with open(self.base["pid_file"], "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
        except OSError as exc:
            self.log.warning("写入 PID 文件失败: %s", exc)

    def _remove_pid(self):
        try:
            if os.path.exists(self.base["pid_file"]):
                os.remove(self.base["pid_file"])
        except OSError:
            pass

    def run_forever(self):
        self.start()
        atexit.register(self._remove_pid)

        def _stop(signum, frame):
            self.log.info("收到信号 %s，正在优雅停止…", signum)
            self._stopping.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):
                pass
        try:
            while not self._stopping.is_set():
                time.sleep(0.5)
        finally:
            self.shutdown()

    def shutdown(self):
        self.log.info("正在关闭 loadsimd…")
        try:
            if self.httpd:
                self.httpd.shutdown()
        except Exception:
            pass
        try:
            if self.httpd_plain:
                self.httpd_plain.shutdown()
        except Exception:
            pass
        try:
            self.runtime.shutdown(stop_runs=True)
        except Exception as exc:
            self.log.warning("运行时关闭异常: %s", exc)
        try:
            self.exports.shutdown()
        except Exception:
            pass
        try:
            self.jobs.shutdown()
        except Exception:
            pass
        try:
            self.store.checkpoint()
            self.store.close()
        except Exception:
            pass
        self._remove_pid()
        self.log.info("loadsimd 已停止")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="loadsimd", description="loadsim 守护进程")
    parser.add_argument("-c", "--config", help="服务配置文件路径（默认 /etc/loadsim/loadsim.yaml）")
    parser.add_argument("--host", help="覆盖监听地址（0.0.0.0 表示局域网可访问）")
    parser.add_argument("--port", type=int, help="覆盖监听端口")
    parser.add_argument("--data-dir", help="覆盖数据目录")
    parser.add_argument("--log-level", help="覆盖日志级别")
    parser.add_argument("--username", help="覆盖 Web 登录用户名")
    parser.add_argument("--password", help="设置 Web 登录口令（仅本次启动生效，建议用 loadsim passwd 持久化）")
    parser.add_argument("--allowed-networks", help="允许访问的网段，逗号分隔，如 192.168.0.0/16,10.0.0.0/8")
    parser.add_argument("--tls", dest="tls", action="store_true", default=None,
                        help="启用 HTTPS（默认证书存在即启用）")
    parser.add_argument("--no-tls", dest="tls", action="store_false", help="禁用 HTTPS，仅使用 HTTP")
    parser.add_argument("--tls-port", type=int, help="HTTPS 监听端口（默认 8443）")
    parser.add_argument("--tls-cert", help="证书文件路径（PEM）")
    parser.add_argument("--tls-key", help="私钥文件路径（PEM）")
    parser.add_argument("--tls-generate", action="store_true", help="启动时自动生成自签名证书")
    parser.add_argument("--version", action="version", version="loadsimd " + __version__)
    args = parser.parse_args(argv)

    cfg_path = find_config(args.config)
    try:
        base = load_base_config(cfg_path)
    except (LoadsimError, ValueError) as exc:
        print("配置加载失败: %s" % exc, file=sys.stderr)
        return 2
    if args.data_dir:
        base["data_dir"] = args.data_dir
        base["db_path"] = os.path.join(base["data_dir"], "loadsim.db")
        if not base.get("export_dir") or base["export_dir"].startswith("/var/lib/loadsim"):
            base["export_dir"] = os.path.join(base["data_dir"], "exports")
        base["pid_file"] = os.path.join(base["data_dir"], "loadsimd.pid")
    if args.log_level:
        base["log_level"] = args.log_level
    if args.username:
        base["api"]["username"] = args.username
    if args.password:
        base["api"]["password_hash"] = hash_password(args.password)
    if args.allowed_networks:
        base["api"]["allowed_networks"] = args.allowed_networks
    if getattr(args, "tls", None) is not None:
        base["api"]["tls"] = bool(args.tls)
    if getattr(args, "tls_port", None):
        base["api"]["tls_port"] = args.tls_port
    if getattr(args, "tls_cert", None):
        base["api"]["tls_cert"] = args.tls_cert
    if getattr(args, "tls_key", None):
        base["api"]["tls_key"] = args.tls_key
    if getattr(args, "tls_generate", False):
        try:
            info = tls_mod.ensure(base)
            base["api"]["tls"] = True
            print("已准备 HTTPS 证书：%s（SAN: %s）"
                  % (info.get("path"), ", ".join(info.get("alt_names") or [])))
        except LoadsimError as exc:
            print("生成证书失败：%s" % exc, file=sys.stderr)
            return 2

    setup_logging(base["log_dir"], base["log_level"], console=True)
    log = get_logger()
    log.info("loadsimd %s 启动，配置文件：%s", __version__, cfg_path or "（内置默认）")
    caps = capability_probe()
    try:
        import sqlite3

        log.info("运行环境：Python %s，SQLite %s，数据目录 %s，日志目录 %s（loadsim.log / loadsim-error.log）",
                 sys.version.split()[0], sqlite3.sqlite_version, base.get("data_dir"), base.get("log_dir"))
    except Exception:                                    # noqa: BLE001
        pass
    log.info("平台信息：%s，%s，CPU %s 核，内存 %.0f MiB",
             caps.get("layout") or "%s %s" % (caps["platform"], caps["machine"]),
             caps.get("os") or caps["kernel"], caps["cores"], caps["mem_total_mib"])

    daemon = Daemon(base, args.host, args.port)
    try:
        daemon.run_forever()
    except LoadsimError as exc:
        log.error("启动失败：%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
