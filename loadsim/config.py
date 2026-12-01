"""场景配置：加载、Schema 校验、归一化、热更新合并（FR-01）。"""

import datetime
import json
import os
import re

from . import CONFIG_SCHEMA_VERSION, units, yamlite
from .errors import ErrorCode, LoadsimError, validation_error
from .util import DAYS, config_hash, is_loopback, local_hostname, parse_clock

LOAD_TYPES = ("compute", "memory", "io", "network")
SCHEDULE_MODES = ("always", "absolute", "recurring_weekly")
COMPUTE_MODES = ("integer", "float", "mixed")
MEMORY_ACCESS = ("sequential", "random")
IO_PATTERNS = ("sequential", "random", "mixed")
NET_PROTOCOLS = ("tcp", "udp")
NET_ROLES = ("client", "server")
RISK_MATRIX = ("info", "warn", "error")
PLATFORM_PROFILES = ("auto", "generic", "generic_x86_64", "kunpeng920", "generic_aarch64")
NUMA_POLICIES = ("auto", "on", "off")

SCENARIO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")

GLOBAL_DEFAULTS = {
    "name": "未命名场景",
    "timezone": "",
    "host_id": "",
    "sample_interval_sec": 3,
    "control_interval_sec": 5,
    "aggregate_interval_sec": 60,
    "retention_days": 30,
    "work_unit_sample_ratio": 1.0,
    "export": {
        "dir": "",
        "formats": ["csv", "xlsx", "docx"],
        "max_rows_per_sheet": 1000000,
        "chart_width": 1200,
        "chart_height": 480,
    },
    "safety": {
        "max_cpu_percent": 95,
        "max_memory_mib": 0,
        "allow_remote_network": False,
    },
}

CONTROL_DEFAULTS = {
    "compute": {"period_sec": 5, "tolerance": 5.0, "kp": 0.55, "ki": 0.08, "kd": 0.02},
    "memory": {"period_sec": 5, "tolerance": 5.0, "tolerance_mib": 64.0, "kp": 0.5, "ki": 0.06, "kd": 0.02},
    "io": {"period_sec": 5, "tolerance": 10.0, "kp": 0.5, "ki": 0.1, "kd": 0.02},
    "network": {"period_sec": 5, "tolerance": 10.0, "kp": 0.5, "ki": 0.1, "kd": 0.02},
}


def default_work_unit(load_type):
    """业务单元固定量值（见 loadsim.units）。"""
    from . import units

    if load_type == "compute":
        # 一次计算 = 100 万次模乘累加（整数 + 浮点混合，含防优化写回）
        return {"unit_ops": units.COMPUTE_UNIT_OPS}
    if load_type == "memory":
        # 一次访存 = 对 100 MiB 连续内存块执行 1 次完整顺序读写遍历
        return {"unit_bytes": units.MEMORY_UNIT_BYTES}
    if load_type == "io":
        # 一次读写 = 1000 次 4 KiB 随机写
        return {"unit_ops": units.IO_UNIT_OPS}
    # 一次收发 = 1 次完整 HTTP GET 请求（8 KiB 请求 / 32 KiB 响应）
    return {"unit_reqs": units.NET_UNIT_REQS}


def default_target(load_type):
    """任务目标：核心是"每秒投放多少个业务单元"（开环固定速率）。"""
    from . import units

    common = {
        "unit_rate": 5.0,
        "ramp_sec": 300,
        "max_in_flight": 64,
        "request_timeout_ms": 30000,
    }
    if load_type == "compute":
        return dict(common, unit_rate=2.0, mode="mixed", workers=0, threads=1,
                    request_timeout_ms=60000, shards=0, spread_cores=True, affinity=[])
    if load_type == "memory":
        return dict(common, unit_rate=4.0, block_kib=64, concurrency=2, workers=1,
                    max_in_flight=16, access_mode="sequential")
    if load_type == "io":
        return dict(common, unit_rate=10.0, directory="/var/lib/loadsim/iotest",
                    block_kib=4, concurrency=4, workers=1, pattern="random",
                    read_write_ratio="0:100", fsync_ratio=0.0, direct_io=False,
                    file_size_mib=1024, max_in_flight=64)
    return dict(common, protocol="http", role="client",
                remote_host="127.0.0.1", remote_port=8080, connections=4,
                request_bytes=units.NET_REQUEST_BYTES,
                response_bytes=units.NET_RESPONSE_BYTES,
                path="/", max_in_flight=256, request_timeout_ms=10000)


class _Issues(object):
    def __init__(self):
        self.items = []

    def add(self, field, message):
        self.items.append({"field": field, "message": message})

    def raise_if_any(self):
        if not self.items:
            return
        if len(self.items) == 1:
            first = self.items[0]
            raise validation_error(first["field"], first["message"])
        msg = "; ".join("%s: %s" % (i["field"], i["message"]) for i in self.items[:8])
        if len(self.items) > 8:
            msg += " ... 共 %d 处错误" % len(self.items)
        raise LoadsimError(
            ErrorCode.CFG_VALIDATION_FAILED,
            "配置校验失败：" + msg,
            detail={"errors": self.items},
        )


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _req_str(issues, obj, key, path, allow_empty=False, pattern=None):
    if key not in obj or obj.get(key) is None:
        issues.add(path, "缺少必填字段")
        return None
    val = obj.get(key)
    if not isinstance(val, str):
        issues.add(path, "应为字符串")
        return None
    if not allow_empty and not val.strip():
        issues.add(path, "不能为空")
        return None
    if pattern and not pattern.match(val):
        issues.add(path, "格式不合法：%r" % val)
        return None
    return val


