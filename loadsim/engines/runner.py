"""任务运行时：进程编排、开环速率下发、业务单元入库、指标计算与判定。

统一 Task 接口（第 7 章）：validate / start / pause / resume / stop / update_target /
collect_metrics / get_status 全部在此实现，分析、导出模块不感知具体负载类型。

负载模型（开环固定速率）：
- 每个任务有唯一的**目标速率** ``target.unit_rate``（业务单元/秒）。工作进程按进程数
  均分该速率，各自用令牌桶每 10 ms 下发一次，绝不因设备响应慢而降速。
- 设备变慢时，排队（在途）增多、延迟升高，超过 ``request_timeout_ms`` 记为超时；
  在途数超过 ``max_in_flight`` 时新单元记为丢弃（DROPPED），但下发速率不变。
- 因此父进程不再做 PID 闭环调节，只负责：汇总吞吐/延迟分布/错误率/在途数，
  并在速率未达到目标时给出告警（例如测试机自身能力不足）。

生命周期（1.9.12 起）：``start()`` / ``stop()`` 必须串行。重复启动会留下一整代
"孤儿"工作进程——父进程已不再登记它们（停不掉），但它们仍向同一个 mp.Queue 上报
业务单元，实测吞吐会成倍虚高于设定值（现场曾出现 64 进程任务变 128 个进程、
设定 20 个/秒而实测 60 多个/秒）。因此加 ``_lifecycle_lock``，并在启动/停止时
按 pid 兜底清理历史工作进程，同时对"存活进程数异常""实测超过设定 1.5 倍"告警。
"""

import math
import os
import shutil
import signal
import threading
import time
import multiprocessing as mp
from collections import deque

from ..control import StabilityTracker, classify_shortfall, tolerance_for, within_tolerance
from ..errors import ErrorCode, LoadsimError
from ..hostinfo import affinity_plan, align_bytes, profile_defaults
from ..logutil import get_logger
from .. import units
from ..units import RATE_UNIT
from ..units import plan as unit_plan
from ..util import clamp, now_iso
from . import ENGINES, METRIC_UNITS
from .base import TaskControl, worker_loop
from .compute import estimate_unit_seconds
from .network import check_reachable

SAFETY_MARGIN_MIB = 512.0
MAX_BUFFERED_UNITS = 4000

#: 强制结束工作进程的信号：POSIX 用 SIGKILL；Windows 无该常量，
#: 退化为 SIGTERM（os.kill 在 Windows 上等同于 TerminateProcess）。
KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)

#: 延迟分布采样容量（保留最近 N 个业务单元的耗时，用于计算分位数）
LATENCY_SAMPLES = 4096

#: 各类型的默认保护参数：最大在途、单元超时、执行线程数
DEFAULTS = {
    "compute": {"max_in_flight": 64, "timeout_ms": 60000, "threads": 1},
    "memory": {"max_in_flight": 16, "timeout_ms": 30000, "threads": 2},
    "io": {"max_in_flight": 64, "timeout_ms": 30000, "threads": 4},
    "network": {"max_in_flight": 256, "timeout_ms": 10000, "threads": 4},
}

#: 速率爬坡默认时长（秒）
DEFAULT_RAMP_SEC = 300


def _pct_text(value, unit="%"):
    if value is None:
        return "-"
    return ("%.1f" % value) + unit


