"""负载画像构建器（FR-19 ~ FR-22）。

把用户在前端图形界面选择的“高层负载画像”翻译成经过校验与安全性收敛的
标准场景配置（``config.validate`` 可接受的 dict）：

* 负载类型：计算 / 内存 / IO / 网络，可单选，也可混合，混合时按用户给定的
  权重（比例）分配；软件自动归一化并校验“至少选择一个、权重非负”。
* 设备平均利用率：5% ~ 80% 可选；软件把该利用率按各类型权重折算到对应资源，
  并施加安全上限（CPU ≤ 80%、内存占用不超过可用内存安全余量、IO/网络不超过
  容量封顶），折算后若触及安全上限会给出明确告警而非静默超限。
* 调度：立即执行（always）、绝对时间段（开始/结束时间）、循环周期
  （每日 / 每周指定星期）三种模式，均校验逻辑合法性。

构建结果包含三部分：

* ``scenario``：可直接交给 ``config.validate`` 的场景字典；
* ``computation``：每个类型的利用率折算说明（便于界面回显）；
* ``warnings`` / ``errors``：安全性与逻辑告警。
"""

import math
import os
import re
import time

from . import __version__, units
from .errors import ErrorCode, LoadsimError, validation_error
from .util import DAYS, days_cn

LOAD_TYPES = ("compute", "memory", "io", "network")
LOAD_TYPE_LABELS = {
    "compute": "计算",
    "memory": "内存",
    "io": "IO（磁盘）",
    "network": "网络",
}
SCHEDULE_MODES = ("always", "absolute", "recurring")
RECUR_CYCLES = ("daily", "weekly")
MIN_UTIL = 5.0
MAX_UTIL = 80.0

# IO / 网络容量默认值（MB/s 与 Mbps）。真实容量在运行时按安全配置或网卡速率收敛。
DEFAULT_IO_CAP_MBPS = 200.0
DEFAULT_NET_CAP_MBPS = 1000.0

#: 各类业务单元额外占用的 CPU 时间（秒/单元）。
#: 计算型是纯 CPU 密集业务，实际耗时即 CPU 耗时（按实测单元耗时折算）；
#: 内存 / IO / 网络型本体不算 CPU 密集，但在真实服务器上仍要占用 CPU：
#: 内存型是 Python 切片 memcpy（约 10 GB/s），IO 型是 40000 次 pwrite 系统调用
#: 与页缓存拷贝，网络型是 HTTP 协议栈与报文拷贝。这些开销在混合加载时会挤占
#: 计算型业务的 CPU 预算，因此给出计算型建议值时必须扣除。
CPU_SEC_PER_UNIT = {
    "memory": 0.240,     # 100 MiB 连续块顺序读写 8 遍（约 1.6 GiB 访存）
    "io": 0.080,         # 40000 次 4 KiB 随机写
    "network": 0.200,    # 2000 次 HTTP GET（每次请求 8 KiB / 响应 32 KiB）
}

#: 本机资源能力的保守估算（用于把负载强度换算成加载速度，取偏保守的一侧）
MEM_BANDWIDTH_BYTES = 12e9      # 内存顺序读写合计带宽（B/s）
IO_IOPS_CAP = 20000.0           # 4 KiB 随机写可达 IOPS（页缓存 + SSD 量级）
NET_EFFECTIVE_MBPS = 3000.0     # 本机/回环可达的有效吞吐（Mbps）
NET_REQ_RATE_CAP = 6000.0       # 单个客户端进程可持续完成的 HTTP 请求数（req/s）
NET_REQ_LATENCY_SEC = 0.00015   # 单次 HTTP 请求的协议栈 + 往返开销（秒）

#: 负载档位：低 / 中 / 高，取值为“该类型自身容量的百分比区间”与用于建议值的代表强度
LOAD_TIERS = (
    {"key": "low", "label": "低负载", "low": 0.10, "high": 0.20, "strength": 0.15},
    {"key": "medium", "label": "中负载", "low": 0.20, "high": 0.50, "strength": 0.35},
    {"key": "high", "label": "高负载", "low": 0.50, "high": 0.80, "strength": 0.65},
)
MAX_MEMORY_PERCENT = 80.0      # 内存占用安全上限（避免 OOM）
MEMORY_SAFETY_MARGIN_MIB = 1024.0
SCHEDULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