def _opt_str(obj, key, default=""):
    val = obj.get(key, default)
    if val is None:
        return default
    return str(val)


def _num_range(issues, obj, key, path, low, high, default=None, required=False):
    if key not in obj or obj.get(key) is None:
        if required:
            issues.add(path, "缺少必填字段")
            return None
        return default
    val = obj.get(key)
    if not _is_num(val):
        issues.add(path, "应为数值")
        return default
    if low is not None and val < low:
        issues.add(path, "应 >= %s，实际 %s" % (low, val))
        return default
    if high is not None and val > high:
        issues.add(path, "应 <= %s，实际 %s" % (high, val))
        return default
    return float(val)


def _enum(issues, obj, key, path, choices, default=None, required=False):
    if key not in obj or obj.get(key) is None:
        if required:
            issues.add(path, "缺少必填字段")
            return None
        return default
    val = obj.get(key)
    if val not in choices:
        issues.add(path, "取值应为 %s 之一，实际 %r" % ("/".join(choices), val))
        return default
    return val


def _bool(obj, key, default=False):
    val = obj.get(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _ratio(issues, obj, key, path, default="70:30"):
    raw = obj.get(key, default)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if val > 1:
            val = val / 100.0
        if not (0.0 <= val <= 1.0):
            issues.add(path, "读写比例应在 0～1 或 \"r:w\" 形式")
            return (0.7, 0.3)
        return (val, 1.0 - val)
    text = str(raw or "").strip()
    if ":" in text:
        a, b = text.split(":", 1)
        try:
            ra, rb = float(a), float(b)
        except ValueError:
            issues.add(path, "读写比例格式应为 \"70:30\"")
            return (0.7, 0.3)
        total = ra + rb
        if total <= 0:
            issues.add(path, "读写比例之和应大于 0")
            return (0.7, 0.3)
        return (ra / total, rb / total)
    issues.add(path, "读写比例格式应为 \"70:30\"")
    return (0.7, 0.3)


def _legacy_rate(issues, raw, load_type, path):
    """把旧口径目标（利用率 / 带宽 / IOPS / PPS）折算成"业务单元/秒"。"""
    from . import units

    try:
        if load_type == "compute" and raw.get("cpu_util_percent") is not None:
            util = float(raw.get("cpu_util_percent") or 0)
            cores = os.cpu_count() or 1
            # 单个计算单元（100 万次模乘累加）在 2.5M 次/秒量级下约 0.4 秒
            return max(0.001, cores * util / 100.0 / 0.4)
        if load_type == "memory" and raw.get("target_bandwidth_mbps"):
            return max(0.001, float(raw["target_bandwidth_mbps"]) * 1e6 / 8.0 / units.MEMORY_UNIT_BYTES)
        if load_type == "io":
            if raw.get("target_iops"):
                return max(0.001, float(raw["target_iops"]) / float(units.IO_UNIT_OPS))
            if raw.get("target_bandwidth_mbps"):
                return max(0.001, float(raw["target_bandwidth_mbps"]) * 1e6 / 8.0 / units.IO_UNIT_BYTES)
        if load_type == "network":
            if raw.get("target_pps"):
                return max(0.001, float(raw["target_pps"]))
            if raw.get("target_mbps"):
                return max(0.001, float(raw["target_mbps"]) * 1e6 / 8.0 / units.NET_UNIT_BYTES)
    except (TypeError, ValueError):
        return None
    return None


def _loads_raw(path):
    if not os.path.exists(path):
        raise LoadsimError(ErrorCode.CFG_NOT_FOUND, "配置文件不存在: %s" % path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise LoadsimError(ErrorCode.CFG_NOT_FOUND, "无法读取配置文件: %s" % exc)
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        try:
            return json.loads(text)
        except ValueError as exc:
            raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "JSON 解析失败: %s" % exc)
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except ImportError:
        pass
    except Exception as exc:  # PyYAML 存在但解析失败
        raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "YAML 解析失败: %s" % exc)
    try:
        return yamlite.loads(text)
    except yamlite.YamlError as exc:
        raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "YAML 解析失败: %s" % exc)


def load_file(path):
    """加载配置文件并返回已校验、已归一化的场景字典。"""
    raw = _loads_raw(path)
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict):
        raise LoadsimError(ErrorCode.CFG_PARSE_FAILED, "配置文件根节点应为映射对象")
    cfg = validate(raw)
    cfg["_source"] = os.path.abspath(path)
    return cfg