def _child_alive(pid):
    """判断 ``pid`` 是否仍是本进程的存活子进程（Linux 读 /proc，其它平台退回 kill 0）。

    必须校验 ppid，避免子进程退出后 pid 被系统复用、误杀无关进程。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        with open("/proc/%d/stat" % pid, "rb") as fh:
            data = fh.read().decode("ascii", "replace")
        # comm 字段可能含空格/括号，从最后一个 ')' 之后开始解析
        tail = data[data.rfind(")") + 2:].split()
        state, ppid = tail[0], int(tail[1])
        return ppid == os.getpid() and state != "Z"
    except (IOError, OSError, IndexError, ValueError):
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _worker_bootstrap(kind, params, ctl, queue, index):
    """模块级子进程入口，保证 spawn 模式下可序列化。"""
    from .base import worker_loop as _loop

    _loop(kind, params, ctl, queue, index, ENGINES[kind].run)


class _LatencyWindow(object):
    """业务单元耗时的滑动样本（单调时钟采集），用于分位数统计。"""

    def __init__(self, cap=LATENCY_SAMPLES):
        self.samples = deque(maxlen=max(64, int(cap)))

    def add(self, dur_us):
        if dur_us and dur_us > 0:
            self.samples.append(float(dur_us))

    def stats(self):
        if not self.samples:
            return {"avg_ms": 0.0, "p50_ms": 0.0, "p90_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
        data = sorted(self.samples)
        n = len(data)

        def pick(p):
            idx = min(n - 1, max(0, int(round(p * (n - 1)))))
            return data[idx] / 1000.0

        return {
            "avg_ms": sum(data) / n / 1000.0,
            "p50_ms": pick(0.50),
            "p90_ms": pick(0.90),
            "p99_ms": pick(0.99),
            "max_ms": data[-1] / 1000.0,
        }


class TaskRuntime(object):
    def __init__(self, run_id, task_cfg, scenario_cfg, queue, ctx=None, store=None):
        self.log = get_logger()
        self.run_id = run_id
        self.cfg = task_cfg
        self.task_id = task_cfg["task_id"]
        self.load_type = task_cfg["type"]
        self.scenario = scenario_cfg
        self.queue = queue
        self.ctx = ctx or mp.get_context()
        self._store = store

        self.target = dict(task_cfg["target"])
        #: 场景构建时的目标基准值（分时段负载强度按比例折算时使用）
        self._target_base = dict(self.target)
        self.control = dict(task_cfg["control"])
        self.work_unit = dict(task_cfg["work_unit"])
        self.safety = dict(task_cfg.get("safety") or {})
        #: 业务单元的固定业务量（计算 100 万次模乘累加 / 内存 100 MiB 遍历 /
        #: IO 1000 次 4 KiB 随机写 / 网络 1 次 HTTP GET），见 loadsim.units
        self.unit_plan = unit_plan(self.load_type, self.work_unit, self.target)

        self.ctl = None
        self.workers = []
        self.worker_count = 0
        #: 生命周期互斥：start/stop 必须串行，否则并发调用会 spawn 出两代工作进程，
        #: 上一代失去登记后仍在注入，实测吞吐成倍虚高。
        self._lifecycle_lock = threading.RLock()
        #: 本任务创建过的全部子进程 pid（含登记已被覆盖的老代次），用于兜底清理
        self._worker_pids = set()
        self._stray_check_at = 0.0
        self._over_rate_hits = 0
        self.status = "inactive"
        self.error_code = None
        self.message = ""
        self.started_at = None
        self.stopped_at = None
        self.paused_by_user = False

        # ---- 开环速率（唯一的负载量控制方式）
        self.rate = 0.0                 # 目标：业务单元/秒（全任务合计）
        self.ramp_sec = DEFAULT_RAMP_SEC
        self.max_in_flight = 0
        self.timeout_ms = 30000
        self.threads = 1

        self.stability = StabilityTracker(self.control.get("settle_sec", 60))
        self.effort = 1.0               # 开环下表示"爬坡进度"，仅用于展示与判定
        self.target_value = None
        self.actual = {}
        self.primary_metric = "unit_rate"
        self.primary_target = None

        self.units_total = 0
        self.units_ok = 0
        self.units_fail = 0
        self.bytes_total = 0
        self.ops_total = 0
        self.dur_sum_us = 0
        self.ops_live = 0
        self.bytes_live = 0
        self._unit_seq = 0
        self._db_buffer = []
        self._last_flush = time.monotonic()
        self._window = []          # (mono_ts, count)
        self._latency = _LatencyWindow()
        self._err_counts = {}
        self._worker_stats = {}
        self._rss_mib = 0.0
        self._warnings = []
        self._io_dirs = set()
        self._io_files = []
        self._limited_events = set()
        self._start_mono = None
        self._last_control = time.monotonic()
        self._affinity = []
        self._profile = ((scenario_cfg or {}).get("platform") or {}).get("resolved_profile") or ""

        self._recompute_derived()

    # ------------------------------------------------------------------ 派生量
    def _primary_metric(self):
        # 开环模型下主指标统一为"业务单元吞吐（个/秒）"：固定压力下的响应延迟
        # 才是要被观察的对象，吞吐达标即说明下发速率被如实执行。
        return "unit_rate"

    def _primary_target(self):
        return float(self.rate or 0.0)

    def _unit_seconds(self):
        """单个业务单元在本机的理论耗时（用于默认速率/超时提示）。"""
        if self.load_type == "compute":
            return estimate_unit_seconds(int(self.work_unit.get("unit_ops") or units.COMPUTE_UNIT_OPS))
        if self.load_type == "memory":
            # 1.6 GiB 访存（100 MiB 块 × 8 遍读写），按 7 GB/s 估算
            return units.MEMORY_UNIT_BYTES / 8e9
        if self.load_type == "io":
            # 40000 次 4 KiB 随机写（约 156 MiB），按 300 MB/s 估算
            return units.IO_UNIT_BYTES / 300e6
        # 2000 次 HTTP GET：协议栈往返开销 + 约 78 MiB 报文传输
        return 0.0004 * max(1, units.NET_UNIT_REQS) + \
            units.NET_UNIT_TOTAL_BYTES * 8 / 1e6 / 3000.0

    def _legacy_rate(self):
        """兼容旧配置：把利用率/带宽/IOPS 目标折算成"业务单元/秒"。"""
        from ..collector import cpu_count

        t = self.target
        try:
            if self.load_type == "compute":
                util = float(t.get("cpu_util_percent") or 0)
                if util <= 0:
                    return 0.0
                unit_sec = max(1e-3, self._unit_seconds())
                return max(0.01, cpu_count() * util / 100.0 / unit_sec)
            if self.load_type == "memory":
                if t.get("target_bandwidth_mbps"):
                    return float(t["target_bandwidth_mbps"]) * 1e6 / 8.0 / max(1, units.MEMORY_UNIT_BYTES)
                return 0.0
            if self.load_type == "io":
                if t.get("target_iops"):
                    return float(t["target_iops"]) / float(units.IO_UNIT_OPS)
                if t.get("target_bandwidth_mbps"):
                    return (float(t["target_bandwidth_mbps"]) * 1e6 / 8.0
                            / max(1, units.IO_UNIT_BYTES))
                return 0.0
            if t.get("target_pps"):
                return float(t["target_pps"]) / float(units.NET_UNIT_REQS)
            if t.get("target_mbps"):
                return (float(t["target_mbps"]) * 1e6 / 8.0
                        / max(1, units.NET_UNIT_BYTES))
        except (TypeError, ValueError):
            return 0.0
        return 0.0

    def _recompute_derived(self):
        from ..collector import cpu_count

        cores = cpu_count()
        defaults = DEFAULTS.get(self.load_type, DEFAULTS["network"])
        t = self.target
        if self.load_type == "compute":
            n = int(t.get("workers") or 0)
            self.worker_count = n if n > 0 else max(1, cores)
            prof = profile_defaults(self._profile)
            cap = int(prof.get("compute_workers_cap") or 128) \
                if self._profile in ("kunpeng920", "kunpeng", "generic_aarch64") else 1024
            self.worker_count = min(self.worker_count, cap, 1024)
            self.threads = max(1, min(int(t.get("threads") or defaults["threads"]), 256))
            self.max_in_flight = int(t.get("max_in_flight") or defaults["max_in_flight"])
        elif self.load_type == "memory":
            self.worker_count = max(1, min(int(t.get("workers") or 1), 32))
            self.threads = max(1, min(int(t.get("concurrency") or defaults["threads"]), 64))
            self.max_in_flight = int(t.get("max_in_flight") or defaults["max_in_flight"])
        elif self.load_type == "io":
            self.worker_count = max(1, min(int(t.get("workers") or 1), 32))
            self.threads = max(1, min(int(t.get("concurrency") or defaults["threads"]), 256))
            self.max_in_flight = int(t.get("max_in_flight") or defaults["max_in_flight"])
        else:
            if str(t.get("role") or "client") == "server":
                # 服务端只做非阻塞应答（单进程 selectors 循环），不按速率下发
                self.worker_count = 1
                self.threads = 1
            else:
                # 单网卡只用 1 个进程处理全部连接；多网卡按网卡数铺开，
                # 每张网卡一个工作进程（可用 workers 显式覆盖）。
                nics = [x for x in (t.get("bind_interfaces") or []) if x]
                want = int(t.get("workers") or 0) or (len(nics) or 1)
                self.worker_count = max(1, min(want, 64))
                self.threads = max(1, min(int(t.get("connections") or defaults["threads"]), 512))
            self.max_in_flight = int(t.get("max_in_flight") or defaults["max_in_flight"])
        self.max_in_flight = max(1, min(self.max_in_flight, 200000))
        self.timeout_ms = int(t.get("request_timeout_ms") or t.get("timeout_ms") or defaults["timeout_ms"])
        self.timeout_ms = max(10, min(self.timeout_ms, 3600000))
        try:
            self.ramp_sec = max(0.0, min(float(t.get("ramp_sec") if t.get("ramp_sec") is not None
                                               else DEFAULT_RAMP_SEC), 86400.0))
        except (TypeError, ValueError):
            self.ramp_sec = DEFAULT_RAMP_SEC

        rate = t.get("unit_rate")
        if rate is None:
            rate = self._legacy_rate()
            if rate > 0:
                self.target["unit_rate"] = round(rate, 4)
        try:
            self.rate = max(0.0, float(rate or 0.0))
        except (TypeError, ValueError):
            self.rate = 0.0
        self.primary_metric = self._primary_metric()
        self.primary_target = self._primary_target()
        if self.load_type == "network" and str(t.get("role") or "client") == "server":
            # 服务端是被测目标：不设下发速率，吞吐即其处理能力
            self.rate = 0.0
            self.primary_target = None
        self.unit_plan = unit_plan(self.load_type, self.work_unit, self.target)
        self.unit_plan["rate"] = round(self.rate, 4)

    def _rate_per_worker(self):
        if self.worker_count <= 0:
            return 0.0
        return self.rate / float(self.worker_count)

    # ------------------------------------------------------------------ 参数集
    def _base_params(self):
        t = self.target
        p = {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "load_type": self.load_type,
            "max_in_flight": max(1, int(math.ceil(self.max_in_flight / float(max(1, self.worker_count))))),
            "timeout_ms": self.timeout_ms,
            "threads": self.threads,
        }
        if self.load_type == "compute":
            p.update(
                unit_ops=int(self.unit_plan.get("target_ops") or 0) or units.COMPUTE_UNIT_OPS,
                # 单元内的分片数：默认 1；配 workers=1 + shards=N 可把单个单元摊到多核
                shards=max(1, min(int(t.get("shards") or 0) or self._auto_shards(), 512)),
                affinity=list((self._affinity or [None])[0] or t.get("affinity") or []),
            )
        elif self.load_type == "memory":
            p.update(
                unit_bytes=int(self.unit_plan.get("target_bytes") or 0) or units.MEMORY_UNIT_BYTES,
                block_kib=int(t.get("block_kib") or 64),
                passes=max(1, int(t.get("passes") or 0) or units.MEMORY_UNIT_PASSES),
            )
        elif self.load_type == "io":
            per_worker = max(16.0, float(t.get("file_size_mib") or 1024) / max(1, self.worker_count))
            p.update(
                directory=t.get("directory"),
                directories=list(t.get("directories") or [t.get("directory")]),
                block_kib=int(t.get("block_kib") or 4),
                pattern=t.get("pattern", "random"),
                read_ratio=self._read_ratio(),
                fsync_ratio=float(t.get("fsync_ratio") or 0.0),
                direct_io=bool(t.get("direct_io")),
                unit_ops=int(self.unit_plan.get("target_ops") or 0) or units.IO_UNIT_OPS,
                file_bytes=int(per_worker * 1048576),
            )
        else:
            role = t.get("role", "client")
            port = int(t.get("local_port") or 0) or int(t.get("remote_port") or 8080) \
                if role == "server" else int(t.get("remote_port") or 8080)
            p.update(
                protocol="http",
                role=role,
                host=t.get("remote_host", "127.0.0.1"),
                port=port,
                bind_host=t.get("bind_host") or "0.0.0.0",
                bind_interfaces=list(t.get("bind_interfaces") or []),
                request_bytes=int(t.get("request_bytes") or units.NET_REQUEST_BYTES),
                response_bytes=int(t.get("response_bytes") or units.NET_RESPONSE_BYTES),
                path=t.get("path") or "/",
                unit_reqs=int(self.unit_plan.get("target_ops") or 0) or units.NET_UNIT_REQS,
            )
        return p

    def _auto_shards(self):
        """单元内分片数：只开 1 个进程时可把单个单元摊到多核，多进程时每进程满核。"""
        from ..collector import cpu_count

        cores = max(1, cpu_count())
        if self.worker_count <= 1 and bool(self.target.get("spread_cores", True)):
            return cores
        return 1

    def _read_ratio(self):
        text = str(self.target.get("read_write_ratio") or "0:100")
        try:
            r, w = text.split(":")
            total = float(r) + float(w)
            return float(r) / total if total else 0.0
        except (ValueError, ZeroDivisionError):
            return 0.0

    @staticmethod
    def _available_mib():
        from ..collector import available_memory_mib

        return available_memory_mib() or 0.0

    # ------------------------------------------------------------------ 预检查
    def preflight(self):
        """启动前检查，返回 [(level, code, message)]。"""
        checks = []
        t = self.target
        if self.rate <= 0 and not (self.load_type == "network" and t.get("role") == "server"):
            checks.append(("error", ErrorCode.CFG_VALIDATION_FAILED,
                           "目标速率必须大于 0（单位：%s）" % RATE_UNIT))
        if self.load_type == "compute":
            from ..collector import cpu_count

            cores = cpu_count()
            aff = t.get("affinity") or []
            bad = [c for c in aff if c < 0 or c >= cores]
            if bad:
                checks.append(("error", ErrorCode.CFG_VALIDATION_FAILED,
                               "affinity 中的 CPU 序号超出范围 %s（共 %d 核）" % (bad, cores)))
            unit_sec = max(1e-3, self._unit_seconds())
            need = self.rate * unit_sec / max(1, min(cpu_count(), self.worker_count * self.threads))
            if need > 0.95:
                checks.append(("warn", ErrorCode.TARGET_LIMITED,
                               "目标 %s 个/秒 已接近本机计算能力上限（单单元约 %.2f 秒，"
                               "可用 %d 个工作进程）：实际吞吐可能低于目标、延迟会上升"
                               % (_num(self.rate), unit_sec,
                                  self.worker_count * self.threads)))
            if self.timeout_ms / 1000.0 < unit_sec * 1.5:
                checks.append(("warn", ErrorCode.TARGET_LIMITED,
                               "单元超时 %d ms 小于单个计算单元的预计耗时 %.0f ms，"
                               "将出现大量超时记录" % (self.timeout_ms, unit_sec * 1000)))
        elif self.load_type == "memory":
            need_mib = self.threads * self.worker_count * (units.MEMORY_UNIT_BLOCK_BYTES / 1048576.0)
            avail = self._available_mib()
            if avail and need_mib > avail - SAFETY_MARGIN_MIB:
                checks.append(("error", ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                               "内存遍历的工作区需要 %.0f MiB（%d 进程 × %d 线程 × 100 MiB），"
                               "超过可用内存 %.0f MiB，请减少 workers/concurrency"
                               % (need_mib, self.worker_count, self.threads, avail)))
        elif self.load_type == "io":
            directory = t.get("directory") or ""
            if not directory or not os.path.isabs(directory):
                checks.append(("error", ErrorCode.IO_DIR_INVALID, "测试目录必须为绝对路径"))
            else:
                try:
                    os.makedirs(directory, exist_ok=True)
                except OSError as exc:
                    checks.append(("error", ErrorCode.IO_DIR_INVALID, "无法创建测试目录: %s" % exc))
                else:
                    if not os.access(directory, os.W_OK):
                        checks.append(("error", ErrorCode.PERMISSION_DENIED, "测试目录不可写"))
                    need_bytes = float(t.get("file_size_mib") or 1024) * 1048576 * 1.1
                    try:
                        usage = shutil.disk_usage(directory)
                        if usage.free < need_bytes:
                            checks.append(("error", ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                                           "磁盘可用空间不足：需要 %.0f MiB，可用 %.0f MiB"
                                           % (need_bytes / 1048576, usage.free / 1048576)))
                    except OSError:
                        pass
                if t.get("direct_io"):
                    align_kib = max(4, align_bytes() // 1024)
                    block_kib = int(t.get("block_kib") or 4)
                    if block_kib % align_kib:
                        checks.append(("warn", ErrorCode.TARGET_LIMITED,
                                       "O_DIRECT 要求块大小为 %d KiB 的整数倍，已由 %d KiB 自动上调"
                                       % (align_kib, block_kib)))
            if self.rate * units.IO_UNIT_BYTES / 1048576.0 > 2000:
                checks.append(("warn", ErrorCode.TARGET_LIMITED,
                               "目标写入量约 %.0f MiB/s，可能超过磁盘能力，实际延迟会显著上升"
                               % (self.rate * units.IO_UNIT_BYTES / 1048576.0)))
        else:
            if t.get("role") == "server":
                import socket

                listen_port = int(t.get("local_port") or 0) or int(t.get("remote_port") or 8080)
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind((t.get("bind_host") or "0.0.0.0", listen_port))
                except OSError as exc:
                    checks.append(("error", ErrorCode.PERMISSION_DENIED,
                                   "服务端端口 %s 无法监听: %s" % (listen_port, exc)))
                finally:
                    s.close()
            else:
                host = t.get("remote_host")
                port = int(t.get("remote_port") or 8080)
                timeout = min(1.0, max(0.3, self.timeout_ms / 1000.0))
                ok, code, msg = False, None, ""
                for attempt in range(5):
                    ok, code, msg = check_reachable(host, port, "tcp", timeout)
                    if ok:
                        break
                    if attempt < 4:
                        time.sleep(0.6)
                if not ok:
                    msg = ("%s（已重试 5 次，约 3 秒；执行线程会按 Keep-Alive 复用连接并自动重连，"
                           "请确认服务端任务在监听 %s:%s）" % (msg, host, port))
                checks.append(("info" if ok else "warn", code or ErrorCode.OK, msg))
                mbps = self.rate * units.NET_UNIT_BYTES * 8 / 1e6
                try:
                    from ..hostinfo import list_nics

                    speeds = [n.get("speed_mbps") or 0 for n in list_nics()]
                    link = max(speeds) if speeds else 0
                except Exception:                    # noqa: BLE001
                    link = 0
                if link and mbps > link * 0.7:
                    checks.append(("warn", ErrorCode.TARGET_LIMITED,
                                   "目标 %s 个请求/秒 约合 %.0f Mbps，已超过网卡速率 %.0f Mbps 的 70%%，"
                                   "可能影响同链路其它业务；建议降低速率或改用独立网卡"
                                   % (_num(self.rate), mbps, link)))
        return checks

    def _warn(self, code, message):
        key = (code, message)
        if key in self._limited_events:
            return
        self._limited_events.add(key)
        self._warnings.append({"code": code, "message": message, "ts": now_iso()})
        self.log.warning("[%s/%s] %s", self.run_id, self.task_id, message)

    # ------------------------------------------------------------------- 生命周期
    def start(self):
        """启动任务：与 stop() 串行，重复调用安全短路（1.9.12 起）。"""
        with self._lifecycle_lock:
            if self.status in ("running", "paused"):
                return
            # spawn 几十个工作进程需要数百毫秒～数秒，这段时间内若被再次调用 start()
            # 会再铺一代进程、把 self.workers/self.ctl 覆盖掉，老的一代就再也停不掉了。
            # 锁把这个窗口关掉，并在启动前顺带清理任何残留的历史进程。
            self._reap_strays()
            self._start_workers()

    def _start_workers(self):
        if self.status in ("running", "paused"):
            return
        checks = self.preflight()
        errors = [c for c in checks if c[0] == "error"]
        for level, code, msg in checks:
            if level == "warn":
                self._warn(code, msg)
        if errors:
            self.status = "error"
            self.error_code = errors[0][1]
            self.message = errors[0][2]
            raise LoadsimError(self.error_code, self.message, field="tasks.%s" % self.task_id)

        if self.load_type == "compute":
            explicit = list(self.target.get("affinity") or [])
            policy = self.target.get("numa_aware") or "auto"
            if policy == "auto":
                policy = ((self.scenario or {}).get("platform") or {}).get("numa_policy") or "auto"
            if explicit:
                self._affinity = [explicit] * self.worker_count
            else:
                self._affinity = affinity_plan(self.worker_count, policy)

        self.log.info("[%s/%s] 启动任务：类型=%s 进程=%s 线程=%s 速率=%.3f %s 最大在途=%s 超时=%sms 爬坡=%ss",
                      self.run_id, self.task_id, self.load_type, self.worker_count, self.threads,
                      self._rate_per_worker(), RATE_UNIT, self.max_in_flight,
                      self.timeout_ms, int(self.ramp_sec))
        self.ctl = TaskControl(
            self.ctx,
            effort=0.0,
            unit_rate=self._rate_per_worker(),
            ramp_sec=self.ramp_sec,
            max_in_flight=max(1, int(math.ceil(self.max_in_flight / float(max(1, self.worker_count))))),
            timeout_ms=self.timeout_ms,
        )
        self.workers = []
        params = self._base_params()
        if self.load_type == "io":
            self._prepare_io_files(params)
        for idx in range(self.worker_count):
            self._spawn(idx, params)
        self.status = "running"
        self.started_at = self.started_at or now_iso()
        self.stopped_at = None
        self._start_mono = time.monotonic()
        self._last_control = time.monotonic()

    def preflight_warns(self):
        return [(lv, code, msg) for lv, code, msg in self.preflight() if lv == "warn"]

    def _prepare_io_files(self, params):
        directories = params.get("directories") or [params["directory"]]
        for d in directories:
            self._io_dirs.add(d)
        self._io_files = []
        for idx in range(self.worker_count):
            directory = directories[idx % len(directories)]
            path = os.path.join(directory, "loadsim_%s_%s_w%d.dat" % (self.run_id, self.task_id, idx))
            self._io_files.append(path)

    def _spawn(self, idx, params=None):
        params = dict(params or self._base_params())
        if self.load_type == "compute" and self._affinity:
            pin = self._affinity[idx] if idx < len(self._affinity) else []
            params["affinity"] = list(pin)
        if self.load_type == "io":
            if idx < len(self._io_files):
                directory = os.path.dirname(self._io_files[idx])
                params = dict(params, directory=directory, file_path=self._io_files[idx])
            else:
                directories = params.get("directories") or [params["directory"]]
                directory = directories[idx % len(directories)]
                path = os.path.join(directory, "loadsim_%s_%s_w%d.dat" % (self.run_id, self.task_id, idx))
                self._io_files.append(path)
                params = dict(params, directory=directory, file_path=path)
        proc = self.ctx.Process(
            target=_worker_bootstrap,
            args=(params["load_type"], params, self.ctl, self.queue, idx),
            name="%s-w%d" % (self.task_id, idx),
            daemon=True,
        )
        proc.start()
        if proc.pid:
            self._worker_pids.add(int(proc.pid))
        self.workers.append(proc)

    def pause(self, by_user=True):
        if self.ctl is None:
            return
        self.ctl.paused.set()
        self.status = "paused"
        if by_user:
            self.paused_by_user = True
        self.log.info("[%s/%s] 已暂停", self.run_id, self.task_id)

    def resume(self, by_user=True):
        if self.ctl is None:
            return
        self.ctl.paused.clear()
        self.status = "running"
        if by_user:
            self.paused_by_user = False
        self._last_control = time.monotonic()
        self.log.info("[%s/%s] 已恢复", self.run_id, self.task_id)

    def stop(self, cleanup=True):
        """停止任务：与 start() 串行，并兜底清理未登记的历史工作进程（1.9.12 起）。"""
        with self._lifecycle_lock:
            self._stop_workers(cleanup=cleanup)
            self._reap_strays()

    def _stop_workers(self, cleanup=True):
        if self.ctl is not None:
            self.ctl.stop.set()
            self.ctl.paused.clear()
        deadline = time.monotonic() + 6.0
        for proc in self.workers:
            if proc.is_alive():
                proc.join(timeout=max(0.1, deadline - time.monotonic()))
        for proc in self.workers:
            if proc.is_alive():
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
        for proc in self.workers:
            if proc.is_alive():
                try:
                    proc.join(timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
        for proc in self.workers:
            if proc.is_alive():
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        for proc in self.workers:
            try:
                proc.join(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
        self.workers = []
        self.status = "stopped"
        self.stopped_at = now_iso()
        self.flush_db(force=True)
        if cleanup and self.load_type == "io" and self.safety.get("cleanup", True):
            removed = 0
            for path in self._io_files:
                try:
                    if os.path.exists(path):
                        os.remove(path)
                        removed += 1
                except OSError:
                    pass
            self.log.info("[%s/%s] 已清理测试文件 %d 个", self.run_id, self.task_id, removed)

    # ------------------------------------------------------------------ 进程清理
    def _reap_strays(self, timeout=2.0):
        """强制清理本任务创建过、仍存活却已不被登记的工作进程，返回清理数量。

        只处理 ppid 指向本进程的 pid，不会误伤其它进程。用于兜住"重复启动"、
        "参数变更重启"等场景下遗留的一整代孤儿工作进程——它们若不清理，会继续
        按旧速率向同一队列上报业务单元，实测吞吐成倍虚高。
        """
        strays = sorted(p for p in list(self._worker_pids) if _child_alive(p))
        if not strays:
            self._worker_pids = set()
            return 0
        self.log.warning("[%s/%s] 检测到 %d 个未退出的历史工作进程，强制清理：%s%s",
                         self.run_id, self.task_id, len(strays),
                         strays[:8], " 等" if len(strays) > 8 else "")
        for pid in strays:
            try:
                os.kill(pid, KILL_SIGNAL)
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and any(_child_alive(p) for p in strays):
            time.sleep(0.05)
        try:
            mp.active_children()          # 回收已退出的子进程，避免僵尸堆积
        except Exception:  # noqa: BLE001
            pass
        self._worker_pids = {p for p in self._worker_pids if _child_alive(p)}
        return len(strays)

    def mark_completed(self):
        self.status = "completed"
        self.stopped_at = now_iso()

    # ------------------------------------------------------------------ 热更新
    #: 受"负载强度"折算影响的目标字段
    UTIL_TARGET_FIELDS = ("unit_rate", "cpu_util_percent", "target_bandwidth_mbps",
                          "target_mbps", "target_iops", "target_pps")

    def apply_utilization(self, util, base_util):
        """按生效时间段的负载强度等比例调整目标速率（平滑过渡用）。

        开环模型下，负载强度直接折算到"每秒业务单元数"：不重启工作进程，
        由生成器按 ``ramp_sec`` 平滑爬坡到新速率。
        """
        try:
            util = float(util)
            base_util = float(base_util)
        except (TypeError, ValueError):
            return False
        if base_util <= 0 or util <= 0:
            return False
        scale = util / base_util
        changed = False
        for key in self.UTIL_TARGET_FIELDS:
            if key not in self._target_base:
                continue
            try:
                value = round(float(self._target_base[key]) * scale, 4)
            except (TypeError, ValueError):
                continue
            old = self.target.get(key)
            if old is None or abs(float(old) - value) > 1e-6:
                self.target[key] = value
                changed = True
        if not changed:
            return False
        self._recompute_derived()
        if self.ctl is not None:
            self.ctl.set_unit_rate(self._rate_per_worker())
        return True

    def apply_unit_rate(self, rate):
        """把目标速率直接设为该生效时间段指定的值（个/秒）。

        与 ``apply_utilization`` 的区别：这里给的是“绝对值”，不是按基准按比例缩放，
        用于新版向导中“每个生效时间段直接选业务单元加载速度”的场景。
        """
        try:
            rate = float(rate)
        except (TypeError, ValueError):
            return False
        if rate <= 0:
            return False
        old = self.target.get("unit_rate")
        if old is not None and abs(float(old) - rate) < 1e-6:
            return False
        self.target["unit_rate"] = round(rate, 4)
        self._recompute_derived()
        if self.ctl is not None:
            self.ctl.set_unit_rate(self._rate_per_worker())
        return True

    def base_unit_rate(self):
        """场景配置的基准速率（个/秒），用于生效时间段未指定该类型时恢复。"""
        try:
            return float(self._target_base.get("unit_rate") or self.target.get("unit_rate") or 0)
        except (TypeError, ValueError):
            return 0.0

    def update_target(self, patch):
        """运行中调整目标（FR-06），返回生效的新目标。"""
        patch = dict(patch or {})
        changed = {}
        allowed = ("unit_rate", "cpu_util_percent", "memory_mib", "memory_percent", "target_iops",
                   "target_bandwidth_mbps", "target_mbps", "target_pps", "connections", "workers",
                   "concurrency", "threads", "max_in_flight", "request_timeout_ms",
                   "read_write_ratio", "pattern", "fsync_ratio", "direct_io", "file_size_mib",
                   "affinity", "remote_host", "remote_port", "protocol", "role", "ramp_sec",
                   "shards", "block_kib")
        for key, value in patch.items():
            if key in allowed:
                old = self.target.get(key)
                self.target[key] = value
                if key in self.UTIL_TARGET_FIELDS:
                    self._target_base[key] = value
                if old != value:
                    changed[key] = {"old": old, "new": value}
            else:
                raise LoadsimError(ErrorCode.BAD_REQUEST, "不支持的任务参数：%s" % key, field=key)

        need_restart = any(k in changed for k in (
            "workers", "concurrency", "threads", "max_in_flight", "request_timeout_ms",
            "affinity", "shards", "block_kib", "pattern", "direct_io", "file_size_mib",
            "remote_host", "remote_port", "protocol", "role", "connections"))
        self._recompute_derived()
        if self.ctl is not None:
            if need_restart and self.status in ("running", "paused"):
                self.log.info("[%s/%s] 参数变更需要重启工作进程", self.run_id, self.task_id)
                was_paused = self.status == "paused"
                self.stop(cleanup=False)
                self.status = "inactive"
                self.ctl = None
                self.start()
                if was_paused:
                    self.pause()
            else:
                # 速率类变更：由生成器按 ramp_sec 平滑爬坡，不中断业务
                self.ctl.set_unit_rate(self._rate_per_worker())
                self.ctl.ramp_sec.value = self.ramp_sec
        return {"changed": changed, "target": dict(self.target), "effort": round(self.effort, 4)}

    # ---------------------------------------------------------------- 单元入库
    def ingest(self, units_rows, worker_index=0):
        if not units_rows:
            return
        # 任务停止/完成后不再接收迟到的业务单元：stop() 已经做过一次强制入库，
        # 队列里尚未被读走的残余消息若继续记入，会让停止后的统计数值再次变动
        # （历史运行也可能因此"复活"计数），此处直接丢弃。
        if self.status in ("stopped", "completed"):
            return
        now = time.monotonic()
        count = len(units_rows)
        bytes_sum = 0
        ops_sum = 0
        ok = 0
        dur_sum = 0
        ratio = float(self.cfg.get("sample_ratio") or 1.0)
        global_ratio = float(self.scenario.get("work_unit_sample_ratio") or 1.0)
        keep_every = max(1, int(round(1.0 / max(1e-6, min(ratio, global_ratio)))))
        for record in units_rows:
            seq, start_unix, end_unix, dur_us, success, bytes_, ops, err = record
            self._unit_seq += 1
            count_ok = bool(success)
            bytes_sum += bytes_
            ops_sum += ops
            dur_sum += dur_us
            if count_ok:
                ok += 1
                self._latency.add(dur_us)
            elif err:
                self._err_counts[err] = self._err_counts.get(err, 0) + 1
            if keep_every == 1 or (seq % keep_every) == 0:
                self._db_buffer.append((
                    self.run_id, self.task_id, self._unit_seq, start_unix, end_unix,
                    dur_us, count_ok, bytes_, ops, err, self.scenario.get("host_id"),
                    self.scenario.get("config_hash"),
                ))
        self.units_total += count
        self.units_ok += ok
        self.units_fail += count - ok
        self.bytes_total += bytes_sum
        self.ops_total += ops_sum
        self.dur_sum_us += dur_sum
        self._window.append((now, count))
        if len(self._window) > 8192:
            del self._window[:-4096]
        if len(self._db_buffer) >= MAX_BUFFERED_UNITS:
            self.flush_db()

    def ingest_stat(self, payload, worker_index=0):
        """记录工作进程上报的开环统计（在途/丢弃/超时/实际下发速率）。"""
        if not isinstance(payload, dict):
            return
        self._worker_stats[int(worker_index)] = payload
        self.ops_live = sum(int((s or {}).get("issued") or 0) for s in self._worker_stats.values())
        self.bytes_live = sum(int((s or {}).get("completed") or 0) for s in self._worker_stats.values())

    def ingest_progress(self, rows):
        """兼容旧协议：单元内部进度不再使用（新模型每个业务单元都是一次完整任务）。"""
        return

    # ---- 汇总工作进程统计
    def _stat_sum(self, key):
        total = 0
        for payload in self._worker_stats.values():
            try:
                total += int((payload or {}).get(key) or 0)
            except (TypeError, ValueError):
                pass
        return total

    @property
    def inflight(self):
        return self._stat_sum("inflight")

    @property
    def dropped(self):
        return self._stat_sum("dropped")

    @property
    def timeouts(self):
        return self._stat_sum("timeout")

    @property
    def peak_inflight(self):
        return max([int((s or {}).get("peak_inflight") or 0)
                    for s in self._worker_stats.values()] or [0])

    def unit_progress(self):
        """在途占比（0~1）：在途数 / 最大在途上限，用于界面观察积压程度。"""
        if self.max_in_flight <= 0:
            return 0.0
        return max(0.0, min(1.0, self.inflight / float(self.max_in_flight)))

    def flush_db(self, store=None, force=False):
        store = store or getattr(self, "_store", None)
        if store is None:
            return
        if not self._db_buffer:
            self._last_flush = time.monotonic()
            return
        if not force and len(self._db_buffer) < 200 and (time.monotonic() - self._last_flush) < 1.0:
            return
        batch, self._db_buffer = self._db_buffer, []
        try:
            store.add_work_units(batch)
        except Exception as exc:  # 数据库异常不应中断测试
            self.log.error("业务单元入库失败(%d 条): %s", len(batch), exc)
            self.error_code = ErrorCode.DB_ERROR
        self._last_flush = time.monotonic()

    # ------------------------------------------------------------------ 指标
    def _rate(self, window_sec=6.0):
        """最近窗口内的业务单元吞吐（个/秒）。

        统计跨度取"窗口起点（含任务启动时刻）到当前"，避免刚启动的前几秒
        因窗口未填满而把速率低估成实际值的 1/6。
        """
        now = time.monotonic()
        start = self._start_mono if self._start_mono else now
        cutoff = max(now - window_sec, start)
        while self._window and self._window[0][0] < cutoff:
            self._window.pop(0)
        if not self._window:
            return 0.0
        oldest = max(self._window[0][0], start)
        span = max(0.5, min(window_sec, now - oldest))
        return sum(c for _, c in self._window) / span

    def collect_metrics(self, system_sample=None):
        """汇总本任务的实时指标（吞吐、延迟分布、在途、成功率/错误率）。"""
        rate = self._rate()
        lat = self._latency.stats()
        ok_rate = (self.units_ok / float(self.units_total)) if self.units_total else 1.0
        inflight = self.inflight
        out = {
            "primary_metric": self.primary_metric,
            "primary_target": round(self.primary_target, 4) if self.primary_target is not None else None,
            "primary_actual": round(rate, 4),
            "unit_rate": round(rate, 3),
            "target_rate": round(self.rate, 3),
            "unit_avg_us": round(lat["avg_ms"] * 1000.0, 1),
            "latency_avg_ms": round(lat["avg_ms"], 3),
            "latency_p50_ms": round(lat["p50_ms"], 3),
            "latency_p90_ms": round(lat["p90_ms"], 3),
            "latency_p99_ms": round(lat["p99_ms"], 3),
            "latency_max_ms": round(lat["max_ms"], 3),
            "inflight": inflight,
            "peak_inflight": self.peak_inflight,
            "dropped": self.dropped,
            "timeout": self.timeouts,
            "success_rate": round(ok_rate * 100, 3),
            "error_rate": round((1.0 - ok_rate) * 100, 3),
            "effort": round(self.effort, 4),
            "workers": self.worker_count,
            "threads": self.threads,
            "metrics": {},
        }
        if self.load_type == "compute":
            cpu = (system_sample or {}).get("cpu_percent")
            out["metrics"]["cpu_percent"] = cpu
        elif self.load_type == "memory":
            self._rss_mib = self._sum_rss()
            out["metrics"]["mem_mib"] = round(self._rss_mib, 1)
            out["metrics"]["mem_bandwidth_mbps"] = round(
                rate * units.MEMORY_UNIT_BYTES * 8 / 1e6, 2)
        elif self.load_type == "io":
            out["metrics"]["iops"] = round(rate * units.IO_UNIT_OPS, 1)
            out["metrics"]["io_mbps"] = round(rate * units.IO_UNIT_BYTES / 1e6, 2)
        else:
            out["metrics"]["net_mbps"] = round(rate * units.NET_UNIT_BYTES * 8 / 1e6, 2)
            out["metrics"]["http_rps"] = round(rate, 1)
        out["unit"] = METRIC_UNITS.get(self.primary_metric, RATE_UNIT)
        self.actual = out
        return out

    def _sum_rss(self):
        from ..collector import process_rss_mib

        total = 0.0
        for proc in self.workers:
            if proc.pid and proc.is_alive():
                total += process_rss_mib(proc.pid)
        return total

    # ------------------------------------------------------------------ 判定
    def _ramp_progress(self, now=None):
        if not self.ramp_sec:
            return 1.0
        if not self._start_mono:
            return 1.0
        now = now or time.monotonic()
        return max(0.0, min(1.0, (now - self._start_mono) / self.ramp_sec))

    def control_step(self, system_sample=None, now=None):
        """评估开环执行情况（不做任何调节），返回本次判定结果。"""
        now = now or time.monotonic()
        self._last_control = now
        m = self.collect_metrics(system_sample)
        actual = m["primary_actual"]
        progress = self._ramp_progress(now)
        self.effort = 1.0 if self.primary_target in (None, 0) else progress
        # 爬坡期内按爬坡曲线折算参照目标，避免"刚启动就判未达标"
        target = None
        if self.primary_target:
            target = float(self.primary_target) * max(0.02, progress)

        if self.status not in ("running", "paused"):
            return {"skipped": True, "reason": self.status}

        if self.primary_target:
            in_tol = within_tolerance(self.load_type, self.control, target, actual)
        else:
            in_tol = True
        stable = self.stability.update(in_tol, now)
        reason = "" if in_tol else classify_shortfall(self.load_type, target, actual, 1.0)
        if (progress >= 0.999 and target and actual is not None and actual < target * 0.9
                and self.units_total > 0 and self._start_mono
                and (now - self._start_mono) >= 10.0):
            self._warn(ErrorCode.TARGET_LIMITED,
                       "目标 %s %s 未能达到（实际 %s %s）：测试机自身调度能力不足，"
                       "可减少执行线程、降低速率或增加工作进程"
                       % (_num(target), RATE_UNIT, _num(actual), RATE_UNIT))
        self._selfcheck_workers(now, actual, target, progress)
        return {
            "metric": self.primary_metric,
            "target": target,
            "actual": actual,
            "in_tolerance": in_tol,
            "stable": stable,
            "reason": reason,
            "effort": round(self.effort, 4),
            "tolerance": tolerance_for(self.load_type, self.control, self.target),
            "ramp": round(progress, 4),
        }

    # -------------------------------------------------------------- 运行期自检
    def _selfcheck_workers(self, now, actual, target, progress):
        """运行期自检：进程数异常、实测明显高于设定（1.9.12）。

        重复启动留下的孤儿工作进程会与正常进程一起向同一队列注入，表现为
        "实测吞吐远高于设定"，现场很容易误判成限速失效。这里按两种迹象告警：
        存活进程数与配置不符、或实测持续超过设定 1.5 倍。
        """
        if now - self._stray_check_at >= 10.0:
            self._stray_check_at = now
            tracked = set(p.pid for p in self.workers if p.pid)
            strays = [p for p in self._worker_pids if p not in tracked and _child_alive(p)]
            if strays:
                self._warn(ErrorCode.TARGET_LIMITED,
                           "发现 %d 个未登记的工作进程仍在运行（历史进程未退出），"
                           "实际注入会高于设定值，请停止后重新启动该任务" % len(strays))
            alive = self.alive_workers()
            if self.workers and alive != self.worker_count:
                self._warn(ErrorCode.TARGET_LIMITED,
                           "工作进程数异常：配置 %d 个、实际存活 %d 个，"
                           "请停止后重新启动该任务" % (self.worker_count, alive))
        if target and actual is not None and progress >= 0.999 and actual > target * 1.5 + 1.0:
            self._over_rate_hits += 1
            if self._over_rate_hits == 3:
                self._warn(ErrorCode.TARGET_LIMITED,
                           "实测吞吐 %s 个/秒 超过设定 %s 个/秒 的 1.5 倍，"
                           "疑似存在重复启动的工作进程（历史进程未退出），"
                           "请停止后重新启动该任务" % (_num(actual), _num(target)))
        else:
            self._over_rate_hits = 0

    # ------------------------------------------------------------------ 状态
    def sample_rows(self, system_sample=None, ts=None):
        """生成写入 samples 表的多行记录。"""
        ts = ts or time.time()
        m = self.actual or self.collect_metrics(system_sample)
        rows = []
        if m.get("primary_actual") is not None:
            rows.append((self.run_id, self.task_id, ts, self.primary_metric,
                         self.primary_target, m["primary_actual"]))
        for name, value in (m.get("metrics") or {}).items():
            if name == self.primary_metric or value is None:
                continue
            rows.append((self.run_id, self.task_id, ts, name, None, value))
        for name in ("unit_rate", "unit_avg_us", "latency_avg_ms", "latency_p50_ms",
                     "latency_p90_ms", "latency_p99_ms", "latency_max_ms", "inflight",
                     "success_rate", "error_rate"):
            rows.append((self.run_id, self.task_id, ts, name, None, m.get(name)))
        rows.append((self.run_id, self.task_id, ts, "dropped", None, m.get("dropped")))
        rows.append((self.run_id, self.task_id, ts, "timeout", None, m.get("timeout")))
        return rows

    def alive_workers(self):
        return sum(1 for p in self.workers if p.is_alive())

    def error_summary(self):
        """错误码分布（超时 / 丢弃 / 连接失败等）。"""
        items = sorted(self._err_counts.items(), key=lambda kv: -kv[1])
        return [{"code": code, "count": count} for code, count in items[:12]]

    def get_status(self):
        m = self.actual or {}
        plan = dict(self.unit_plan)
        plan["progress"] = round(self.unit_progress(), 4)
        return {
            "task_id": self.task_id,
            "load_type": self.load_type,
            "status": self.status,
            "enabled": bool(self.cfg.get("enabled", True)),
            "target": dict(self.target),
            "work_unit": dict(self.work_unit),
            "platform_profile": self._profile,
            "affinity": [list(a) for a in self._affinity],
            "metric": self.primary_metric,
            "primary_metric": self.primary_metric,
            "primary_target": self.primary_target,
            "primary_actual": m.get("primary_actual"),
            "target_value": self.primary_target,
            "actual_value": m.get("primary_actual"),
            "target_text": _pct_text(self.primary_target, " " + RATE_UNIT),
            "actual_text": _pct_text(m.get("primary_actual"), " " + RATE_UNIT),
            # ---- 开环速率与保护参数
            "unit_rate": round(self.rate, 3),
            "unit_rate_unit": RATE_UNIT,
            #: 场景里配置的基准速率（未叠加生效时段折算）；与 unit_rate 不一致时
            #: 界面要同时显示，避免"面板写 6、实际按 20 跑"的困惑
            "unit_rate_base": round(float(self.base_unit_rate() or 0.0), 3),
            "rate_per_worker": round(self._rate_per_worker(), 4),
            "ramp_sec": int(self.ramp_sec),
            "ramp_progress": round(self._ramp_progress(), 3),
            "max_in_flight": self.max_in_flight,
            "inflight": m.get("inflight", 0),
            "peak_inflight": m.get("peak_inflight", 0),
            "dropped": m.get("dropped", 0),
            "timeout": m.get("timeout", 0),
            "threads": self.threads,
            "request_timeout_ms": self.timeout_ms,
            # ---- 延迟分布 / 成功率
            "latency_avg_ms": m.get("latency_avg_ms"),
            "latency_p50_ms": m.get("latency_p50_ms"),
            "latency_p90_ms": m.get("latency_p90_ms"),
            "latency_p99_ms": m.get("latency_p99_ms"),
            "latency_max_ms": m.get("latency_max_ms"),
            "error_summary": self.error_summary(),
            "stable": self.stability.stable,
            "stable_for_sec": round(self.stability.markup()["stable_for_sec"], 1),
            "effort": round(self.effort, 4),
            "workers": self.worker_count,
            "workers_alive": self.alive_workers() if self.workers else 0,
            "units_total": self.units_total,
            "units_fail": self.units_fail,
            "bytes_total": self.bytes_total,
            "ops_total": self.ops_total,
            "unit_plan": plan,
            "unit_ops_avg": round(self.ops_total / float(self.units_total), 1) if self.units_total else 0.0,
            "unit_bytes_avg": round(self.bytes_total / float(self.units_total), 1) if self.units_total else 0.0,
            "block_kib": int(self.target.get("block_kib") or 0) if self.load_type in ("io", "memory") else 0,
            "message_bytes": int(self.target.get("response_bytes") or 0) if self.load_type == "network" else 0,
            "avg_unit_us": round(self.dur_sum_us / self.units_total, 1) if self.units_total else 0.0,
            "success_rate": round(self.units_ok * 100.0 / self.units_total, 3) if self.units_total else None,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "error_code": self.error_code,
            "message": self.message,
            "warnings": list(self._warnings),
            "metrics": m.get("metrics") or {},
            "paused_by_user": self.paused_by_user,
        }

    def timings(self):
        return {"unit_estimate_sec": self._unit_seconds()}


def _num(value):
    """速率展示：整数不带小数，小数最多 2 位。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "-"
    if abs(v - round(v)) < 1e-9:
        return "%d" % int(round(v))
    return ("%.2f" % v).rstrip("0").rstrip(".")