def _net_capacity_mbps(default=DEFAULT_NET_CAP_MBPS):
    """探测首个非回环网卡的物理速率（Mbps），读不到则返回默认值。"""
    base = "/sys/class/net"
    if not os.path.isdir(base):
        return float(default)
    best = 0.0
    for name in sorted(os.listdir(base)):
        if name == "lo" or name.startswith("veth") or name.startswith("docker") or name.startswith("br-"):
            continue
        speed_path = os.path.join(base, name, "speed")
        try:
            with open(speed_path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value and value.isdigit() and int(value) > 0:
                best = max(best, float(value))  # 网卡速率为 Mbps
        except (OSError, ValueError):
            continue
    if best <= 0:
        return float(default)
    return best


def net_capacity_mbps(default=DEFAULT_NET_CAP_MBPS):
    return _net_capacity_mbps(default)


def _default_io_directory():
    from .config import GLOBAL_DEFAULTS  # noqa: F401  (保留扩展位)
    return "/var/lib/loadsim/iotest"


def _norm_mix(mix):
    """把混合比例归一化为 {type: fraction(0~1)}；返回 (fractions, errors)。"""
    errors = []
    raw = {}
    for lt in LOAD_TYPES:
        v = mix.get(lt)
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            errors.append("负载类型 %s 的比例必须是数值" % lt)
            continue
        if v < 0:
            errors.append("负载类型 %s 的比例不能为负" % lt)
            continue
        raw[lt] = v
    total = sum(raw.values())
    if total <= 0:
        errors.append("至少需要选择一个负载类型，且对应比例大于 0")
        return {}, errors
    fractions = {lt: v / total for lt, v in raw.items()}
    return fractions, errors


def _iso_ok(value):
    from .util import from_iso

    try:
        return from_iso(str(value))
    except ValueError as exc:
        raise LoadsimError(ErrorCode.BAD_REQUEST, "时间格式应为 ISO 8601：%s" % exc)


def build_schedule(profile):
    """从画像的 schedule 字段构建标准 schedule 子配置，返回 (schedule, errors)。

    兼容两种调用：传入完整 ``profile``（含 ``schedule`` 子字段）或仅传入 schedule 配置本身。

    支持“多生效时间窗口”：若 ``schedule.windows`` 为数组，则逐个窗口校验并返回
    ``{windows:[...]}``；否则把顶层字段当作单个窗口（向后兼容）。
    """
    errors = []
    if isinstance(profile, dict) and "schedule" in profile:
        raw = profile.get("schedule") or {}
    else:
        raw = profile or {}
    raw_windows = raw.get("windows")
    if isinstance(raw_windows, list) and raw_windows:
        windows = []
        for i, w in enumerate(raw_windows):
            one, w_err = _build_one_schedule(w, "schedule.windows[%d]" % i)
            errors.extend(w_err)
            windows.append(one)
        return {"windows": windows}, errors
    one, err = _build_one_schedule(raw, "schedule")
    errors.extend(err)
    return one, errors


def _build_one_schedule(raw, prefix):
    """构建单个生效窗口（画像层：always / absolute / recurring + cycle）。"""
    errors = []
    if not isinstance(raw, dict):
        errors.append("%s 应为对象" % prefix)
        raw = {}
    mode = (raw.get("mode") or "always")
    if mode not in SCHEDULE_MODES:
        errors.append("%s 模式取值应为 always/absolute/recurring 之一" % prefix)
        mode = "always"
    sched = {"mode": mode}
    # 分时段业务单元加载速度（个/秒）：新版界面直接填速率，不再按利用率折算
    raw_rates = raw.get("unit_rates")
    if isinstance(raw_rates, dict) and raw_rates:
        clean = {}
        for lt in LOAD_TYPES:
            value = raw_rates.get(lt)
            if value is None:
                continue
            try:
                rate = float(value)
            except (TypeError, ValueError):
                errors.append("%s 中 %s 的加载速度必须是数值" % (prefix, LOAD_TYPE_LABELS[lt]))
                continue
            if rate <= 0:
                errors.append("%s 中 %s 的加载速度必须大于 0" % (prefix, LOAD_TYPE_LABELS[lt]))
                continue
            clean[lt] = round(rate, 4)
        if clean:
            sched["unit_rates"] = clean
            try:
                sched["transition_sec"] = max(0, int(raw.get("transition_sec")
                                                    if raw.get("transition_sec") is not None else 30))
            except (TypeError, ValueError):
                sched["transition_sec"] = 30
    # 旧版：分时段设备平均利用率与平滑过渡时长（可选；未指定则沿用场景级利用率）
    if raw.get("utilization") is not None:
        try:
            usec = float(raw.get("utilization"))
        except (TypeError, ValueError):
            errors.append("%s 的设备平均利用率必须是数值（5 ~ 80）" % prefix)
        else:
            if usec < MIN_UTIL or usec > MAX_UTIL:
                errors.append("%s 的设备平均利用率应在 %s%% ~ %s%% 之间"
                              % (prefix, _fmt(MIN_UTIL), _fmt(MAX_UTIL)))
            sched["utilization"] = round(usec, 1)
            try:
                sched["transition_sec"] = int(raw.get("transition_sec") or 30)
            except (TypeError, ValueError):
                sched["transition_sec"] = 30
    elif raw.get("transition_sec") is not None:
        try:
            sched["transition_sec"] = int(raw.get("transition_sec") or 30)
        except (TypeError, ValueError):
            sched["transition_sec"] = 30
    if mode == "always":
        return sched, errors
    if mode == "absolute":
        start = raw.get("start_datetime")
        end = raw.get("end_datetime")
        if not start or not end:
            errors.append("%s 绝对时间段模式必须指定 start_datetime 与 end_datetime" % prefix)
        else:
            try:
                s_ts = _iso_ok(start)
                e_ts = _iso_ok(end)
                if e_ts <= s_ts:
                    errors.append("%s 结束时间必须晚于开始时间" % prefix)
            except LoadsimError as exc:
                errors.append(str(exc))
        sched["start_datetime"] = start
        sched["end_datetime"] = end
        return sched, errors
    # recurring：daily / weekly
    cycle = (raw.get("cycle") or "daily")
    if cycle not in RECUR_CYCLES:
        errors.append("%s 循环周期取值应为 daily/weekly" % prefix)
        cycle = "daily"
    sched["cycle"] = cycle
    days = raw.get("days")
    if cycle == "weekly":
        if not isinstance(days, list) or not days:
            errors.append("%s 每周循环模式必须指定 days，如 [Mon, Tue, Wed]" % prefix)
            days = ["Mon"]
        norm = []
        for d in days:
            key = str(d).strip()[:3].title()
            if key not in DAYS:
                errors.append("%s 星期取值应为 %s" % (prefix, "/".join(DAYS)))
                continue
            if key not in norm:
                norm.append(key)
        sched["days"] = norm or ["Mon"]
    elif days:
        sched["days"] = [str(d).strip()[:3].title() for d in days if str(d).strip()[:3].title() in DAYS]
    start_time = raw.get("start_time") or "00:00"
    end_time = raw.get("end_time") or "23:59:59"
    try:
        from .util import parse_clock

        st = parse_clock(start_time)
        et = parse_clock(end_time)
    except ValueError as exc:
        errors.append(str(exc))
        st, et = (0, 0, 0), (23, 59, 59)
    sched["start_time"] = "%02d:%02d:%02d" % st
    sched["end_time"] = "%02d:%02d:%02d" % et
    implied_cross = (et[0] * 3600 + et[1] * 60 + et[2]) <= (st[0] * 3600 + st[1] * 60 + st[2])
    cross = bool(raw.get("cross_midnight", implied_cross))
    if implied_cross and not cross:
        errors.append("%s 结束时间不晚于开始时间时必须启用 cross_midnight" % prefix)
    sched["cross_midnight"] = cross
    sched["tick_sec"] = int(raw.get("tick_sec", 30))
    return sched, errors


def _canon_window(prof_win):
    """把单个画像层窗口转换为 ``config.validate`` 接受的规范窗口。"""
    mode = prof_win.get("mode")
    base = {"timezone": "", "tick_sec": int(prof_win.get("tick_sec", 30))}
    if mode == "always":
        out = {"mode": "always"}
    elif mode == "absolute":
        out = {
            "mode": "absolute",
            "start_datetime": prof_win.get("start_datetime"),
            "end_datetime": prof_win.get("end_datetime"),
        }
    elif mode == "recurring":
        cycle = prof_win.get("cycle", "daily")
        if cycle == "daily":
            days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        else:
            days = prof_win.get("days") or ["Mon"]
        out = {
            "mode": "recurring_weekly",
            "days": days,
            "start_time": prof_win.get("start_time", "00:00:00"),
            "end_time": prof_win.get("end_time", "23:59:59"),
            "cross_midnight": bool(prof_win.get("cross_midnight", False)),
        }
    else:
        return dict(prof_win)
    out.update(base)
    if prof_win.get("utilization") is not None:
        out["utilization"] = prof_win.get("utilization")
    if prof_win.get("unit_rates"):
        out["unit_rates"] = dict(prof_win["unit_rates"])
    if out.get("utilization") is not None or out.get("unit_rates"):
        out["transition_sec"] = int(prof_win.get("transition_sec") or 30)
    elif prof_win.get("transition_sec") is not None:
        out["transition_sec"] = int(prof_win.get("transition_sec") or 30)
    return out


def _hms_seconds(text, default):
    try:
        parts = [int(float(x)) for x in str(text or "").split(":")]
    except (TypeError, ValueError):
        return default
    while len(parts) < 3:
        parts.append(0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def _window_weight_sec(win):
    """生效时间段的相对时长权重（秒）。

    - 绝对时间段：起止时间差；
    - 每周循环：按生效星期数与每日时长折算为“每周平均秒数”；
    - 立即执行：返回 None，表示长期有效（计算加权平均时以其利用率为主）。
    """
    mode = win.get("mode")
    if mode == "always":
        return None
    if mode == "absolute":
        from .util import from_iso
        try:
            return max(1.0, from_iso(win["end_datetime"]) - from_iso(win["start_datetime"]))
        except Exception:
            return 0.0
    sec = _hms_seconds(win.get("end_time"), 23 * 3600 + 59 * 60 + 59) - \
        _hms_seconds(win.get("start_time"), 0)
    if sec <= 0:
        sec += 86400
    days = len(win.get("days") or [])
    return max(1.0, sec * max(1, days) / 7.0)


def weighted_utilization(windows, fallback=50.0):
    """按各生效时间段的时长加权计算设备平均利用率（%）。"""
    items = [(w, float(w.get("utilization"))) for w in (windows or [])
             if w.get("utilization") is not None]
    if not items:
        return float(fallback or 0.0)
    always = [u for w, u in items if w.get("mode") == "always"]
    if always:
        return sum(always) / len(always)
    total = 0.0
    acc = 0.0
    for w, u in items:
        wt = _window_weight_sec(w)
        if wt:
            total += wt
            acc += wt * u
    return (acc / total) if total > 0 else float(fallback or 0.0)


def _pretty_ts(text):
    """把 ISO 时间串格式化为“YYYY-MM-DD HH:MM”（去掉秒与偏移量）。"""
    s = str(text or "").strip().replace("T", " ")
    if len(s) > 16 and (s[16] == ":" or s[16] in "+-"):
        s = s[:16]
    return s


def _tz_of(canonical_schedule):
    from .schedule import resolve_tz

    tz, _resolved, _fallback = resolve_tz((canonical_schedule or {}).get("timezone") or "")
    return tz


def _window_desc(win):
    mode = win.get("mode")
    if mode == "always":
        return "立即执行（持续运行直到手动停止）"
    if mode == "absolute":
        return "指定起止时间段 %s ~ %s" % (_pretty_ts(win.get("start_datetime")),
                                          _pretty_ts(win.get("end_datetime")))
    days = win.get("days") or []
    label = "每天" if len(days) >= 7 else "每周 " + days_cn(days)
    return "%s %s ~ %s%s" % (label, win.get("start_time"), win.get("end_time"),
                             "（跨午夜）" if win.get("cross_midnight") else "")


#: 各业务类型用于展示的主目标字段：(字段, 名称, 单位)
_TARGET_VIEW = {
    "compute": ("cpu_util_percent", "CPU 利用率", "%"),
    "memory": ("memory_percent", "内存占用", "%"),
    "io": ("target_bandwidth_mbps", "IO 吞吐", "MB/s"),
    "network": ("target_mbps", "网络吞吐", "Mbps"),
}


def _unit_seconds(load_type):
    """单个业务单元的典型耗时（秒），用于按负载强度换算速率。"""
    if load_type == "compute":
        try:
            from .engines.compute import estimate_unit_seconds

            return max(0.05, estimate_unit_seconds(units.COMPUTE_UNIT_OPS))
        except Exception:                       # noqa: BLE001
            return 0.4
    if load_type == "memory":
        # 100 MiB × 8 遍 = 1.6 GiB 访存，按顺序读写约 7 GB/s 估算
        return units.MEMORY_UNIT_BYTES / 7e9
    if load_type == "io":
        # 40000 次 4 KiB 随机写（约 156 MiB），按 300 MB/s 估算
        return units.IO_UNIT_BYTES / 300e6
    # 2000 次 HTTP GET：协议栈往返开销（每次 ~0.4 ms）+ 约 78 MiB 报文传输时间
    latency = NET_REQ_LATENCY_SEC * max(1, units.NET_UNIT_REQS)
    transfer = units.NET_UNIT_TOTAL_BYTES * 8 / 1e6 / NET_EFFECTIVE_MBPS
    return latency + transfer


def _capacity_units(load_type, cores, io_cap_mbps, net_cap_mbps):
    """本机某类型的估算容量（业务单元/秒），仅用于把负载强度换算成速率。"""
    sec = max(1e-6, _unit_seconds(load_type))
    if load_type == "compute":
        return max(1e-3, cores / sec)
    if load_type == "memory":
        # 内存型受“带宽”约束：并发再多也超不过本机内存带宽
        return max(1e-3, min(cores / sec, MEM_BANDWIDTH_BYTES / units.MEMORY_UNIT_BYTES))
    if load_type == "io":
        # IO 型取“带宽 / 单元字节”与“IOPS / 单元操作数”中的较大者（页缓存会放大带宽）
        by_bw = float(io_cap_mbps) * 1e6 / units.IO_UNIT_BYTES
        by_iops = IO_IOPS_CAP / float(units.IO_UNIT_OPS)
        return max(1e-3, by_bw, by_iops)
    # 容量按实际网卡速率折算（至少 100 Mbps）；NET_EFFECTIVE_MBPS 只用于估算单请求传输耗时
    net_mbps = max(float(net_cap_mbps), 100.0)
    by_link = net_mbps * 1e6 / 8.0 / units.NET_UNIT_TOTAL_BYTES
    by_req = NET_REQ_RATE_CAP / float(max(1, units.NET_UNIT_REQS))
    return max(1e-3, min(by_link, by_req))


def cpu_sec_per_unit(load_type, unit_seconds=None):
    """单个业务单元占用的 CPU 时间（秒）。

    计算型直接取实测单元耗时（纯 CPU 密集，1 个单元占满 1 个核 1 个单元时长）；
    内存 / IO / 网络型取 ``CPU_SEC_PER_UNIT`` 中的折算系数（见其注释）。
    """
    if load_type == "compute":
        secs = unit_seconds or {}
        return max(0.01, float(secs.get("compute") or _unit_seconds("compute")))
    return float(CPU_SEC_PER_UNIT.get(load_type) or 0.0)


#: 计算型留给负载的 CPU 余量（其余留给操作系统、采集与协议栈开销）
COMPUTE_HEADROOM = 0.85


#: 实测单元耗时相对理论估算值的最大采纳倍数。统计里的“平均完成耗时”包含排队，
#: 一旦历史运行过载，实测值会达到几十甚至几百秒，直接拿来折算会把建议值压到 1 个/秒。
MEASURED_CAP_RATIO = 3.0


def _effective_unit_seconds(unit_secs, measured):
    """取“估算值”与“实测值”中更大者作为容量折算依据（实测值封顶 3 倍）。

    本机实测（运行期间记录的业务单元平均完成耗时）通常大于理想估算值：
    它与其它业务、其它租户争抢 CPU，超线程也会降低单核效率。建议值按偏保守的
    一侧计算，才能保证“选低负载就真的不会把 CPU 打满”。

    但该统计包含排队等待，历史运行过载时会把“完成耗时”放大到几十秒以上；
    因此实测值最多采纳 ``MEASURED_CAP_RATIO`` 倍估算值，避免建议值被异常值压死。
    """
    out = dict(unit_secs)
    for lt in LOAD_TYPES:
        try:
            value = float((measured or {}).get(lt) or 0)
        except (TypeError, ValueError):
            value = 0.0
        nominal = float(out.get(lt) or 0)
        if value > 0:
            out[lt] = max(nominal, min(value, nominal * MEASURED_CAP_RATIO))
    return out


def _capacity_from(load_type, cores, io_cap, net_cap, unit_secs):
    """按给定的单元耗时重算本机容量（个/秒）。"""
    nominal = max(1e-9, _unit_seconds(load_type))
    static = _capacity_units(load_type, cores, io_cap, net_cap)
    sec = max(1e-9, float(unit_secs.get(load_type) or nominal))
    if load_type == "compute":
        return max(1e-3, cores * COMPUTE_HEADROOM / sec)
    # 非计算型：容量与单元耗时成反比（单元越重，每秒能完成的数量越少）
    return max(1e-3, static * nominal / sec)


def _unit_bounds(mix_frac, caps, tier, cores, io_cap, net_cap, unit_secs, capacity=None):
    """计算某档位下各类型的建议速率与预估资源占用（比例 0~1）。"""
    cpu_cost = dict((lt, cpu_sec_per_unit(lt, unit_secs)) for lt in LOAD_TYPES)
    capacity = capacity or dict((lt, _capacity_from(lt, cores, io_cap, net_cap, unit_secs))
                                for lt in LOAD_TYPES)
    rates = {}
    cpu_load = {}
    # 先算非计算型：按其自身容量的档位强度线性折算（只算实际参与加载的类型）
    for lt in LOAD_TYPES:
        if lt == "compute":
            continue
        if mix_frac and lt not in mix_frac:
            continue
        rates[lt] = capacity[lt] * tier
        cpu_load[lt] = rates[lt] * cpu_cost[lt] / max(1.0, cores)
    # 计算型：CPU 预算 = 档位强度 - 其它业务已占用的 CPU，再折算成单元速率
    others = sum(cpu_load.get(lt, 0.0) for lt in rates)
    budget = max(0.0, tier - others)
    rates["compute"] = capacity["compute"] * budget
    cpu_load["compute"] = budget
    out = {}
    for lt in LOAD_TYPES:
        if mix_frac and lt not in mix_frac:
            continue
        # 四类业务统一按整数个/秒填写：至少 1 个/秒，四舍五入到整数
        # （网络 1 个/秒 = NET_UNIT_REQS 次 HTTP 请求/秒，换算关系在界面上直接提示）
        out[lt] = max(1, int(round(max(0.0, rates[lt])))) if rates[lt] > 0 else 0
    return out, cpu_load, others


def reference_rates(mix=None, caps=None, unit_seconds=None, measured=None):
    """按业务类型给出低 / 中 / 高三档的推荐加载速度（个/秒，整数）。

    参数
    ----
    mix : dict
        ``{load_type: 权重}``，只需给出实际参与加载的类型；为空表示四类都参与。
    caps : dict
        主机能力（cores / 磁盘与网络容量），缺省时自动探测。
    measured : dict
        各类业务单元的实测平均完成耗时（秒）。传入后按“估算值 / 实测值取大者”
        折算容量，使建议速度与这台机器当前的真实能力一致。

    档位含义为该类型“自身容量”的 10%~20% / 20%~50% / 50%~80%；
    计算型是 CPU 密集型业务，混合加载时内存 / IO / 网络业务同样占用 CPU，
    因此计算型建议值会按其它业务的预估 CPU 占用做等量扣减。
    """
    caps = caps or {}
    cores = int(caps.get("cores") or 0) or _safe_cpu_count()
    io_cap = float((caps.get("safety") or {}).get("max_io_mbps") or 0) or DEFAULT_IO_CAP_MBPS
    net_cap = float((caps.get("safety") or {}).get("max_network_mbps") or 0) or net_capacity_mbps()
    nominal = dict((lt, float(_unit_seconds(lt))) for lt in LOAD_TYPES)
    if unit_seconds:
        nominal.update(dict((k, float(v)) for k, v in unit_seconds.items()
                            if k in LOAD_TYPES and v))
    unit_secs = _effective_unit_seconds(nominal, measured)
    calibrated = dict((lt, round(unit_secs[lt] - nominal[lt], 5) > 1e-6) for lt in LOAD_TYPES)
    # 实测值明显超出封顶倍数时，说明统计窗口里有过载/长排队，提示已截断
    clipped = dict((lt, bool((measured or {}).get(lt))
                    and float((measured or {}).get(lt) or 0) > nominal[lt] * MEASURED_CAP_RATIO)
                   for lt in LOAD_TYPES)
    frac = {}
    for lt in LOAD_TYPES:
        try:
            value = float((mix or {}).get(lt) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            frac[lt] = value
    total = sum(frac.values())
    if total > 0:
        frac = dict((lt, v / total) for lt, v in frac.items())
    else:
        # 未指定混合比例时按四类业务等权处理（返回给界面便于逐类型展示）
        frac = dict((lt, 0.25) for lt in LOAD_TYPES)
    capacity = dict((lt, round(_capacity_from(lt, cores, io_cap, net_cap, unit_secs), 3))
                    for lt in LOAD_TYPES)
    cpu_cost = dict((lt, round(cpu_sec_per_unit(lt, unit_secs), 6)) for lt in LOAD_TYPES)

    tiers = []
    for tier in LOAD_TIERS:
        rates, cpu_load, others = _unit_bounds(
            frac, caps, tier["strength"], cores, io_cap, net_cap, unit_secs, capacity)
        low_rates, _l, _o = _unit_bounds(
            frac, caps, tier["low"], cores, io_cap, net_cap, unit_secs, capacity)
        high_rates, _h, _o = _unit_bounds(
            frac, caps, tier["high"], cores, io_cap, net_cap, unit_secs, capacity)
        tiers.append({
            "key": tier["key"],
            "label": tier["label"],
            "range": "%d%%~%d%%" % (int(tier["low"] * 100), int(tier["high"] * 100)),
            "strength": round(tier["strength"], 3),
            "rates": rates,
            "min_rates": low_rates,
            "max_rates": high_rates,
            "cpu_load": dict((lt, round(v, 4)) for lt, v in cpu_load.items()),
            "cpu_total": round(min(1.0, tier["strength"]), 4),
            "cpu_from_others": round(others, 4),
        })

    notes = []
    if "compute" in frac:
        rate = tiers[1]["rates"].get("compute") or 0
        notes.append("计算型按本机 %.2f 秒/单元折算：每秒 %d 个约占用 CPU %.0f%%"
                     % (unit_secs["compute"], rate,
                        min(100.0, rate * unit_secs["compute"] / max(1, cores) * 100)))
    if "compute" in frac and len(frac) > 1:
        ded = tiers[1]["cpu_from_others"]
        notes.append("混合加载：内存/IO/网络业务本身会占用 CPU，计算型建议值已扣除约 "
                     "%.1f%% 的 CPU 占用（中负载档位）" % (ded * 100))
    if "compute" not in frac:
        notes.append("当前画像不含计算型业务；如需同时加载计算型，请按提示下调其建议值")
    elif unit_secs["compute"] / max(1, cores) >= 0.10:
        notes.append("本机单个计算单元较重（约 %.0f%% CPU/个），受整数速率限制档位粒度较粗；"
                     "如需更细的 CPU 利用率梯度，可改用核数更多 / 主频更高的机器"
                     % (unit_secs["compute"] / max(1, cores) * 100))
    if any(calibrated.values()):
        notes.append("部分类型已按本机实测单元耗时（%s）校正，容量较理论估算更保守"
                     % "、".join("%s %.2fs" % (LOAD_TYPE_LABELS[lt], unit_secs[lt])
                                 for lt in LOAD_TYPES if calibrated.get(lt)))
    if any(clipped.values()):
        notes.append("统计窗口内的实测耗时明显偏大（多为过载排队所致），"
                     "已按估算值的 %.0f 倍封顶：%s" %
                     (MEASURED_CAP_RATIO,
                      "、".join(LOAD_TYPE_LABELS[lt] for lt in LOAD_TYPES if clipped.get(lt))))
    if "network" in frac and float(capacity.get("network") or 0) < 1.0:
        net_cap_reqs = float(capacity.get("network") or 0) * units.NET_UNIT_REQS
        notes.append("网络业务单元的速率粒度较粗（1 个/秒 = %d 次请求/秒）：本机按链路折算容量约 "
                     "%.2f 个/秒（≈ %.0f 请求/秒），1 个/秒已接近或超出链路能力，"
                     "建议先按 1 个/秒试跑，再看“网络利用率”曲线判断是否需要换更高带宽的链路"
                     % (int(units.NET_UNIT_REQS), float(capacity.get("network") or 0), net_cap_reqs))
    notes.append("档位按各类业务“自身容量”的百分比折算：低 10%%~20%%、中 20%%~50%%、高 50%%~80%%；"
                 "四类业务加载速度统一按整数个/秒填写（网络 1 个/秒 = %d 次 HTTP 请求/秒）"
                 % int(units.NET_UNIT_REQS))
    return {
        "cores": cores,
        "io_cap_mbps": round(io_cap, 1),
        "net_cap_mbps": round(net_cap, 1),
        "rate_unit": units.RATE_UNIT,
        "rate_integer": True,
        # 速率输入控件口径：四类业务统一按“业务单元/秒”（整数，步长 1）填写
        "rate_min": dict((lt, units.RATE_MIN.get(lt, 1)) for lt in LOAD_TYPES),
        "rate_step": dict((lt, units.RATE_STEP.get(lt, 1)) for lt in LOAD_TYPES),
        "rate_scale": dict((lt, units.RATE_SCALE.get(lt, 1)) for lt in LOAD_TYPES),
        "rate_input_unit": dict((lt, units.RATE_INPUT_UNIT.get(lt, units.RATE_UNIT))
                                for lt in LOAD_TYPES),
        "mix": dict((lt, round(v, 4)) for lt, v in frac.items()),
        "capacity": capacity,
        "unit_seconds": dict((lt, round(unit_secs[lt], 5)) for lt in LOAD_TYPES),
        "unit_seconds_nominal": dict((lt, round(nominal[lt], 5)) for lt in LOAD_TYPES),
        "calibrated": calibrated,
        "cpu_sec_per_unit": cpu_cost,
        "tiers": tiers,
        "notes": notes,
    }


def _ramp_sec(profile):
    """速率爬坡时长（秒）。

    速率口径（直接指定各类型加载速度）下默认 **0 秒**：用户填多少就立刻按多少
    下发，切换生效时段时由调度窗口的 ``transition_sec`` 做平滑过渡。
    只有旧的“利用率口径”才需要 300 秒的启动爬坡，避免一上来就把设备压满。
    """
    rate_mode = str(profile.get("rate_mode") or "").lower() == "unit_rate" \
        or bool(profile.get("unit_rates"))
    default = 0.0 if rate_mode else 300.0
    try:
        value = profile.get("ramp_sec")
        return max(0.0, min(float(value) if value is not None else default, 86400.0))
    except (TypeError, ValueError):
        return default


def _task_target_view(task, scale):
    """预览用的目标视图：统一展示"每秒业务单元数"。

    网络型按需求以 100 个请求为一档展示（单位仍标注为 个/秒，便于与其他类型对齐）。
    """
    target = task.get("target") or {}
    value = target.get("unit_rate")
    if value is None:
        return None
    try:
        value = round(float(value) * scale, 2)
    except (TypeError, ValueError):
        return None
    if task.get("type") == "network":
        # 网络业务单元 = NET_UNIT_REQS 次请求；界面按“业务单元/秒”（整数）填写，
        # 同时给出折算后的 HTTP 请求速率，便于核对实际压测强度
        reqs = float(units.NET_UNIT_REQS)
        return {"field": "unit_rate", "label": "业务单元速率",
                "value": value, "unit": "个/秒（≈ %d 请求/秒）" % int(round(value * reqs)),
                "reqs_per_sec": int(round(value * reqs))}
    return {"field": "unit_rate", "label": "业务单元速率", "value": value, "unit": "个/秒"}


def _to_canonical_schedule(sched):
    """把画像层的 schedule（mode=always/absolute/recurring + cycle，支持多窗口）
    转换为 ``config.validate`` 可接受的规范 schedule（always / absolute /
    recurring_weekly），统一为 ``{timezone, windows:[...]}`` 形态。

    画像层用 ``recurring`` + ``cycle``（daily/weekly）表达更直观；规范层仅区分
    ``recurring_weekly``，因此 daily 映射为“每周七天”的循环，二者运行语义一致。
    """
    if isinstance(sched.get("windows"), list) and sched["windows"]:
        return {"timezone": "", "windows": [_canon_window(w) for w in sched["windows"]]}
    return {"timezone": "", "windows": [_canon_window(sched)]}


def build_scenario(profile, caps=None):
    """构建并经安全性收敛后的场景配置。

    参数
    ----
    profile : dict
        高层负载画像，字段见下方说明。
    caps : dict, optional
        主机能力（capability_probe 的结果），用于内存/磁盘容量收敛与默认值。

    返回
    ----
    dict 含 ``scenario`` / ``computation`` / ``warnings`` / ``errors``。
    """
    errors = []
    warnings = []
    computation = []

    if not isinstance(profile, dict):
        raise LoadsimError(ErrorCode.BAD_REQUEST, "负载画像应为对象")

    name = str(profile.get("name") or "混合负载画像").strip() or "混合负载画像"
    note = str(profile.get("note") or "")

    # 1) 生效时间段的加载速度（新版直接给速率，取代原来的分时段利用率）
    schedule_cfg, sched_errors = build_schedule(profile)
    canonical_schedule = _to_canonical_schedule(schedule_cfg)
    window_rates = {}
    for win in canonical_schedule["windows"]:
        for lt, val in (win.get("unit_rates") or {}).items():
            try:
                val = float(val)
            except (TypeError, ValueError):
                continue
            if val > 0:
                window_rates[lt] = max(window_rates.get(lt, 0.0), val)

    raw_rates = profile.get("unit_rates") if isinstance(profile.get("unit_rates"), dict) else {}
    manual_rates = bool(window_rates) or any(
        float(raw_rates.get(lt) or 0) > 0 for lt in LOAD_TYPES) or \
        str(profile.get("rate_mode") or "").lower() == "unit_rate"

    # 2) 利用率：优先取画像显式值；多生效时间段未显式给出时，按各时段时长加权计算。
    #    速率口径（直接指定各类型加载速度）下不再使用利用率。
    util = profile.get("utilization")
    if util is None and any(w.get("utilization") is not None
                            for w in canonical_schedule["windows"]):
        util = weighted_utilization(canonical_schedule["windows"], 50.0)
    if util is None:
        util = 0.0 if manual_rates else 50.0
    try:
        util = float(util)
    except (TypeError, ValueError):
        errors.append("设备平均利用率必须是数值（5 ~ 80）")
        util = 50.0
    if util and util < MIN_UTIL:
        errors.append("设备平均利用率 %s%% 低于下限 %s%%" % (_fmt(util), _fmt(MIN_UTIL)))
        util = MIN_UTIL
    if util > MAX_UTIL:
        errors.append("设备平均利用率 %s%% 高于上限 %s%%，已收敛至 %s%%" % (_fmt(util), _fmt(MAX_UTIL), _fmt(MAX_UTIL)))
        warnings.append("利用率已被安全上限收敛至 %s%%" % _fmt(MAX_UTIL))
        util = MAX_UTIL

    # 2) 混合比例
    fractions, mix_errors = _norm_mix(profile.get("mix") or {})
    errors.extend(mix_errors)
    if not fractions:
        return {"scenario": None, "computation": [], "warnings": warnings, "errors": errors}

    caps = caps or {}
    cores = int(caps.get("cores") or 0) or _safe_cpu_count()
    mem_total_mib = float(caps.get("mem_total_mib") or 0) or _safe_total_memory()
    mem_available_mib = float(caps.get("mem_available_mib") or 0) or (mem_total_mib * 0.8)

    # 安全上限
    safety = profile.get("safety") or {}
    max_cpu_percent = float(safety.get("max_cpu_percent") or 95)
    max_memory_percent = min(MAX_MEMORY_PERCENT, float(safety.get("max_memory_percent") or MAX_MEMORY_PERCENT))
    io_cap = float(safety.get("max_io_mbps") or 0) or DEFAULT_IO_CAP_MBPS
    net_cap = float(safety.get("max_network_mbps") or 0) or net_capacity_mbps()

    io_directory = (profile.get("io_directory") or _default_io_directory()).strip()
    net_role = (profile.get("net_role") or "loopback").strip().lower()
    net_port = int(profile.get("net_port") or 9000)

    # 发现并使用服务器全部真实资源：IO 负载分散到所有真实磁盘的挂载点，
    # 网络负载分散到所有带地址的真实网卡（每个网卡一个 IPv4）。
    disk_mounts = caps.get("disk_mounts") or []
    io_directories = [m.get("mount") for m in disk_mounts if m.get("mount")] or [io_directory]
    if len(io_directories) > 1:
        warnings.append("已发现 %d 个可用磁盘挂载点，IO 负载将平均分散到这些磁盘" % len(io_directories))
    nic_addrs = [n.get("address") for n in (caps.get("nics") or []) if n.get("address")]
    if len(nic_addrs) > 1 and net_role != "loopback":
        warnings.append("已发现 %d 张带地址的网卡，网络负载将平均分散到这些网卡" % len(nic_addrs))
    elif len(nic_addrs) > 1:
        # 回环自测走 127.0.0.1：同机同址流量由内核本地路由处理，不占用网卡，
        # 因而不再按网卡绑定源地址（否则用网卡地址访问回环会被内核拒绝）。
        warnings.append("已发现 %d 张带地址的网卡；回环自测使用 127.0.0.1，不占用网卡带宽" % len(nic_addrs))

    tasks = []
    next_idx = [0]

    def _tid(prefix):
        next_idx[0] += 1
        return "%s-%d" % (prefix, next_idx[0])

    # 负载量口径：每秒投放的业务单元数（开环固定速率）。
    # 用户既可以按"设备负载强度(%)"自动换算，也可以直接给出各类型的单元速率
    # （profile.unit_rates，单位 个/秒），后者优先级更高。
    sum_sq = sum(v * v for v in fractions.values()) or 1.0
    rate_mode = str(profile.get("rate_mode") or "utilization").lower()
    explicit_rates = profile.get("unit_rates") or {}
    if not isinstance(explicit_rates, dict):
        explicit_rates = {}
    if window_rates:
        rate_mode = "unit_rate"
    # 未显式给出速率的类型：中负载档位的建议值兜底（速率口径）
    fallback_rates = {}
    if manual_rates:
        ref = reference_rates(fractions, {"cores": cores,
                                          "safety": {"max_io_mbps": io_cap,
                                                     "max_network_mbps": net_cap}})
        fallback_rates = (ref["tiers"][1]["rates"] if len(ref["tiers"]) > 1 else {})
    rates = {}
    for lt in LOAD_TYPES:
        frac = fractions.get(lt)
        if not frac:
            continue
        u_i = util * frac / sum_sq
        cap = _capacity_units(lt, cores, io_cap, net_cap)
        rate = None
        if rate_mode == "unit_rate" and explicit_rates.get(lt) is not None:
            try:
                rate = float(explicit_rates[lt])
            except (TypeError, ValueError):
                rate = None
            if rate is not None and rate <= 0:
                errors.append("%s 的单元速率必须大于 0" % LOAD_TYPE_LABELS[lt])
                rate = None
        if window_rates.get(lt):
            rate = float(window_rates[lt])
        if rate is None:
            if manual_rates and fallback_rates.get(lt):
                rate = float(fallback_rates[lt])
                warnings.append("%s 未指定加载速度，已按中负载档位建议值 %s 个/秒 设定"
                                % (LOAD_TYPE_LABELS[lt], _fmt(rate)))
            else:
                rate = cap * u_i / 100.0
        rate = max(0.001, round(rate, 3))
        rates[lt] = rate
        if cap > 0 and rate != cap * u_i / 100.0:
            # 手动/分时段指定速率时，"设备负载强度"按该类型容量的占比折算，便于对照
            u_i = rate / cap * 100.0
        if cap > 0 and rate > cap * 1.2:
            warnings.append("%s 目标速率 %.2f 个/秒 已超过本机估算容量 %.2f 个/秒，"
                            "实际吞吐可能达不到目标、延迟会上升"
                            % (LOAD_TYPE_LABELS[lt], rate, cap))

        if lt == "compute":
            # CPU 密集型单元用多进程铺满核，每进程只跑 1 个执行线程：
            # Python 线程受 GIL 限制，多线程只会让单元耗时成倍放大。
            threads = 1
            tasks.append({
                "task_id": _tid("cpu"),
                "type": "compute",
                "enabled": True,
                "target": {
                    "unit_rate": rate,
                    "mode": "mixed",
                    "workers": 0,
                    "threads": threads,
                    "shards": 0,
                    # 每进程再按进程数均分；按 8 倍核数留出排队余量，避免正常调度抖动被误判为丢弃
                    "max_in_flight": max(64, min(4096, max(1, cores) * 8)),
                    "request_timeout_ms": 60000,
                    "ramp_sec": _ramp_sec(profile),
                    "affinity": [],
                },
                "work_unit": {"unit_ops": units.COMPUTE_UNIT_OPS},
                "control": {"period_sec": 5, "tolerance": 10},
            })
            computation.append(_citem(
                lt, "计算单元速率 = %s 个/秒（设备负载强度 %.1f%% → 本机估算容量约 %.1f 个/秒；"
                    "每个单元 = 100 万次模乘累加）" % (_fmt(rate), u_i, cap)))
        elif lt == "memory":
            threads = max(1, min(8, int(math.ceil(rate * _unit_seconds("memory")))))
            need_mib = threads * 100.0
            if mem_available_mib and need_mib > mem_available_mib - MEMORY_SAFETY_MARGIN_MIB:
                threads = max(1, int((mem_available_mib - MEMORY_SAFETY_MARGIN_MIB) // 100))
                warnings.append("内存遍历工作区已按可用内存收敛为 %d 个线程（约 %.0f MiB）"
                                % (threads, threads * 100.0))
            tasks.append({
                "task_id": _tid("mem"),
                "type": "memory",
                "enabled": True,
                "target": {
                    "unit_rate": rate,
                    "access_mode": "sequential",
                    "block_kib": 64,
                    "workers": 1,
                    "concurrency": threads,
                    "max_in_flight": max(8, threads * 2),
                    "request_timeout_ms": 30000,
                    "ramp_sec": _ramp_sec(profile),
                },
                "work_unit": {"unit_bytes": units.MEMORY_UNIT_BYTES},
                "control": {"period_sec": 5, "tolerance": 10},
                "safety": {"max_memory_mib": int(threads * 120)},
            })
            computation.append(_citem(
                lt, "内存遍历任务速率 = %s 个/秒（设备负载强度 %.1f%%；每单元 = 100 MiB 顺序读写 %d 遍，"
                    "工作区约 %.0f MiB）"
                % (_fmt(rate), u_i, units.MEMORY_UNIT_PASSES, need_mib)))
        elif lt == "io":
            # 并发按“每秒任务数 × 单任务耗时”的 4 倍估算，保证磁盘队列里始终有请求
            threads = max(2, min(32, int(math.ceil(rate * _unit_seconds("io") * 4))))
            tasks.append({
                "task_id": _tid("io"),
                "type": "io",
                "enabled": True,
                "target": {
                    "unit_rate": rate,
                    "directory": io_directory,
                    "directories": list(io_directories),
                    "block_kib": 4,
                    "concurrency": threads,
                    "workers": 1,
                    "pattern": "random",
                    "read_write_ratio": "0:100",
                    "fsync_ratio": 0.0,
                    "direct_io": False,
                    "file_size_mib": 512,
                    "max_in_flight": max(8, threads * 4),
                    "request_timeout_ms": 30000,
                    "ramp_sec": _ramp_sec(profile),
                },
                "work_unit": {"unit_ops": units.IO_UNIT_OPS},
                "control": {"period_sec": 5, "tolerance": 10},
                "safety": {"cleanup": True},
            })
            computation.append(_citem(
                lt, "IO 任务速率 = %s 个/秒（设备负载强度 %.1f%%；每单元 = %d 次 4 KiB 随机写，"
                    "合计约 %.1f MiB/s）"
                % (_fmt(rate), u_i, units.IO_UNIT_OPS, rate * units.IO_UNIT_BYTES / 1048576.0)))
        else:  # network
            # 并发按“每秒任务数 × 单任务耗时”的 2 倍估算，保证高请求速率下有足够连接
            threads = max(2, min(64, int(math.ceil(rate * _unit_seconds("network") * 2))))
            common_net = {
                "protocol": "http",
                "remote_port": net_port,
                "request_bytes": units.NET_REQUEST_BYTES,
                "response_bytes": units.NET_RESPONSE_BYTES,
                "max_in_flight": max(16, threads * 8),
                "request_timeout_ms": 10000,
                "ramp_sec": _ramp_sec(profile),
                "connections": threads,
            }
            if net_role == "loopback":
                tasks.append({
                    "task_id": _tid("net-server"),
                    "type": "network",
                    "enabled": True,
                    "target": dict(common_net, role="server", remote_host="0.0.0.0",
                                   bind_host="0.0.0.0"),
                    "work_unit": {"unit_reqs": units.NET_UNIT_REQS},
                    "control": {"period_sec": 5, "tolerance": 10},
                    "safety": {"allow_remote": True},
                })
            tasks.append({
                "task_id": _tid("net-client"),
                "type": "network",
                "enabled": True,
                "target": dict(common_net, role="client", remote_host="127.0.0.1",
                               unit_rate=rate, workers=1),
                "work_unit": {"unit_reqs": units.NET_UNIT_REQS},
                "control": {"period_sec": 5, "tolerance": 10},
                "safety": {"allow_remote": True},
            })
            computation.append(_citem(
                lt, "HTTP 请求速率 = %s 个/秒（设备负载强度 %.1f%% → 本机估算容量约 %.0f 个/秒；"
                    "每单元 %d 次请求（每次 8 KiB 请求、32 KiB 响应），约合 %.1f Mbps）"
                % (_fmt(rate), u_i, cap, units.NET_UNIT_REQS,
                   rate * units.NET_UNIT_TOTAL_BYTES * 8 / 1e6)))

    # 计算型预计 CPU 占用：速率 × 单单元耗时 / 核数。超过 85% 说明设定速度已超出本机能力，
    # 实际会排队（延迟升高、吞吐达不到目标），提前给出告警而不是让人以为“怎么设都是 100%”。
    if "compute" in window_rates and cores:
        unit_sec = _unit_seconds("compute")
        predicted = window_rates["compute"] * unit_sec / max(1.0, float(cores)) * 100.0
        computation.append(_citem(
            "compute", "计算型加载速度 %s 个/秒 × 单单元约 %.2f 秒 ÷ %d 核 ≈ 预计占用 CPU %.0f%%"
            % (_fmt(window_rates["compute"]), unit_sec, cores, min(999.0, predicted))))
        if predicted > 85:
            warnings.append("计算型 %s 个/秒 预计占用 CPU 约 %.0f%%，已接近本机上限："
                            "实际会排队、延迟升高；如需更低利用率请下调加载速度"
                            % (_fmt(window_rates["compute"]), predicted))

    errors.extend(sched_errors)

    scenario = {
        "scenario_id": (profile.get("scenario_id") or "profile-%s" % _slug(name))[:64],
        "name": name,
        "timezone": str(profile.get("timezone") or "Asia/Shanghai"),
        "host_id": str(profile.get("host_id") or ""),
        "sample_interval_sec": int(profile.get("sample_interval_sec") or 1),
        "control_interval_sec": int(profile.get("control_interval_sec") or 5),
        "aggregate_interval_sec": int(profile.get("aggregate_interval_sec") or 60),
        "retention_days": int(profile.get("retention_days") or 30),
        "safety": {
            "max_cpu_percent": max_cpu_percent if max_cpu_percent else 95,
            "max_memory_mib": 0,
            "allow_remote_network": bool(net_role != "loopback"),
            "max_io_mbps": io_cap if io_cap else 0,
            "max_network_mbps": net_cap if net_cap else 0,
        },
        "export": {"dir": "", "formats": ["csv", "xlsx", "docx"], "auto_export": False},
        "schedule": canonical_schedule,
        "platform": {"profile": "auto", "numa_policy": "auto", "auto_calibration": True},
        "tasks": tasks,
        "note": note,
    }

    if util > 0:
        scenario["utilization"] = round(util, 1)

    # 绝对时间段已全部结束的配置无法生效，提前给出提示，避免“到点不运行”的误解
    abs_wins = [w for w in (canonical_schedule.get("windows") or []) if w.get("mode") == "absolute"]
    all_wins = canonical_schedule.get("windows") or []
    if abs_wins and len(abs_wins) == len(all_wins):
        from .util import from_iso_local

        now_ts = time.time()
        ended = True
        for w in abs_wins:
            try:
                end_ts = from_iso_local(w.get("end_datetime"), _tz_of(canonical_schedule))
            except Exception:                    # noqa: BLE001
                ended = False
                break
            if end_ts is None or end_ts > now_ts:
                ended = False
                break
        if ended:
            warnings.append("所有生效时间段的结束时间均已过去（按设备本地时间 %s 判断），"
                            "该配置创建后不会自动运行；请调整起止时间后再创建。" %
                            time.strftime("%Y-%m-%d %H:%M"))

    # 各生效时间段的详细配置（供向导“预览配置”逐时段展示）
    schedule_windows = []
    for idx, win in enumerate(canonical_schedule.get("windows") or [], 1):
        w_rates = win.get("unit_rates") or {}
        w_util = win.get("utilization")
        w_util = float(w_util) if w_util is not None else util
        task_views = []
        for task in tasks:
            rate = w_rates.get(task["type"])
            if rate:
                view = {"field": "unit_rate",
                        "label": "业务单元速率",
                        "value": round(float(rate), 2),
                        "unit": "个/秒",
                        "step": 1}
            else:
                scale = (w_util / util) if util else 1.0
                view = _task_target_view(task, scale)
            if view:
                task_views.append(dict(view, task_id=task["task_id"], type=task["type"]))
        schedule_windows.append({
            "index": idx,
            "mode": win.get("mode"),
            "description": _window_desc(win),
            "utilization": round(w_util, 1) if w_util else None,
            "unit_rates": dict(w_rates) or None,
            "transition_sec": int(win.get("transition_sec") or 0),
            "tasks": task_views,
        })

    return {
        "scenario": scenario,
        "computation": computation,
        "warnings": warnings,
        "errors": errors,
        "weighted_utilization": round(
            weighted_utilization(canonical_schedule.get("windows"), util), 1),
        "schedule_windows": schedule_windows,
    }


def _citem(load_type, text):
    return {"load_type": load_type, "label": LOAD_TYPE_LABELS.get(load_type, load_type), "detail": text}


def _fmt(v):
    return ("%.1f" % v).rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _slug(text):
    s = re.sub(r"[^A-Za-z0-9_.-]+", "-", text.lower()).strip("-")
    return s or "run"


def _safe_cpu_count():
    try:
        import multiprocessing

        return multiprocessing.cpu_count() or 1
    except Exception:
        return 1


def _safe_total_memory():
    try:
        from .collector import total_memory_mib

        return total_memory_mib() or 0
    except Exception:
        return 0


def validate_profile(profile):
    """轻量校验画像结构并返回 (ok, errors)。"""
    errors = []
    if not isinstance(profile, dict):
        return False, ["负载画像应为对象"]
    util = profile.get("utilization")
    try:
        util = float(util)
    except (TypeError, ValueError):
        errors.append("设备平均利用率必须是数值（5 ~ 80）")
    else:
        if util < MIN_UTIL or util > MAX_UTIL:
            errors.append("设备平均利用率应在 %s%% ~ %s%% 之间" % (_fmt(MIN_UTIL), _fmt(MAX_UTIL)))
    _, mix_errors = _norm_mix(profile.get("mix") or {})
    errors.extend(mix_errors)
    _, sched_errors = build_schedule(profile)
    errors.extend(sched_errors)
    return (len(errors) == 0), errors