def validate(cfg):
    """校验并归一化场景配置，失败时抛出带字段路径的 LoadsimError。"""
    if not isinstance(cfg, dict):
        raise LoadsimError(ErrorCode.CFG_VALIDATION_FAILED, "场景配置应为对象")
    issues = _Issues()
    out = {}

    declared = cfg.get("schema_version")
    if declared is not None and str(declared).split(".")[0] != CONFIG_SCHEMA_VERSION.split(".")[0]:
        raise LoadsimError(
            ErrorCode.CFG_SCHEMA_UNSUPPORTED,
            "配置 schema_version=%s 不被当前版本支持（支持 %s）" % (declared, CONFIG_SCHEMA_VERSION),
            field="schema_version",
        )
    out["schema_version"] = str(declared or CONFIG_SCHEMA_VERSION)

    out["scenario_id"] = _req_str(
        issues, cfg, "scenario_id", "scenario_id", pattern=SCENARIO_ID_RE
    )
    out["name"] = _opt_str(cfg, "name", GLOBAL_DEFAULTS["name"])
    out["timezone"] = _opt_str(cfg, "timezone", "") or ""
    out["host_id"] = _opt_str(cfg, "host_id", "") or local_hostname()

    out["sample_interval_sec"] = int(
        _num_range(issues, cfg, "sample_interval_sec", "sample_interval_sec", 1, 60, 3)
    )
    out["control_interval_sec"] = int(
        _num_range(issues, cfg, "control_interval_sec", "control_interval_sec", 1, 60, 5)
    )
    out["aggregate_interval_sec"] = int(
        _num_range(issues, cfg, "aggregate_interval_sec", "aggregate_interval_sec", 10, 3600, 60)
    )
    out["retention_days"] = int(
        _num_range(issues, cfg, "retention_days", "retention_days", 0, 3650, 30)
    )
    out["work_unit_sample_ratio"] = _num_range(
        issues, cfg, "work_unit_sample_ratio", "work_unit_sample_ratio", 0.0001, 1.0, 1.0
    )
    # 场景级设备平均利用率（%）：分时段利用率以其为基准按比例折算到各任务
    if cfg.get("utilization") is not None:
        out["utilization"] = _num_range(
            issues, cfg, "utilization", "utilization", 1.0, 100.0, None, required=True)

    out["safety"] = _build_safety(issues, cfg.get("safety") or {}, "safety")
    out["export"] = _build_export(issues, cfg.get("export") or {})
    out["schedule"] = _build_schedule(issues, cfg.get("schedule") or {})
    out["platform"] = _build_platform(issues, cfg.get("platform") or {})

    raw_tasks = cfg.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        issues.add("tasks", "至少需要一个负载任务")
        raw_tasks = []
    tasks = []
    seen = set()
    type_counts = {}
    task_warns = []
    for idx, item in enumerate(raw_tasks):
        task = _build_task(issues, item, "tasks[%d]" % idx, out["safety"], task_warns)
        if task is None:
            continue
        if task["task_id"] in seen:
            issues.add("tasks[%d].task_id" % idx, "task_id 重复：%s" % task["task_id"])
            continue
        seen.add(task["task_id"])
        type_counts[task["type"]] = type_counts.get(task["type"], 0) + 1
        tasks.append(task)
    out["tasks"] = tasks

    if task_warns:
        out.setdefault("warnings", []).extend(task_warns)

    for load_type, count in type_counts.items():
        if count > 1:
            out.setdefault("warnings", []).append(
                "存在 %d 个 %s 类型任务，可能产生资源竞争，请确认目标值总和在硬件能力范围内"
                % (count, load_type)
            )

    # 块大小与系统页大小匹配性检查（aarch64 常见 64 KiB 页）
    try:
        from .hostinfo import page_size

        page_kib = max(4, page_size() // 1024)
        for task in tasks:
            if task["type"] not in ("memory", "io"):
                continue
            block_kib = int(task["target"].get("block_kib") or 0)
            if block_kib and block_kib < page_kib:
                out.setdefault("warnings", []).append(
                    "任务 %s 的块大小 %d KiB 小于系统页大小 %d KiB，实际访存会按整页进行，"
                    "建议将 block_kib 设为 %d 的整数倍" % (task["task_id"], block_kib, page_kib, page_kib)
                )
    except Exception:
        pass

    # 计算型任务能力校核：目标利用率不应超过可调度核数占比
    try:
        from .collector import cpu_count

        cores = cpu_count()
        for task in tasks:
            if task["type"] != "compute":
                continue
            workers = int(task["target"].get("workers") or 0) or cores
            cpus = len(task["target"].get("affinity") or []) or cores
            ceiling = min(workers, cpus) * 100.0 / cores
            if task["target"].get("cpu_util_percent", 0) > ceiling * 1.05:
                out.setdefault("warnings", []).append(
                    "任务 %s 目标 CPU %.0f%% 超过 %d 个工作进程在 %d 核上可达上限约 %.0f%%"
                    % (task["task_id"], task["target"]["cpu_util_percent"], workers, cores, ceiling))
    except Exception:
        pass

    issues.raise_if_any()
    out["note"] = _opt_str(cfg, "note", "")
    out["config_hash"] = config_hash(out)
    return out


def _build_platform(issues, raw):
    """平台适配配置：处理器画像与 NUMA 绑核策略。"""
    if not isinstance(raw, dict):
        issues.add("platform", "应为对象")
        raw = {}
    profile = _enum(issues, raw, "profile", "platform.profile", PLATFORM_PROFILES, "auto") or "auto"
    policy = _enum(issues, raw, "numa_policy", "platform.numa_policy", NUMA_POLICIES, "auto") or "auto"
    resolved = profile
    if profile == "auto":
        try:
            from .hostinfo import detect

            resolved = detect()["profile"]
        except Exception:
            resolved = "generic"
        # auto 模式下若目标机型与当前主机不符，追加提示而不阻断
        if resolved not in ("kunpeng920", "generic_x86_64", "generic_aarch64"):
            resolved = resolved or "generic"
    return {
        "profile": profile,
        "resolved_profile": resolved,
        "numa_policy": policy,
        "auto_calibration": _bool(raw, "auto_calibration", True),
    }


def _build_safety(issues, raw, path):
    if not isinstance(raw, dict):
        issues.add(path, "应为对象")
        raw = {}
    return {
        "max_cpu_percent": _num_range(issues, raw, "max_cpu_percent", path + ".max_cpu_percent", 1, 100, 95),
        "max_memory_mib": _num_range(issues, raw, "max_memory_mib", path + ".max_memory_mib", 0, None, 0),
        "allow_remote_network": _bool(raw, "allow_remote_network", False),
        "max_io_mbps": _num_range(issues, raw, "max_io_mbps", path + ".max_io_mbps", 0, None, 0),
        "max_network_mbps": _num_range(issues, raw, "max_network_mbps", path + ".max_network_mbps", 0, None, 0),
    }


def _build_export(issues, raw):
    if not isinstance(raw, dict):
        issues.add("export", "应为对象")
        raw = {}
    formats = raw.get("formats") or list(GLOBAL_DEFAULTS["export"]["formats"])
    if not isinstance(formats, list):
        issues.add("export.formats", "应为数组")
        formats = ["csv", "xlsx", "docx"]
    clean = []
    for i, fmt in enumerate(formats):
        f = str(fmt).lower()
        if f not in ("csv", "xlsx", "docx", "json"):
            issues.add("export.formats[%d]" % i, "不支持的导出格式：%s" % fmt)
            continue
        clean.append(f)
    return {
        "dir": _opt_str(raw, "dir", ""),
        "formats": clean or ["csv", "xlsx", "docx"],
        "max_rows_per_sheet": int(_num_range(issues, raw, "max_rows_per_sheet", "export.max_rows_per_sheet", 1000, 2000000, 1000000)),
        "chart_width": int(_num_range(issues, raw, "chart_width", "export.chart_width", 640, 2400, 1200)),
        "chart_height": int(_num_range(issues, raw, "chart_height", "export.chart_height", 320, 1600, 480)),
        "auto_export": _bool(raw, "auto_export", False),
    }


def _build_window(issues, raw, prefix):
    """构建单个生效时间窗口（always / absolute / recurring_weekly）。

    窗口本身不携带时区，时区由容器层（scenario timezone）统一下发，
    ``Window`` 在解析时会以容器时区作为默认兜底。
    """
    if not isinstance(raw, dict):
        issues.add(prefix, "生效时间窗口应为对象")
        raw = {}
    mode = _enum(issues, raw, "mode", prefix + ".mode", SCHEDULE_MODES, "always")
    win = {
        "mode": mode or "always",
        "tick_sec": int(_num_range(issues, raw, "tick_sec", prefix + ".tick_sec", 1, 300, 30)),
    }
    # 该生效时间段可直接指定“业务单元加载速度”（个/秒），也可保留旧版“设备平均利用率”
    rates = raw.get("unit_rates")
    if isinstance(rates, dict) and rates:
        clean_rates = {}
        for name in LOAD_TYPES:
            value = rates.get(name)
            if value is None:
                continue
            rate = _num_range(issues, rates, name, "%s.unit_rates.%s" % (prefix, name),
                              0.0, 1e9, None, required=True)
            if rate is not None and rate > 0:
                clean_rates[name] = round(float(rate), 4)
        if not clean_rates:
            issues.add(prefix + ".unit_rates", "至少要为一种业务类型指定加载速度（个/秒）")
        else:
            win["unit_rates"] = clean_rates
    if raw.get("utilization") is not None:
        win["utilization"] = _num_range(
            issues, raw, "utilization", prefix + ".utilization", 1, 100, None, required=True)
    if raw.get("transition_sec") is not None or win.get("utilization") is not None \
            or win.get("unit_rates"):
        win["transition_sec"] = int(_num_range(
            issues, raw, "transition_sec", prefix + ".transition_sec", 0, 3600,
            int(raw.get("transition_sec") or 30)))
    if win["mode"] == "absolute":
        start = _req_str(issues, raw, "start_datetime", prefix + ".start_datetime")
        end = _req_str(issues, raw, "end_datetime", prefix + ".end_datetime")
        win["start_datetime"] = start
        win["end_datetime"] = end
        if start and end:
            from .util import from_iso

            try:
                if from_iso(end) <= from_iso(start):
                    issues.add(prefix + ".end_datetime", "结束时间必须晚于开始时间")
            except ValueError as exc:
                issues.add(prefix + ".start_datetime", "时间格式应为 ISO 8601：%s" % exc)
    elif win["mode"] == "recurring_weekly":
        days = raw.get("days")
        if not isinstance(days, list) or not days:
            issues.add(prefix + ".days", "每周循环模式必须指定 days，如 [Mon, Tue]")
            days = ["Mon"]
        norm_days = []
        for i, d in enumerate(days):
            key = str(d).strip()[:3].title()
            if key not in DAYS:
                issues.add(prefix + ".days[%d]" % i, "星期取值应为 %s" % "/".join(DAYS))
                continue
            if key not in norm_days:
                norm_days.append(key)
        win["days"] = norm_days or ["Mon"]
        try:
            st = parse_clock(raw.get("start_time") or "00:00")
            et = parse_clock(raw.get("end_time") or "23:59:59")
        except ValueError as exc:
            issues.add(prefix + ".start_time", str(exc))
            st, et = (0, 0, 0), (23, 59, 59)
        win["start_time"] = "%02d:%02d:%02d" % st
        win["end_time"] = "%02d:%02d:%02d" % et
        implied_cross = (et[0] * 3600 + et[1] * 60 + et[2]) <= (st[0] * 3600 + st[1] * 60 + st[2])
        win["cross_midnight"] = _bool(raw, "cross_midnight", implied_cross)
        if implied_cross and not win["cross_midnight"]:
            issues.add(prefix + ".cross_midnight", "结束时间不晚于开始时间时必须启用 cross_midnight")
        win["start_time_hms"] = st
        win["end_time_hms"] = et
    return win


def _build_schedule(issues, raw):
    """构建调度配置：支持多个生效时间窗口（FR-08 增强）。

    两种等价写法：
      * 新版（推荐）：{timezone, windows:[{mode...}, {mode...}]}
      * 旧版单窗口（向后兼容）：直接把单个窗口字段写在 schedule 顶层，
        例如 {mode:"always"} / {mode:"absolute", start_datetime...}，
        会被自动归一化为只有一个元素的 windows 列表。
    最终统一输出容器形态 {timezone, windows:[...]}，便于 ``Schedule`` 解析。
    """
    if not isinstance(raw, dict):
        issues.add("schedule", "应为对象")
        raw = {}
    tz = _opt_str(raw, "timezone", "")
    raw_windows = raw.get("windows")
    windows = []
    if isinstance(raw_windows, list) and raw_windows:
        for i, w in enumerate(raw_windows):
            windows.append(_build_window(issues, w, "schedule.windows[%d]" % i))
    else:
        # 旧版单窗口配置：把 schedule 本身当作唯一窗口
        windows.append(_build_window(issues, raw, "schedule"))
    if not windows:
        windows.append(_build_window(issues, {"mode": "always"}, "schedule"))
    _normalize_window_datetimes(windows, tz)
    return {"timezone": tz, "windows": windows}


def _normalize_window_datetimes(windows, tz_name):
    """把绝对时间段中不带时区的起止时间规范为带偏移量的 ISO 字符串。

    前端 ``datetime-local`` 提交的是设备本地时间（如 ``2026-10-22T13:50``），
    这里按场景时区补上偏移量（如 ``2026-10-22T13:50:00+08:00``），
    避免下游一律按 UTC 解析造成时差、到点不触发。
    """
    from .schedule import resolve_tz
    from .util import from_iso_local, has_tz_offset

    tz, _resolved, _fallback = resolve_tz(tz_name)
    for win in windows:
        if win.get("mode") != "absolute":
            continue
        for key in ("start_datetime", "end_datetime"):
            raw = win.get(key)
            if not raw or has_tz_offset(raw):
                continue
            try:
                ts = from_iso_local(raw, tz)
            except Exception:                       # noqa: BLE001
                continue
            win[key] = datetime.datetime.fromtimestamp(ts, tz).isoformat()


def _build_task(issues, raw, path, global_safety, warns=None):
    if not isinstance(raw, dict):
        issues.add(path, "任务应为对象")
        return None
    task_id = _req_str(issues, raw, "task_id", path + ".task_id", pattern=SCENARIO_ID_RE)
    load_type = _enum(issues, raw, "type", path + ".type", LOAD_TYPES, required=True)
    if task_id is None or load_type is None:
        return None
    target_raw = raw.get("target") or {}
    if not isinstance(target_raw, dict):
        issues.add(path + ".target", "应为对象")
        target_raw = {}
    tpath = path + ".target"
    target = default_target(load_type)
    safety_raw = raw.get("safety") or {}
    if not isinstance(safety_raw, dict):
        issues.add(path + ".safety", "应为对象")
        safety_raw = {}

    # ---- 开环速率与保护参数（所有类型通用）
    rate = _num_range(issues, target_raw, "unit_rate", tpath + ".unit_rate", 0.001, 1e7, None)
    if rate is None:
        rate = _legacy_rate(issues, target_raw, load_type, tpath)
    role = str(target_raw.get("role") or "client")
    if rate is None and not (load_type == "network" and role == "server"):
        issues.add(tpath + ".unit_rate",
                   "必须指定 unit_rate（每秒投放的业务单元数，单位：个/秒）")
        rate = 1.0
    target["unit_rate"] = round(float(rate or 0.0), 4)
    target["ramp_sec"] = _num_range(
        issues, target_raw, "ramp_sec", tpath + ".ramp_sec", 0, 86400, 300.0)
    target["max_in_flight"] = int(_num_range(
        issues, target_raw, "max_in_flight", tpath + ".max_in_flight", 1, 200000,
        default_target(load_type).get("max_in_flight", 64)))
    target["request_timeout_ms"] = int(_num_range(
        issues, target_raw, "request_timeout_ms", tpath + ".request_timeout_ms",
        10, 3600000, default_target(load_type).get("request_timeout_ms", 30000)))

    if load_type == "compute":
        # 兼容旧配置：cpu_util_percent 仅用于折算速率，不再作为控制量
        if target_raw.get("cpu_util_percent") is not None:
            target["cpu_util_percent"] = _num_range(
                issues, target_raw, "cpu_util_percent", tpath + ".cpu_util_percent", 1, 95, None)
        target["mode"] = _enum(issues, target_raw, "mode", tpath + ".mode", COMPUTE_MODES, "mixed")
        target["workers"] = int(_num_range(issues, target_raw, "workers", tpath + ".workers", 0, 1024, 0))
        target["threads"] = int(_num_range(
            issues, target_raw, "threads", tpath + ".threads", 1, 256, 1))
        # 单元内分片数：0=自动（仅 1 个工作进程时按核数摊开单个单元）
        target["shards"] = int(_num_range(
            issues, target_raw, "shards", tpath + ".shards", 0, 512, 0))
        target["spread_cores"] = _bool(target_raw, "spread_cores", True)
        aff = target_raw.get("affinity") or []
        if not isinstance(aff, list):
            issues.add(tpath + ".affinity", "应为 CPU 序号数组，如 [0,1,2,3]")
            aff = []
        target["affinity"] = [int(x) for x in aff if isinstance(x, (int, float))]
        target["numa_aware"] = _enum(
            issues, target_raw, "numa_aware", tpath + ".numa_aware", NUMA_POLICIES, "auto"
        )
    elif load_type == "memory":
        # 业务单元固定为 100 MiB 连续内存块；旧配置里的 memory_mib/memory_percent
        # 不再作为控制量（保留字段以免旧配置校验失败，仅作提示）
        if target_raw.get("memory_mib") is not None:
            target["memory_mib"] = _num_range(
                issues, target_raw, "memory_mib", tpath + ".memory_mib", 16, None, None)
            (warns if warns is not None else []).append(
                "内存任务的占用由“执行线程数 × 100 MiB”决定，memory_mib 已不再作为控制量")
        target["access_mode"] = _enum(issues, target_raw, "access_mode", tpath + ".access_mode", MEMORY_ACCESS, "sequential")
        target["block_kib"] = int(_num_range(issues, target_raw, "block_kib", tpath + ".block_kib", 4, 65536, 64))
        target["workers"] = int(_num_range(issues, target_raw, "workers", tpath + ".workers", 1, 32, 1))
        target["concurrency"] = int(_num_range(
            issues, target_raw, "concurrency", tpath + ".concurrency", 1, 64, 2))
    elif load_type == "io":
        directory = _req_str(issues, target_raw, "directory", tpath + ".directory")
        target["directory"] = directory
        dirs = target_raw.get("directories")
        if isinstance(dirs, list) and dirs:
            clean = []
            for d in dirs:
                sdir = str(d).strip()
                if not sdir:
                    continue
                if not os.path.isabs(sdir):
                    issues.add(tpath + ".directories", "directories 必须为绝对路径：%r" % d)
                    continue
                clean.append(sdir)
            target["directories"] = clean or [directory]
        else:
            target["directories"] = [directory]
        target["block_kib"] = int(_num_range(issues, target_raw, "block_kib", tpath + ".block_kib", 1, 4096, 4))
        target["concurrency"] = int(_num_range(issues, target_raw, "concurrency", tpath + ".concurrency", 1, 256, 4))
        target["workers"] = int(_num_range(issues, target_raw, "workers", tpath + ".workers", 1, 32, 1))
        target["pattern"] = _enum(issues, target_raw, "pattern", tpath + ".pattern", IO_PATTERNS, "random")
        r, w = _ratio(issues, target_raw, "read_write_ratio", tpath + ".read_write_ratio", "0:100")
        target["read_write_ratio"] = "%d:%d" % (round(r * 100), round(w * 100))
        target["fsync_ratio"] = _num_range(issues, target_raw, "fsync_ratio", tpath + ".fsync_ratio", 0, 1, 0.0)
        target["direct_io"] = _bool(target_raw, "direct_io", False)
        target["file_size_mib"] = _num_range(issues, target_raw, "file_size_mib", tpath + ".file_size_mib", 16, None, 1024)
        if target_raw.get("target_iops") is not None:
            target["target_iops"] = _num_range(issues, target_raw, "target_iops", tpath + ".target_iops", 1, None, None)
        if target_raw.get("target_bandwidth_mbps") is not None:
            target["target_bandwidth_mbps"] = _num_range(
                issues, target_raw, "target_bandwidth_mbps", tpath + ".target_bandwidth_mbps", 1, None, None
            )
        for _d in target.get("directories") or [directory]:
            if _d:
                _check_io_dir(issues, _d, tpath + ".directories")
    else:
        # 网络型：HTTP GET 请求-响应（tcp/udp 为历史取值，统一按 HTTP 处理）
        proto = _enum(issues, target_raw, "protocol", tpath + ".protocol",
                      ("http", "tcp", "udp"), "http")
        target["protocol"] = "http"
        if proto in ("tcp", "udp"):
            (warns if warns is not None else []).append(
                "网络业务单元已改为 HTTP GET 请求，protocol=%s 将按 HTTP(Keep-Alive) 执行" % proto)
        target["role"] = _enum(issues, target_raw, "role", tpath + ".role", NET_ROLES, "client")
        target["remote_host"] = _opt_str(target_raw, "remote_host", "127.0.0.1")
        target["remote_port"] = int(_num_range(issues, target_raw, "remote_port", tpath + ".remote_port", 1, 65535, 8080))
        target["bind_host"] = _opt_str(target_raw, "bind_host", "0.0.0.0") or "0.0.0.0"
        bifs = target_raw.get("bind_interfaces")
        if isinstance(bifs, list):
            target["bind_interfaces"] = [str(x).strip() for x in bifs if str(x).strip()]
        else:
            target["bind_interfaces"] = []
        target["local_port"] = int(_num_range(issues, target_raw, "local_port", tpath + ".local_port", 0, 65535, 0))
        target["connections"] = int(_num_range(
            issues, target_raw, "connections", tpath + ".connections", 1, 512, 4))
        # 一次业务单元 = 1 次完整 HTTP GET：请求 8 KiB、响应 32 KiB
        target["request_bytes"] = int(_num_range(
            issues, target_raw, "request_bytes", tpath + ".request_bytes", 256, 1048576,
            units.NET_REQUEST_BYTES))
        target["response_bytes"] = int(_num_range(
            issues, target_raw, "response_bytes", tpath + ".response_bytes", 256, 16 * 1048576,
            units.NET_RESPONSE_BYTES))
        target["path"] = _opt_str(target_raw, "path", "/") or "/"
        if target.get("role") == "client" and not is_loopback(target["remote_host"]):
            if not (global_safety.get("allow_remote_network") or _bool(target_raw, "confirm_remote", False)):
                issues.add(
                    tpath + ".remote_host",
                    "远端压测需显式确认：请设置 safety.allow_remote_network=true 或 target.confirm_remote=true",
                )

    work_raw = raw.get("work_unit") or {}
    if not isinstance(work_raw, dict):
        issues.add(path + ".work_unit", "应为对象")
        work_raw = {}
    work_unit = dict(default_work_unit(load_type))
    if load_type == "compute":
        # 一次计算 = 100 万次模乘累加（可用 work_unit.unit_ops 调整，仅用于专项验证）
        work_unit["unit_ops"] = int(_num_range(
            issues, work_raw, "unit_ops", path + ".work_unit.unit_ops", 1000, 100000000,
            work_unit["unit_ops"]))
    elif load_type == "memory":
        work_unit["unit_bytes"] = int(_num_range(
            issues, work_raw, "unit_bytes", path + ".work_unit.unit_bytes", 1048576, 16 * 2 ** 30,
            work_unit["unit_bytes"]))
    elif load_type == "io":
        work_unit["unit_ops"] = int(_num_range(
            issues, work_raw, "unit_ops", path + ".work_unit.unit_ops", 1, 1000000,
            work_unit["unit_ops"]))
    elif load_type == "network":
        work_unit["unit_reqs"] = int(_num_range(
            issues, work_raw, "unit_reqs", path + ".work_unit.unit_reqs", 1, 100000,
            work_unit["unit_reqs"]))

    control = dict(CONTROL_DEFAULTS[load_type])
    control_raw = raw.get("control") or {}
    if isinstance(control_raw, dict):
        for key in ("kp", "ki", "kd"):
            if control_raw.get(key) is not None:
                control[key] = _num_range(issues, control_raw, key, path + ".control." + key, 0, 100, control[key])
        if control_raw.get("period_sec") is not None:
            control["period_sec"] = int(_num_range(issues, control_raw, "period_sec", path + ".control.period_sec", 1, 60, 5))
        if control_raw.get("tolerance") is not None:
            control["tolerance"] = _num_range(issues, control_raw, "tolerance", path + ".control.tolerance", 0.1, 100, control["tolerance"])
    control["settle_sec"] = int(_num_range(issues, control_raw, "settle_sec", path + ".control.settle_sec", 5, 600, 60))

    safety = {}
    if load_type == "memory":
        safety["max_memory_mib"] = _num_range(
            issues, safety_raw, "max_memory_mib", path + ".safety.max_memory_mib", 0, None, 0
        )
        if safety["max_memory_mib"] and target.get("memory_mib") and target["memory_mib"] > safety["max_memory_mib"]:
            issues.add(path + ".target.memory_mib", "超过 safety.max_memory_mib 安全上限")
    if load_type == "io":
        safety["allow_path_prefixes"] = safety_raw.get("allow_path_prefixes") or []
        safety["cleanup"] = _bool(safety_raw, "cleanup", True)
    if load_type == "network":
        safety["allow_remote"] = _bool(safety_raw, "allow_remote", global_safety.get("allow_remote_network", False))
    if load_type == "compute":
        safety["max_cpu_percent"] = _num_range(
            issues, safety_raw, "max_cpu_percent", path + ".safety.max_cpu_percent", 1, 100, global_safety.get("max_cpu_percent", 95)
        )
        if target.get("cpu_util_percent") and safety["max_cpu_percent"] and target["cpu_util_percent"] > safety["max_cpu_percent"]:
            issues.add(path + ".target.cpu_util_percent", "超过 safety.max_cpu_percent 安全上限")

    return {
        "task_id": task_id,
        "type": load_type,
        "enabled": _bool(raw, "enabled", True),
        "target": target,
        "work_unit": work_unit,
        "control": control,
        "safety": safety,
        "sample_ratio": _num_range(
            issues, raw, "sample_ratio", path + ".sample_ratio",
            float(1e-6), 1.0, 1.0,
        ),
    }


SYSTEM_PREFIXES = (
    "/bin", "/sbin", "/lib", "/lib64", "/boot", "/etc", "/usr", "/proc", "/sys", "/dev", "/run", "/var/log",
)


def _check_io_dir(issues, directory, path):
    norm = os.path.normpath(directory).replace(os.sep, "/")
    if not (directory.startswith("/") or os.path.isabs(directory)):
        issues.add(path, "测试目录必须为绝对路径，且需显式配置")
        return
    for prefix in SYSTEM_PREFIXES:
        if norm == prefix or norm.startswith(prefix + "/"):
            issues.add(path, "禁止将测试目录设置为系统关键目录：%s" % prefix)
            return
    if norm in ("/", "/root", "/home"):
        issues.add(path, "禁止将测试目录设置为 %s" % norm)
        return
    # 目录不存在时由运行时在启动前创建并再次校验权限（preflight）
    if os.path.isdir(norm) and not os.access(norm, os.W_OK):
        issues.add(path, "测试目录不可写（权限不足）：%s" % norm)


def hot_updatable_keys():
    """可在运行中热更新的字段（FR-01 / FR-06）。"""
    return ("sample_interval_sec", "control_interval_sec", "aggregate_interval_sec", "schedule")


def apply_patch(cfg, patch):
    """把补丁应用到场景配置副本上，返回新配置。补丁支持点号路径与 tasks 目标值。"""
    import copy

    if not isinstance(patch, dict):
        raise LoadsimError(ErrorCode.BAD_REQUEST, "热更新补丁应为 JSON 对象")
    new = copy.deepcopy(cfg)
    allowed_global = set(hot_updatable_keys()) | {"tasks", "safety", "name", "note"}
    for key, value in patch.items():
        if key not in allowed_global:
            raise LoadsimError(
                ErrorCode.BAD_REQUEST,
                "字段 %s 不支持热更新（可更新：%s）" % (key, ", ".join(sorted(allowed_global))),
                field=key,
            )
        if key == "tasks":
            if not isinstance(value, list):
                raise LoadsimError(ErrorCode.BAD_REQUEST, "tasks 补丁应为数组", field="tasks")
            index = {t["task_id"]: t for t in new.get("tasks", [])}
            for item in value:
                tid = item.get("task_id")
                if tid not in index:
                    raise LoadsimError(ErrorCode.TASK_NOT_FOUND, "任务不存在：%s" % tid, field="tasks")
                if "target" in item:
                    index[tid]["target"].update(item["target"])
                if "work_unit" in item:
                    index[tid]["work_unit"].update(item["work_unit"])
                if "enabled" in item:
                    index[tid]["enabled"] = bool(item["enabled"])
        elif key == "schedule":
            # 多窗口调度：若补丁携带 windows（或旧版单窗口 mode），整体替换；
            # 否则按字段局部合并
            if isinstance(value, dict) and ("windows" in value or "mode" in value):
                new["schedule"] = dict(value)
            else:
                new["schedule"].update(value or {})
        elif key == "safety":
            new["safety"].update(value or {})
        else:
            new[key] = value
    return validate(new)
