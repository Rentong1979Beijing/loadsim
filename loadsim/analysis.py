"""多段对比分析（FR-10）：统计量计算、自动聚合段、图表数据准备。"""

import math
import time

from .util import from_iso, to_iso

#: 资源指标中文名（导出与图表标题使用）
METRIC_LABELS = {
    "cpu_percent": "CPU 利用率(%)",
    "cpu_mhz": "CPU 运行主频(MHz)",
    "cpu_load_percent": "模拟负载 CPU 占用(%)",
    "cpu_other_percent": "其他程序 CPU 占用(%)",
    "mem_load_mib": "模拟负载内存占用(MiB)",
    "mem_other_mib": "其他程序内存占用(MiB)",
    "io_load_mbps": "模拟负载磁盘读写(MB/s)",
    "io_other_mbps": "其他程序磁盘读写(MB/s)",
    "net_load_mbps": "模拟负载网络吞吐(Mbps)",
    "net_other_mbps": "其他程序网络吞吐(Mbps)",
    "mem_used_mib": "系统内存占用(MiB)",
    "mem_mib": "任务内存占用(MiB)",
    "mem_bandwidth_mbps": "内存带宽(Mbps)",
    "iops": "IOPS",
    "io_mbps": "磁盘带宽(Mbps)",
    "net_mbps": "网络带宽(Mbps)",
    "pps": "网络 PPS",
    "disk_read_mbps": "磁盘读带宽(Mbps)",
    "disk_write_mbps": "磁盘写带宽(Mbps)",
    "net_rx_mbps": "网络接收(Mbps)",
    "net_tx_mbps": "网络发送(Mbps)",
    "unit_rate": "业务单元吞吐(个/秒)",
    "unit_avg_us": "业务单元平均耗时(us)",
    "latency_avg_ms": "平均延迟(ms)",
    "latency_p50_ms": "P50 延迟(ms)",
    "latency_p90_ms": "P90 延迟(ms)",
    "latency_p99_ms": "P99 延迟(ms)",
    "latency_max_ms": "最大延迟(ms)",
    "inflight": "在途业务单元数",
    "dropped": "丢弃数",
    "timeout": "超时数",
    "success_rate": "成功率(%)",
    "error_rate": "错误率(%)",
    "http_rps": "HTTP 请求速率(req/s)",
}


def _percentile(sorted_values, pct):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return float(sorted_values[lo])
    return float(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo))


def _as_ts(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return from_iso(str(value))


def _first_ts(data, *names):
    """按优先级取第一个能解析成时间戳的字段。

    runs 表里存的是 start_ts / end_ts（ISO 字符串），早先的代码却按
    start_unix / end_unix 取，结果永远是 None——已停止的历史任务被当成
    “刚刚结束”，计数窗口全都落在运行时段之外，页面上就是一片 0。
    这里兼容两种字段名，先试数值/ISO 时间，实在没有再交给调用方兜底。
    """
    if not data:
        return None
    for name in names:
        ts = _as_ts(data.get(name))
        if ts:
            return ts
    return None


#: 区间内的业务单元数超过这个值就改用“分层抽样”估算分位数。
#: 3000 万行时精确排序要几十秒（现场“开始对比”卡到超时就是这里），
#: 抽样 1~2 万条估算 P95 的误差在 0.5% 以内，且会明确标注为估算。
P95_EXACT_LIMIT = 120000


def _run_bounds(store, run_id):
    run = store.get_run(run_id) or {}
    cfg = run.get("config") or {}
    start_ts = _first_ts(run, "start_unix", "start_ts")
    end_ts = _first_ts(run, "end_unix", "stop_unix", "end_ts")
    return run, cfg, start_ts, end_ts


def segment_stats(store, run_id, task_id=None, start=None, end=None, with_resources=True):
    """计算单个对比段的统计量。

    计数/均值/成功率走 ``unit_bins`` 精确缓存（整格求和 + 两端回原始表补齐），
    千万行的区间也是毫秒级；只有分位数在大区间改用分层抽样，
    并在 ``sampled`` / ``sample_size`` 中标明，页面按“约”显示。

    返回字段：count / avg / min / max / p50 / p95 / p99 / throughput / success_rate /
    资源指标均值与最大值。
    """
    s_ts = _as_ts(start)
    e_ts = _as_ts(end)
    _run, _cfg, run_s, run_e = _run_bounds(store, run_id)
    if s_ts is None:
        s_ts = run_s
    if e_ts is None:
        e_ts = run_e or time.time()
    agg = store.unit_stats_range(run_id, s_ts, e_ts, task_id) if s_ts and e_ts else \
        {"n": 0, "dur_sum_us": 0, "ok_n": 0, "bins": False}
    count = int(agg.get("n") or 0)
    out = {
        "task_id": task_id,
        "start_ts": to_iso(s_ts) if s_ts else None,
        "end_ts": to_iso(e_ts) if e_ts else None,
        "count": count,
        "avg_us": round(float(agg.get("dur_sum_us") or 0) / count, 1) if count else None,
        "min_us": None,
        "max_us": None,
        "p50_us": None,
        "p95_us": None,
        "p99_us": None,
        "sampled": False,
        "sample_size": None,
        "from_cache": bool(agg.get("bins")),
        "success_rate": round(float(agg.get("ok_n") or 0) * 100.0 / count, 2) if count else None,
        "throughput": None,
        "duration_sec": None,
        "resources": {},
    }
    if count:
        if count <= P95_EXACT_LIMIT:
            durations = store.work_unit_durations(run_id, task_id, s_ts, e_ts)
            durations.sort()
            out["min_us"] = int(durations[0])
            out["max_us"] = int(durations[-1])
        else:
            durations, meta = store.sample_durations(run_id, task_id, s_ts, e_ts)
            durations.sort()
            out["sampled"] = True
            out["sample_size"] = len(durations)
            out["sample_meta"] = meta
            if durations:
                out["min_us"] = int(durations[0])
                out["max_us"] = int(durations[-1])
        if durations:
            out["p50_us"] = round(_percentile(durations, 50), 1)
            out["p95_us"] = round(_percentile(durations, 95), 1)
            out["p99_us"] = round(_percentile(durations, 99), 1)
        first = last = None
        if task_id:
            row = store._one(                                    # noqa: SLF001 - 内部聚合
                "SELECT MIN(start_unix) AS a, MAX(end_unix) AS b FROM work_units"
                " WHERE run_id=? AND task_id=? AND start_unix>=? AND start_unix<=?",
                (run_id, task_id, s_ts, e_ts))
        else:
            row = store._one(                                    # noqa: SLF001 - 内部聚合
                "SELECT MIN(start_unix) AS a, MAX(end_unix) AS b FROM work_units"
                " WHERE run_id=? AND start_unix>=? AND start_unix<=?", (run_id, s_ts, e_ts))
        if row:
            first, last = row["a"], row["b"]
        if first and last and last > first:
            out["duration_sec"] = round(last - first, 3)
            out["throughput"] = round(count / max(1e-6, last - first), 3)
        elif s_ts and e_ts:
            out["duration_sec"] = round(e_ts - s_ts, 3)
            out["throughput"] = round(count / max(1e-6, e_ts - s_ts), 3)

    if with_resources:
        metrics = ["cpu_percent", "mem_used_mib", "iops", "io_mbps", "net_mbps", "pps",
                   "mem_mib", "mem_bandwidth_mbps", "unit_avg_us", "unit_rate",
                   "latency_avg_ms", "latency_p90_ms", "latency_p99_ms",
                   "inflight", "dropped", "timeout", "http_rps", "error_rate"]
        for metric in metrics:
            rows = store.query_samples(run_id, task_id, metric, s_ts, e_ts, limit=200000)
            values = [r["actual_value"] for r in rows if r["actual_value"] is not None]
            if not values:
                continue
            out["resources"][metric] = {
                "avg": round(sum(values) / len(values), 2),
                "max": round(max(values), 2),
                "min": round(min(values), 2),
                "samples": len(values),
            }
    return out


#: “单位时间完成单元数量”面板的固定时间窗（5 分钟 / 1 小时 / 12 小时 / 24 小时 / 1 周）
UNIT_COUNT_WINDOWS = (
    ("5m", 300, "近 5 分钟"),
    ("1h", 3600, "近 1 小时"),
    ("12h", 43200, "近 12 小时"),
    ("24h", 86400, "近 24 小时"),
    ("1w", 604800, "近 1 周"),
)


def ensure_unit_bins(store, run_id, end_ts=None, progress=None, should_stop=None):
    """保证 unit_bins 已覆盖到本次运行最后一个业务单元（增量补齐），返回是否完整。

    第一次调用会对该次运行做一次全量汇总（千万行的运行约 20 秒），之后每次只补
    末尾新增的几分钟，因此“近 5 分钟 / 1 小时 / …”的计数查询始终是毫秒级。

    运行中的任务水位线留 lag（默认 2 个格 = 10 分钟）不推进，那一段随时会有新
    单元落进来，交给原始明细表实时统计；已停止的任务直接汇到最后一个单元。
    """
    run = store.get_run(run_id) or {}
    running = str(run.get("status") or "") == "running"
    if end_ts is None:
        end_ts = time.time() if running else (
            _first_ts(run, "end_unix", "stop_unix", "end_ts") or time.time())
    end_ts = float(end_ts)
    lag = store.UNIT_BIN_SEC * 2 if running else 0
    last = store.unit_last_ts(run_id)
    if last is None:
        return True                      # 这次运行没有业务单元，不必建缓存
    target = float(last) - lag
    covered = store.unit_bins_covered(run_id)
    if covered is not None and covered >= target:
        return True
    info = store.unit_bins_build(run_id, end_ts=end_ts, progress=progress,
                                 should_stop=should_stop, lag_sec=lag)
    if info.get("partial"):
        return False
    covered = store.unit_bins_covered(run_id)
    return covered is not None and covered >= target


def unit_count_table(store, run_id, end_ts=None, custom=None, progress=None, should_stop=None):
    """各类型模拟负载在 5 分钟 / 1 小时 / 12 小时 / 24 小时 / 1 周 / 自定义时段内完成的单元数。

    全部是精确计数（unit_bins 整格求和 + 两端回原始表补齐），不是估算。
    已停止的任务以“停止时刻”为窗口右端，否则看历史任务会全部是 0。
    """
    run = store.get_run(run_id)
    if not run:
        return None
    running = str(run.get("status") or "") == "running"
    if end_ts is None:
        end_ts = time.time() if running else (
            _first_ts(run, "end_unix", "stop_unix", "end_ts") or time.time())
    end_ts = float(end_ts)
    if not running:
        # 已停止的任务：以“最后一个业务单元”为窗口右端。任务停止到最后一个单元
        # 之间常常还差几分钟（引擎先停采集再落记录），若按停止时刻算，最近 5 分钟
        # 会显示 0 个，看起来像没统计到。右端加 1 微秒，保证最后一个单元被算进去
        # （区间是右开区间）。
        last = store.unit_last_ts(run_id)
        if last:
            end_ts = min(end_ts, float(last)) + 0.000001
    complete = ensure_unit_bins(store, run_id, end_ts=end_ts, progress=progress,
                                should_stop=should_stop)

    type_of = {}
    for t in store.get_tasks(run_id) or []:
        type_of[t.get("task_id")] = t.get("load_type")

    windows = [{"key": key, "sec": sec, "label": label,
                "start_ts": end_ts - sec, "end_ts": end_ts}
               for key, sec, label in UNIT_COUNT_WINDOWS]
    per_task = store.unit_counts_window(
        run_id, end_ts, [(w["key"], w["sec"]) for w in windows])

    def _rows(counts):
        rows = []
        for lt in LOAD_TYPE_ORDER:
            tasks = [{"task_id": tid, "count": int(counts.get(tid) or 0)}
                     for tid in counts if type_of.get(tid) == lt]
            total = sum(x["count"] for x in tasks)
            rows.append({"type": lt, "label": LOAD_TYPE_NAMES[lt], "count": total, "tasks": tasks})
        return rows

    by_window = {}
    for w in windows:
        counts = {tid: cell.get(w["key"], 0) for tid, cell in per_task.items()}
        by_window[w["key"]] = _rows(counts)
    rows = by_window.get("1h") or _rows({})

    custom_out = None
    if custom and custom.get("start") and custom.get("end"):
        cs = _as_ts(custom.get("start"))
        ce = _as_ts(custom.get("end"))
        if cs is not None and ce is not None and ce > cs:
            counts = {}
            for tid in type_of:
                counts[tid] = store.unit_stats_range(run_id, cs, ce, tid)["n"]
            custom_out = {"start_ts": cs, "end_ts": ce, "rows": _rows(counts),
                          "total": sum(x["count"] for x in _rows(counts))}

    total = sum(x["count"] for x in rows)
    return {
        "run_id": run_id,
        "end_ts": end_ts,
        "end_mode": "now" if running else "run_end",
        "end_label": "当前时刻" if running else "本次任务最后一个业务单元时刻",
        "complete": bool(complete),
        "windows": [{"key": w["key"], "label": w["label"], "sec": w["sec"],
                     "start_ts": w["start_ts"], "end_ts": w["end_ts"],
                     "rows": by_window.get(w["key"], []),
                     "total": sum(x["count"] for x in by_window.get(w["key"], []))}
                    for w in windows],
        "rows": rows,
        "total": total,
        "custom": custom_out,
        "unit_bin_sec": store.UNIT_BIN_SEC,
    }


def compare_segments(store, items):
    """对多个段做对比统计。

    items: [{"name":..., "run_id":..., "task_id":..., "start":..., "end":...}]
    """
    rows = []
    for item in items:
        stats = segment_stats(store, item["run_id"], item.get("task_id"),
                              item.get("start"), item.get("end"))
        stats["name"] = item.get("name") or "未命名段"
        stats["run_id"] = item.get("run_id")
        stats["scenario_id"] = item.get("scenario_id")
        rows.append(stats)
    return rows


def ensure_segments(store, run_id, cfg, auto=True):
    """按聚合间隔生成自动聚合段（FR-10）。运行超过 12 小时时不再自动切段，避免段表膨胀。"""
    if not auto:
        return []
    existing = store.list_segments(run_id)
    if existing:
        return existing
    run = store.get_run(run_id)
    if not run:
        return []
    interval = max(60, int(cfg.get("aggregate_interval_sec") or 60))
    # 首末时刻都走索引定位（MIN/MAX 各一次索引查找），不再对全表做 COUNT/AVG：
    # 3360 万行的一次汇总要三分钟，而这里只需要两个时间点。
    first_ts, last_ts = store.unit_bounds(run_id)
    if first_ts is None:
        return []
    start = float(first_ts)
    end = float(last_ts or start)
    if end <= start:
        return []
    if end - start > 12 * 3600:
        store.add_segment(run_id, "全时段", start, end, actor="system", auto=True)
        return store.list_segments(run_id)
    cursor = start
    idx = 1
    created = 0
    while cursor < end and created < 400:
        seg_end = min(cursor + interval, end)
        store.add_segment(run_id, "自动段%02d (%s)" % (idx, _hhmm(cursor)), cursor, seg_end,
                          actor="system", auto=True)
        cursor = seg_end
        idx += 1
        created += 1
    return store.list_segments(run_id)


def _hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def auto_segments(*args, **kwargs):  # 兼容旧名称
    return ensure_segments(*args, **kwargs)


#: 曲线可选时间粒度（秒）：realtime 为“实时”视图（最近 5 分钟，按秒展示）
SERIES_WINDOWS = {"realtime": 300, "1h": 3600, "12h": 43200, "1d": 86400,
                  "1w": 604800, "30d": 2592000}

#: 各粒度固定的聚合桶宽（秒），与后端采集/汇总的分层完全对应（1.9.18）：
#: 实时 5 分钟按 3 秒（=采集间隔）、1 小时与 12 小时按 1 分钟、1 天与 1 周按 3 分钟、
#: 30 天按 1 小时。后端在桶内求均值后下发，横轴刻度单位随之变成秒 / 分钟 / 小时。
SERIES_BUCKETS = {"realtime": 3, "1h": 60, "12h": 60, "1d": 180, "1w": 180, "30d": 3600}

#: 连续型性能指标：曲线强制用平滑（smooth）面积折线图展示
CONTINUOUS_METRICS = frozenset([
    "cpu_percent", "cpu_mhz", "mem_used_mib", "mem_mib", "mem_bandwidth_mbps",
    "disk_read_mbps", "disk_write_mbps", "disk_util_percent",
    "io_mbps", "iops", "net_mbps", "net_rx_mbps", "net_tx_mbps",
    "pps", "http_rps", "unit_rate",
    # 资源占用归因（模拟负载 / 其他程序）
    "cpu_load_percent", "cpu_other_percent", "mem_load_mib", "mem_other_mib",
    "io_load_mbps", "io_other_mbps", "net_load_mbps", "net_other_mbps",
])


# 聚合桶宽的候选阶梯：取“不小于目标值的最小一档”，保证桶宽是整齐数值、
# 且尽量能被汇总层级（60 / 180 / 3600 秒）整除——否则像 869 秒这样的桶宽
# 谁都不能整除，查询只能退回原始表（6 天窗口要 3 秒以上）。
_BUCKET_LADDER = (1, 2, 3, 5, 10, 15, 30, 60, 120, 180, 300, 600, 900, 1800, 3600,
                  7200, 10800, 21600)


def _snap_bucket(value):
    value = max(1, int(value))
    for step in _BUCKET_LADDER:
        if step >= value:
            return step
    return int(math.ceil(value / 3600.0) * 3600)


def _fixed_bucket(window_sec):
    """按窗口长度取固定聚合粒度（未登记的自定义窗口按“点数≈600”推算）。"""
    window = int(window_sec or 0)
    for key, sec in SERIES_WINDOWS.items():
        if int(sec) == window:
            return SERIES_BUCKETS[key]
    return _snap_bucket(round(window / 600.0))


def _bucket_for(window_sec, span, max_points=600):
    """窗口粒度优先；窗口内实际数据跨度很短时细化，避免曲线只剩一两个点。

    - 数据跨度覆盖了多个粒度桶（span ≥ 固定桶宽 × 8）：按固定桶宽聚合，
      即“1 小时按分钟、1 天按 5 分钟、1 周按小时”；
    - 数据跨度很短（例如刚跑 2 分钟却选了 1 天）：把桶宽细化到秒级，
      保证点数不超过 ``max_points``，曲线不会退化成几个折点。
    """
    fixed = _fixed_bucket(window_sec)
    span = float(span or window_sec or 1)
    if span >= fixed * 8:
        return max(1, fixed)
    fine = _snap_bucket(round(span / max(1, int(max_points))))
    return max(1, min(fixed, fine))


def axis_unit(bucket_sec):
    """横坐标刻度单位：按聚合桶宽给出秒 / 分钟 / 小时。"""
    bucket = int(bucket_sec or 1)
    if bucket < 60:
        return "秒"
    if bucket < 3600:
        return "分钟"
    return "小时"


def series_end(store, run_id, default=None):
    """曲线窗口的右端：运行中的任务取当前时刻，已结束的任务取它自己的结束时刻。

    这是 1.9.18 现场问题的根因之一：页面选了一个早已停止的历史实例，服务端却按
    “当前时刻”取最近 5 分钟/1 小时，整段数据都落在窗口之外，曲线自然一片空白，
    用户看到的就是“点了没反应”。
    """
    run = store.get_run(run_id) or {}
    status = str(run.get("status") or "")
    if status in ("running", "paused", "scheduled"):
        return float(default if default is not None else time.time())
    end = _first_ts(run, "end_unix", "stop_unix", "end_ts")
    if end:
        return float(end)
    try:
        last = store.unit_last_ts(run_id)
    except AttributeError:
        last = None
    return float(last if last is not None else (default if default is not None else time.time()))


def series(store, run_id, metric, task_id=None, max_points=600, window_sec=None, end_ts=None):
    """返回图表序列。

    - 给定 ``window_sec``（5 分钟 / 1 小时 / 1 天 / 1 周）时，取以 ``end_ts`` 结尾、
      长度恰为一个粒度的窗口（``end_ts`` 缺省为当前时间，即"最新一个周期"）；
      桶宽按粒度固定（见 ``SERIES_BUCKETS``）：实时 1 秒、1 小时 1 分钟、
      1 天 5 分钟、1 周 1 小时，桶内取均值后再下发；返回窗口起止
      （start_ts / end_ts）供前端画固定跨度的时间轴，前端据此用滑块按"一个周期"往前翻；
    - 未给定时沿用等距抽稀（兼容旧调用）。
    """
    if window_sec:
        end = float(end_ts) if end_ts else series_end(store, run_id)
        start = end - float(window_sec)
        # 桶宽先按窗口粒度取固定值；数据跨度很短（例如刚跑了 2 分钟却选了 1 天）
        # 时再细化，避免曲线被压成一两个点。
        span = float(window_sec)
        try:
            t0, t1 = store.sample_range(run_id, metric, task_id, start, end)
        except AttributeError:                     # 兼容自定义 store 实现
            t0, t1 = None, None
        if t0 is not None and t1 is not None and t1 > t0:
            span = min(span, (float(t1) - float(t0)) + 1.0)
        bucket = _bucket_for(window_sec, span, max_points)
        try:
            buckets = store.aggregate_samples(run_id, metric, task_id, start, end, bucket)
        except AttributeError:                     # 兼容自定义 store 实现
            buckets = []
        # 该运行在库里的最早数据时间：前端用来判断还能往前翻多少个周期
        earliest = None
        try:
            earliest, _latest = store.sample_range(run_id, metric, task_id)
        except AttributeError:
            pass
        points = [{
            "ts": b["ts"],
            "ts_unix": b["ts_unix"],
            "target": b["target"],
            "actual": b["actual"],
            "count": b["count"],
        } for b in buckets]
        return {
            "metric": metric,
            "label": METRIC_LABELS.get(metric, metric),
            "unit": _unit_of(metric),
            "window_sec": int(window_sec),
            "span_sec": int(round(span)),
            "bucket_sec": bucket,
            "axis_unit": axis_unit(bucket),
            "continuous": metric in CONTINUOUS_METRICS,
            "start_ts": start,
            "end_ts": end,
            "earliest_ts": earliest,
            "points": points,
        }
    rows = store.query_samples(run_id, task_id, metric, limit=500000)
    if not rows:
        return {"metric": metric, "points": [], "label": METRIC_LABELS.get(metric, metric),
                "continuous": metric in CONTINUOUS_METRICS}
    step = max(1, int(len(rows) / max_points))
    points = []
    for idx in range(0, len(rows), step):
        row = rows[idx]
        points.append({
            "ts": row["ts"],
            "ts_unix": row["ts_unix"],
            "target": row["target_value"],
            "actual": row["actual_value"],
        })
    return {
        "metric": metric,
        "label": METRIC_LABELS.get(metric, metric),
        "unit": _unit_of(metric),
        "continuous": metric in CONTINUOUS_METRICS,
        "points": points,
    }


def _unit_of(metric):
    return {
        "cpu_percent": "%", "mem_used_mib": "MiB", "mem_mib": "MiB",
        "mem_bandwidth_mbps": "Mbps", "iops": "IOPS", "io_mbps": "Mbps",
        "net_mbps": "Mbps", "pps": "pps", "disk_read_mbps": "Mbps",
        "disk_write_mbps": "Mbps", "net_rx_mbps": "Mbps", "net_tx_mbps": "Mbps",
        "unit_rate": "个/秒", "unit_avg_us": "us", "success_rate": "%",
        "latency_avg_ms": "ms", "latency_p50_ms": "ms", "latency_p90_ms": "ms",
        "latency_p99_ms": "ms", "latency_max_ms": "ms", "inflight": "个",
        "dropped": "个", "timeout": "个", "error_rate": "%", "http_rps": "req/s",
        "cpu_mhz": "MHz", "cpu_load_percent": "%", "cpu_other_percent": "%",
        "mem_load_mib": "MiB", "mem_other_mib": "MiB",
        "io_load_mbps": "MB/s", "io_other_mbps": "MB/s",
        "net_load_mbps": "Mbps", "net_other_mbps": "Mbps",
    }.get(metric, "")


def run_overview(store, run_id):
    """报告用总览：场景、时间、各任务目标与实际、达标情况。"""
    run = store.get_run(run_id)
    if not run:
        return None
    cfg = run.get("config") or {}
    tasks = store.get_tasks(run_id)
    # 业务单元总数优先取各任务停止时写入的实测值（引擎自己累计，O(1)）；
    # 旧版没有这个字段时才回退到 work_units 的全表统计——千万行的 COUNT/AVG
    # 要几分钟，报告因此“点了半天没动静”。
    units = 0
    for task in tasks:
        try:
            units += int((task.get("actual") or {}).get("units_total") or 0)
        except (TypeError, ValueError):
            pass
    first_ts = _first_ts(run, "start_unix", "start_ts")
    last_ts = _first_ts(run, "end_unix", "stop_unix", "end_ts")
    if units <= 0 or first_ts is None:
        usage = store.work_unit_summary(run_id)
        units = int(usage.get("cnt") or 0) or units
        first_ts = first_ts or usage.get("first_ts")
        last_ts = last_ts or usage.get("last_ts")
    overview = {
        "run_id": run_id,
        "scenario_id": run["scenario_id"],
        "name": cfg.get("name") or run["scenario_id"],
        "host_id": run["host_id"],
        "status": run["status"],
        "start_ts": run["start_ts"] or (to_iso(first_ts) if first_ts else None),
        "end_ts": run["end_ts"] or (to_iso(last_ts) if last_ts else None),
        "duration_sec": round((last_ts - first_ts), 1) if first_ts and last_ts else None,
        "config_hash": run["config_hash"],
        "schedule": cfg.get("schedule") or {},
        "timezone": cfg.get("timezone") or "",
        "units_total": int(units or 0),
        "tasks": [],
    }
    for task in tasks:
        actual = task.get("actual") or {}
        target = task.get("target") or {}
        overview["tasks"].append({
            "task_id": task["task_id"],
            "load_type": task["load_type"],
            "status": task["status"],
            "target": target,
            "actual": actual,
            "stable": bool(task.get("stable")),
            "error_code": task.get("error_code"),
            "message": task.get("message"),
            "primary_metric": actual.get("primary_metric"),
            "target_value": actual.get("primary_target"),
            "actual_value": actual.get("primary_actual"),
        })
    return overview


def compare_table(store, run_id, segment_ids=None):
    """按 run 的对比段生成对比表；segment_ids 为空时使用全部段。"""
    segments = store.list_segments(run_id)
    if segment_ids:
        segments = [s for s in segments if s["id"] in segment_ids]
    rows = []
    for seg in segments:
        stats = segment_stats(store, run_id, seg.get("task_id"), seg["start_unix"], seg["end_unix"],
                              with_resources=True)
        stats["name"] = seg["name"]
        stats["segment_id"] = seg["id"]
        rows.append(stats)
    return rows


#: 概览/运行实例页可选的统计时间段（键 → 秒数、中文名）
HISTORY_RANGES = (
    {"key": "1h", "sec": 3600, "label": "近 1 小时"},
    {"key": "12h", "sec": 43200, "label": "近 12 小时"},
    {"key": "24h", "sec": 86400, "label": "近 24 小时"},
    {"key": "1w", "sec": 604800, "label": "近 1 周"},
    {"key": "1m", "sec": 2592000, "label": "近 30 天"},
)
_RANGE_BY_KEY = dict((item["key"], item) for item in HISTORY_RANGES)

LOAD_TYPE_ORDER = ("compute", "memory", "io", "network")
LOAD_TYPE_NAMES = {"compute": "计算", "memory": "内存", "io": "IO（磁盘）", "network": "网络"}
SYSTEM_METRICS = ("cpu_percent", "cpu_mhz", "mem_used_mib", "disk_read_mbps", "disk_write_mbps",
                  "disk_util_percent", "net_rx_mbps", "net_tx_mbps",
                  "cpu_load_percent", "cpu_other_percent", "mem_load_mib", "mem_other_mib",
                  "io_load_mbps", "io_other_mbps", "net_load_mbps", "net_other_mbps")


def range_meta(key):
    return _RANGE_BY_KEY.get(str(key or "").lower()) or _RANGE_BY_KEY["1h"]


def history_stats(store, range_key="1h", now=None, start_ts=None, end_ts=None):
    """按时间段统计各类型业务单元的平均完成耗时、吞吐与资源占用均值。

    数据来自 ``stat_buckets`` 汇总表（运行时每 5 分钟一桶累加），
    因此“近 1 小时”到“近 30 天”的查询都是区间求和，不会扫描原始采样表。
    """
    custom = str(range_key or "").lower() == "custom"
    if custom and start_ts is not None and end_ts is not None:
        # 自定义时段：起止时间由前端传入（datetime-local，精确到分钟），
        # 这里再向下 / 向上取整到整分钟，保证边界对齐、避免半分钟误差
        end_ts = float(end_ts)
        start_ts = float(start_ts)
        start_ts = math.floor(start_ts / 60.0) * 60.0
        end_ts = math.ceil(end_ts / 60.0) * 60.0
        meta = {"key": "custom", "label": "自定义时段",
                "sec": max(60, int(round(end_ts - start_ts)))}
    else:
        meta = range_meta(range_key)
        end_ts = float(now if now is not None else time.time())
        start_ts = end_ts - float(meta["sec"])
    raw = store.stat_average(start_ts, end_ts)
    coverage = store.stat_coverage(start_ts, end_ts)

    def _pick(metric, keys):
        bucket = raw.get(metric) or {}
        out = {}
        for key in keys:
            item = bucket.get(key)
            if item:
                out[key] = round(float(item["avg"]), 4)
        return out

    unit_avg_us = _pick("unit_avg_us", LOAD_TYPE_ORDER)
    unit_rate = _pick("unit_rate", LOAD_TYPE_ORDER)
    latency = _pick("latency_avg_ms", LOAD_TYPE_ORDER)
    # 系统资源指标以 key="system" 存放在各自的 metric 下
    system = {}
    for name in SYSTEM_METRICS:
        item = (raw.get(name) or {}).get("system")
        if item:
            system[name] = round(float(item["avg"]), 4)

    types = []
    for lt in LOAD_TYPE_ORDER:
        avg_us = unit_avg_us.get(lt)
        types.append({
            "type": lt,
            "label": LOAD_TYPE_NAMES[lt],
            "avg_unit_us": avg_us,
            "avg_unit_sec": round(avg_us / 1e6, 4) if avg_us is not None else None,
            "unit_rate": unit_rate.get(lt),
            "latency_avg_ms": latency.get(lt),
        })
    total = dict(raw.get("unit_avg_us") or {})
    samples = sum(int(v.get("count") or 0) for v in total.values())
    return {
        "range": meta["key"],
        "label": meta["label"],
        "start_ts": start_ts,
        "end_ts": end_ts,
        "bucket_sec": getattr(store, "STAT_BUCKET_SEC", 300),
        "coverage_sec": coverage,
        # 汇总桶写入失败时给出原因（正常为 None），页面据此提示而非只显示“暂无汇总”
        "stat_error": getattr(store, "stat_write_error", None),
        "samples": samples,
        "types": types,
        "system": system,
        "ranges": [dict(item) for item in HISTORY_RANGES],
    }


#: 实时曲线的资源“使用强度”曲线（纵坐标统一为 %）
#: scope=all 为全机口径（CPU / 内存 / 磁盘 / 网络四条）；
#: scope=load 只统计“本测试软件模拟负载”占用，scope=other 只统计“其他程序”占用，
#: 三组共用同一套百分比口径，便于直接对比“负载用掉的”与“被别的程序吃掉的”。
UTIL_SERIES = (
    {"key": "cpu", "label": "CPU 利用率", "scope": "all",
     "metrics": ("cpu_percent", "cpu_load_percent", "cpu_other_percent")},
    {"key": "memory", "label": "内存占用率", "scope": "all",
     "metrics": ("mem_used_mib", "mem_load_mib", "mem_other_mib")},
    {"key": "disk", "label": "磁盘使用强度", "scope": "all",
     "metrics": ("disk_util_percent", "disk_read_mbps", "disk_write_mbps",
                 "io_load_mbps", "io_other_mbps")},
    {"key": "network", "label": "网络使用强度", "scope": "all",
     "metrics": ("net_rx_mbps", "net_tx_mbps", "net_load_mbps", "net_other_mbps")},
    {"key": "cpu_load", "label": "模拟负载 CPU 占用", "scope": "load",
     "metrics": ("cpu_load_percent",)},
    {"key": "memory_load", "label": "模拟负载内存占用", "scope": "load",
     "metrics": ("mem_load_mib",)},
    {"key": "disk_load", "label": "模拟负载磁盘占用", "scope": "load",
     "metrics": ("io_load_mbps", "disk_util_percent", "disk_read_mbps", "disk_write_mbps")},
    {"key": "network_load", "label": "模拟负载网络占用", "scope": "load",
     "metrics": ("net_load_mbps",)},
    {"key": "cpu_other", "label": "其他程序 CPU 占用", "scope": "other",
     "metrics": ("cpu_other_percent",)},
    {"key": "memory_other", "label": "其他程序内存占用", "scope": "other",
     "metrics": ("mem_other_mib",)},
    {"key": "disk_other", "label": "其他程序磁盘占用", "scope": "other",
     "metrics": ("io_other_mbps", "disk_util_percent", "disk_read_mbps", "disk_write_mbps")},
    {"key": "network_other", "label": "其他程序网络占用", "scope": "other",
     "metrics": ("net_other_mbps", "net_rx_mbps", "net_tx_mbps")},
)

#: 实时曲线“只看某一类占用”的过滤口径：all=全部 / load=仅模拟负载 / other=仅其他程序
UTIL_SCOPES = (("all", "全部资源（同图对比）"),
               ("load", "仅模拟负载占用"),
               ("other", "仅其他程序占用"))


def _clamp_pct(value):
    return max(0.0, min(100.0, float(value)))


def _share(base_total, part, whole):
    """按“部分 / 合计”把全机指标拆成该部分的份额；合计不可用时返回 None。"""
    if part is None:
        return None
    try:
        part = float(part)
    except (TypeError, ValueError):
        return None
    try:
        base_total = float(base_total)
        whole = float(whole)
    except (TypeError, ValueError):
        return None
    if whole <= 0 or base_total <= 0:
        return None
    return base_total * max(0.0, min(1.0, part / whole))


def _util_percent(key, values, totals):
    """把某项资源指标换算成“使用强度（%）”，并支持按归属拆分。

    ``*_load`` 为“本测试软件模拟负载”占用，``*_other`` 为“其他程序”占用；
    两者的口径与全机口径一致（同一分母），因此 load + other ≈ 全机值。
    """
    if key in ("cpu", "cpu_load", "cpu_other"):
        field = {"cpu": "cpu_percent", "cpu_load": "cpu_load_percent",
                 "cpu_other": "cpu_other_percent"}[key]
        value = values.get(field)
        return None if value is None else _clamp_pct(value)

    if key in ("memory", "memory_load", "memory_other"):
        field = {"memory": "mem_used_mib", "memory_load": "mem_load_mib",
                 "memory_other": "mem_other_mib"}[key]
        used = values.get(field)
        total = totals.get("mem_total_mib")
        if used is None or not total:
            return None
        return _clamp_pct(float(used) / float(total) * 100.0)

    if key in ("disk", "disk_load", "disk_other"):
        util = values.get("disk_util_percent")
        total_mb = (values.get("disk_read_mbps") or 0.0) + (values.get("disk_write_mbps") or 0.0)
        if total_mb <= 0:
            # 没有全机读写速率（部分机型采集不到）时，用“模拟负载 + 其他程序”兜底，
            # 否则全机值会算成 0%，而图上分项却有几十个百分点，看上去自相矛盾
            total_mb = (values.get("io_load_mbps") or 0.0) + (values.get("io_other_mbps") or 0.0)
        if key == "disk":
            if util is not None:
                return _clamp_pct(util)
            cap = totals.get("io_cap_mbps") or 0
            return _clamp_pct(total_mb / float(cap) * 100.0) if cap else None
        part = values.get("io_load_mbps" if key == "disk_load" else "io_other_mbps")
        if util is not None:
            # 把“磁盘繁忙时间”按各自读写量占比分摊，三项可相加对得上全机值
            share = _share(util, part, total_mb)
            if share is not None:
                return _clamp_pct(share)
            return 0.0 if part is not None and total_mb <= 0 else None
        cap = totals.get("io_cap_mbps") or 0
        return _clamp_pct(float(part) / float(cap) * 100.0) if (cap and part is not None) else None

    if key in ("network", "network_load", "network_other"):
        cap = totals.get("net_cap_mbps") or 0
        if not cap:
            return None
        rx = values.get("net_rx_mbps")
        tx = values.get("net_tx_mbps")
        if key == "network":
            if rx is None and tx is None:
                # 全机收发速率缺失时同样用分项兜底，保证“模拟负载 + 其他程序 = 全机”
                part_load = values.get("net_load_mbps")
                part_other = values.get("net_other_mbps")
                if part_load is None and part_other is None:
                    return None
                rx = (part_load or 0.0) + (part_other or 0.0)
                tx = 0.0
            return _clamp_pct(((rx or 0.0) + (tx or 0.0)) / float(cap) * 100.0)
        field = "net_load_mbps" if key == "network_load" else "net_other_mbps"
        part = values.get(field)
        if part is None and key == "network_other" and (rx is not None or tx is not None):
            part = max(0.0, (rx or 0.0) + (tx or 0.0) - (values.get("net_load_mbps") or 0.0))
        if part is None:
            return None
        return _clamp_pct(float(part) / float(cap) * 100.0)
    return None


def measured_unit_seconds(store, hours=24, now=None):
    """最近若干小时内各类业务单元的实测平均完成耗时（秒）。

    用于把“建议加载速度”校准到本机的真实能力：同一台机器在不同负载、不同
    超线程状态下完成一个业务单元的时间差别很大，用实测值折算容量才不会把
    建议值算得过于乐观（否则一按建议值加载 CPU 就接近 100%）。
    """
    now = float(now if now is not None else time.time())
    start = now - max(1, int(hours)) * 3600
    try:
        avg = store.stat_average(start, now, ("unit_avg_us",))
    except Exception:                                       # noqa: BLE001
        return {}
    out = {}
    for key, item in (avg.get("unit_avg_us") or {}).items():
        try:
            sec = float(item.get("avg") or 0) / 1e6
        except (TypeError, ValueError):
            continue
        if sec > 0:
            out[key] = round(sec, 5)
    return out


def utilization_series(store, run_id, window_sec=3600, end_ts=None, max_points=240, totals=None,
                       start_ts=None):
    """实时曲线数据：各资源“使用强度（%）”的时间序列。

    纵坐标统一为百分比，四条曲线分别是 CPU 利用率、内存占用率、磁盘使用强度、
    网络使用强度（吞吐 / 网卡带宽），便于直观看出“各类资源被用到了多少”。

    ``start_ts`` 给定时按 [start_ts, end_ts] 取数（报告分时段用），
    否则按 ``end_ts - window_sec`` 回推；这样报告里“第 N 段”的曲线起止与表格完全一致。
    """
    from .profile import DEFAULT_IO_CAP_MBPS, net_capacity_mbps

    end = float(end_ts) if end_ts else series_end(store, run_id)
    if start_ts is not None:
        start = float(start_ts)
        window = max(60, int(round(end - start)) or 60)
    else:
        window = max(60, int(window_sec or 3600))
        start = end - window
    totals = dict(totals or {})
    if not totals.get("mem_total_mib"):
        try:
            from .collector import total_memory_mib

            totals["mem_total_mib"] = total_memory_mib()
        except Exception:                                   # noqa: BLE001
            totals["mem_total_mib"] = 0
    if not totals.get("net_cap_mbps"):
        totals["net_cap_mbps"] = net_capacity_mbps()
    if not totals.get("io_cap_mbps"):
        totals["io_cap_mbps"] = DEFAULT_IO_CAP_MBPS

    # 桶宽按窗口粒度固定（实时 1 秒 / 1 小时 1 分钟 / 1 天 5 分钟 / 1 周 1 小时），
    # 数据跨度很短时再细化，短时间运行不会被压成一两个点
    span = float(window)
    try:
        t0, t1 = store.sample_range(run_id, "cpu_percent", None, start, end)
    except AttributeError:
        t0 = t1 = None
    if t0 is not None and t1 is not None and t1 > t0:
        span = min(span, (float(t1) - float(t0)) + 1.0)
    bucket = _bucket_for(window, span, max_points)

    # 一条 SQL 取全部指标：旧实现每个指标查一次，1 周窗口要扫十六遍原始采样，
    # 单次请求 10~20 秒，页面表现为“点了不动”。
    wanted = []
    for spec in UTIL_SERIES:
        for metric in spec["metrics"]:
            if metric not in wanted:
                wanted.append(metric)
    try:
        packed = store.aggregate_many(run_id, wanted, None, start, end, bucket)
    except AttributeError:                      # 兼容自定义 store 实现
        packed = {}
        for metric in wanted:
            packed[metric] = store.aggregate_samples(run_id, metric, None, start, end, bucket)
    raw = {}
    for metric, items in packed.items():
        for item in items:
            raw.setdefault(item["ts_unix"], {})[metric] = item["actual"]

    series = []
    for spec in UTIL_SERIES:
        points = []
        for ts in sorted(raw):
            pct = _util_percent(spec["key"], raw[ts], totals)
            if pct is None:
                continue
            points.append({"ts_unix": ts, "value": round(pct, 2)})
        series.append({
            "key": spec["key"],
            "label": spec["label"],
            "scope": spec.get("scope") or "all",
            "unit": "%",
            "points": points,
            "latest": points[-1]["value"] if points else None,
            "avg": round(sum(p["value"] for p in points) / len(points), 2) if points else None,
            "max": round(max(p["value"] for p in points), 2) if points else None,
        })
    earliest = None
    try:
        earliest, _latest = store.sample_range(run_id, "cpu_percent", None)
    except AttributeError:
        pass
    return {
        "run_id": run_id,
        "window_sec": window,
        "span_sec": int(round(span)),
        "bucket_sec": bucket,
        "axis_unit": axis_unit(bucket),
        "continuous": True,
        "start_ts": start,
        "end_ts": end,
        "earliest_ts": earliest,
        "totals": {"mem_total_mib": totals.get("mem_total_mib"),
                   "net_cap_mbps": totals.get("net_cap_mbps"),
                   "io_cap_mbps": totals.get("io_cap_mbps")},
        "scopes": [{"key": key, "label": label} for key, label in UTIL_SCOPES],
        "series": series,
    }


# ---------------------------------------------------------------- 报告：分时段
#: 报告“单位时间”口径：1 小时 / 12 小时 / 24 小时 / 1 周
PERIOD_UNITS = (("1h", "1 小时", 3600),
                ("12h", "12 小时", 12 * 3600),
                ("24h", "24 小时", 24 * 3600),
                ("1w", "1 周", 7 * 86400))
PERIOD_UNIT_BY_KEY = dict((key, sec) for key, _label, sec in PERIOD_UNITS)


def period_units():
    """供前端下拉框使用：[{key,label,sec}]。"""
    return [{"key": key, "label": label, "sec": sec} for key, label, sec in PERIOD_UNITS]


def report_segments(start, end, unit_sec, max_segments=24):
    """把统计区间按“单位时长”切成报告用的时段。

    段边界从区间起点（本次测试任务的实际开始时刻）起顺序切分，不按整点对齐——
    整点对齐会把首段截短，报告里的“第 1 段”与页面上看到的运行开始时刻就对不上。

    段数超过 ``max_segments`` 时按整倍数合并（1→2→3→4→6→8→12→24），
    合并后每段仍标注真实起止时刻，避免一周数据拆成 168 段把报告撑到几百页。
    """
    start = float(start)
    end = float(end if end is not None else start)
    unit = float(unit_sec or 3600)
    if end <= start:
        end = start + unit
    total = max(1, int(math.ceil((end - start) / unit - 1e-9)))
    limit = max(1, int(max_segments or 24))
    factor = 1
    for candidate in (1, 2, 3, 4, 6, 8, 12, 24, 48, 96, 168):
        factor = candidate
        if int(math.ceil(total / float(candidate) - 1e-9)) <= limit:
            break
    step = unit * factor
    segments = []
    idx = 0
    cursor = start
    while cursor < end - 1e-6 and idx < 100000:
        nxt = min(end, cursor + step)
        segments.append({
            "index": idx + 1,
            "start_unix": cursor,
            "end_unix": nxt,
            "span_sec": nxt - cursor,
            "units": factor,
        })
        idx += 1
        cursor = nxt
    return {
        "start_unix": start,
        "end_unix": end,
        "unit_sec": unit,
        "step_sec": step,
        "factor": factor,
        "count": len(segments),
        "segments": segments,
    }


def _run_window(store, run_id, start=None, end=None):
    """确定统计区间：缺省取运行自身的起止时间，再缺省取采样范围。"""
    row = {}
    try:
        row = store.get_run(run_id) or {}
    except Exception:                                       # noqa: BLE001
        row = {}
    if start is None:
        start = _as_ts(row.get("start_ts"))
    if end is None:
        end = _as_ts(row.get("end_ts"))
    if start is None or end is None:
        try:
            t0, t1 = store.sample_range(run_id, "cpu_percent", None)
        except Exception:                                   # noqa: BLE001
            t0 = t1 = None
        start = start if start is not None else t0
        end = end if end is not None else t1
    now = time.time()
    if start is None:
        start = now - 3600.0
    if end is None or end <= start:
        end = now if now > start else float(start) + 60.0
    return float(start), float(end)


def periodic_stats(store, run_id, unit="1h", start=None, end=None):
    """按“单位时长”切段统计本次测试的业务表现。

    段边界从运行开始时刻起顺序切分（第 1 段 = 开始后第一个单位时间），每段给出：
    业务单元数、平均完成耗时、实时吞吐（单元数 ÷ 单位时长）、该段生效的加载速度
    （由场景调度在段内任取一点求得的 unit_rates，取不到时回退任务基准速率），
    以及该段 CPU 平均运行主频。
    """
    from .schedule import Schedule

    unit_key = str(unit or "1h").lower()
    unit_sec = PERIOD_UNIT_BY_KEY.get(unit_key)
    if not unit_sec:
        unit_sec = 3600
    start, end = _run_window(store, run_id, start, end)
    span = max(1.0, end - start)
    slots = max(1, int(math.ceil(span / float(unit_sec))))

    row = store.get_run(run_id) or {}
    cfg = row.get("config") or {}
    try:
        sched = Schedule(cfg.get("schedule") or {}, cfg.get("timezone") or "")
    except Exception:                                       # noqa: BLE001
        sched = None
    base_rates = {}
    type_of = {}
    for task in cfg.get("tasks") or []:
        rate = (task.get("target") or {}).get("unit_rate")
        if rate is not None:
            base_rates[task.get("type")] = float(rate)
    try:
        for t in store.get_tasks(run_id) or []:
            type_of[t["task_id"]] = t.get("load_type")
    except Exception:                                       # noqa: BLE001
        type_of = {}

    def rates_at(ts):
        if sched is not None:
            try:
                state = sched.state_at(ts)
                rates = dict(getattr(state, "unit_rates", None) or {})
                if rates:
                    return rates
            except Exception:                               # noqa: BLE001
                pass
        return dict(base_rates)

    # 业务单元：按 (任务, 段序号) 汇总
    units = {}
    try:
        for r in store._query(                          # noqa: SLF001 - 内部聚合查询
                "SELECT task_id, CAST((start_unix - ?) / ? AS INTEGER) AS b,"
                " COUNT(*) AS n, AVG(duration_us) AS avg_us,"
                " SUM(CASE WHEN success=1 THEN 1 ELSE 0 END) AS ok"
                " FROM work_units WHERE run_id=? AND start_unix>=? AND start_unix<?"
                " GROUP BY task_id, b",
                (start, float(unit_sec), run_id, start, end)):
            idx = int(r["b"] or 0)
            units[(idx, r["task_id"])] = {
                "count": int(r["n"] or 0),
                "avg_us": float(r["avg_us"]) if r["avg_us"] is not None else None,
                "success": int(r["ok"] or 0),
            }
    except Exception:                                       # noqa: BLE001
        units = {}

    # 实测吞吐（samples.unit_rate 的实测值）与 CPU 平均主频
    measured = {}
    try:
        for r in store._query(                          # noqa: SLF001
                "SELECT task_id, CAST((ts_unix - ?) / ? AS INTEGER) AS b, AVG(actual_value) AS v"
                " FROM samples WHERE run_id=? AND metric='unit_rate' AND ts_unix>=? AND ts_unix<?"
                " GROUP BY task_id, b",
                (start, float(unit_sec), run_id, start, end)):
            measured[(int(r["b"] or 0), r["task_id"])] = float(r["v"] or 0.0)
    except Exception:                                       # noqa: BLE001
        measured = {}
    cpu_by_slot = {}
    try:
        for r in store._query(                          # noqa: SLF001
                "SELECT CAST((ts_unix - ?) / ? AS INTEGER) AS b, AVG(actual_value) AS v"
                " FROM samples WHERE run_id=? AND metric='cpu_mhz' AND ts_unix>=? AND ts_unix<?"
                " GROUP BY b",
                (start, float(unit_sec), run_id, start, end)):
            cpu_by_slot[int(r["b"] or 0)] = float(r["v"] or 0.0)
    except Exception:                                       # noqa: BLE001
        cpu_by_slot = {}

    periods = []
    for idx in range(slots):
        p_start = start + idx * unit_sec
        p_end = min(end, p_start + unit_sec)
        if p_end <= p_start:
            break
        rates = rates_at(p_start + min(1.0, (p_end - p_start) / 2.0))
        tasks = {}
        for (slot, task_id), info in units.items():
            if slot != idx:
                continue
            count = info["count"]
            tasks[task_id] = {
                "task_id": task_id,
                "load_type": type_of.get(task_id) or "",
                "count": count,
                "avg_us": info["avg_us"],
                "throughput": round(count / float(unit_sec), 3),
                "measured_rate": round(measured.get((idx, task_id), 0.0), 3),
                "rate": rates.get(type_of.get(task_id) or "", None),
                "success_rate": round(100.0 * info["success"] / count, 2) if count else None,
            }
        periods.append({
            "index": idx + 1,
            "start_unix": p_start,
            "end_unix": p_end,
            "start_ts": to_iso(p_start),
            "end_ts": to_iso(p_end),
            "cpu_mhz": round(cpu_by_slot[idx], 1) if cpu_by_slot.get(idx) else None,
            "rates": rates,
            "tasks": tasks,
        })
    return {
        "run_id": run_id,
        "unit": unit_key,
        "unit_sec": unit_sec,
        "start_unix": start,
        "end_unix": end,
        "periods": periods,
        "task_ids": sorted(set(type_of.keys()) | set(t for _s, t in units.keys())),
        "types": type_of,
    }


def _decode_freq_rows(store, run_id, start=None, end=None):
    """解码 ``cpu_freq`` 表：返回 [{"ts_unix", "cores": [MHz|None], "nominal", "source"}]。"""
    import struct
    import zlib

    try:
        rows = store.query_freq_samples(run_id, start, end, limit=200000)
    except Exception:                                       # noqa: BLE001
        rows = []
    decoded = []
    for row in rows:
        try:
            data = zlib.decompress(row["data"])
        except Exception:                                   # noqa: BLE001
            continue
        cores = int(row["cores"] or 0)
        if cores <= 0 or len(data) < cores * 2:
            continue
        values = list(struct.unpack("<%dH" % cores, data[:cores * 2]))
        values = [None if v == 0 else float(v) for v in values]
        decoded.append({"ts_unix": float(row["ts_unix"]), "cores": values,
                        "nominal": row.get("nominal"), "source": row.get("source")})
    return decoded


def _pct(values, q):
    """分位值（线性插值），values 需已排序。"""
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    pos = (len(values) - 1) * float(q)
    lo = int(math.floor(pos))
    hi = min(len(values) - 1, lo + 1)
    frac = pos - lo
    return float(values[lo]) * (1 - frac) + float(values[hi]) * frac


def _pearson(xs, ys):
    """皮尔逊相关系数；样本不足或方差为 0 时返回 None。"""
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def freq_stats(store, run_id, start=None, end=None):
    """设备 CPU 运行主频的变化情况统计分析。

    统计对象是 5 秒一条的逐核主频序列：整体均值 / 最低 / 最高 / 标准差 / 分位值、
    逐核均值与波动、标称主频与达标率（≥95% 标称视为跑满）、降频时长占比等。
    """
    decoded = _decode_freq_rows(store, run_id, start, end)
    empty = {
        "run_id": run_id, "sample_count": 0, "core_count": 0, "nominal": None,
        "avg": None, "min": None, "max": None, "std": None, "p5": None, "p50": None,
        "p95": None, "span_sec": 0, "interval_sec": None, "cores": [],
        "full_speed_ratio": None, "low_speed_ratio": None, "trend": None, "points": [],
    }
    if not decoded:
        return empty

    nominal = None
    for item in decoded:
        if item.get("nominal"):
            nominal = float(item["nominal"])
            break
    core_count = max(len(d["cores"]) for d in decoded)
    # 逐核汇总
    per_core_values = [[] for _ in range(core_count)]
    flat = []
    points = []
    for item in decoded:
        known = [v for v in item["cores"] if v is not None]
        if not known:
            continue
        avg = sum(known) / len(known)
        flat.append(avg)
        points.append({"ts_unix": item["ts_unix"], "avg": round(avg, 1),
                       "min": round(min(known), 1), "max": round(max(known), 1)})
        for idx, value in enumerate(item["cores"]):
            if value is not None and idx < core_count:
                per_core_values[idx].append(value)
    if not flat:
        return empty
    flat_sorted = sorted(flat)
    mean = sum(flat) / float(len(flat))
    var = sum((v - mean) ** 2 for v in flat) / float(len(flat))
    span = decoded[-1]["ts_unix"] - decoded[0]["ts_unix"]
    cores = []
    for idx, values in enumerate(per_core_values):
        if not values:
            cores.append({"core": idx + 1, "avg": None, "min": None, "max": None})
            continue
        cores.append({
            "core": idx + 1,
            "avg": round(sum(values) / float(len(values)), 1),
            "min": round(min(values), 1),
            "max": round(max(values), 1),
        })
    full_ratio = low_ratio = None
    if nominal:
        full_ratio = round(100.0 * sum(1 for v in flat if v >= nominal * 0.95) / len(flat), 2)
        low_ratio = round(100.0 * sum(1 for v in flat if v < nominal * 0.80) / len(flat), 2)
    # 趋势：后 1/3 与 前 1/3 的均值差（主频是否随时间漂移，如热降频）
    trend = None
    if len(points) >= 6:
        third = max(1, len(points) // 3)
        head = sum(p["avg"] for p in points[:third]) / float(third)
        tail = sum(p["avg"] for p in points[-third:]) / float(third)
        trend = round(tail - head, 1)
    interval = round(span / float(max(1, len(decoded) - 1)), 1) if len(decoded) > 1 else None
    return {
        "run_id": run_id,
        "sample_count": len(decoded),
        "core_count": core_count,
        "nominal": nominal,
        "avg": round(mean, 1),
        "min": round(min(flat), 1),
        "max": round(max(flat), 1),
        "std": round(math.sqrt(var), 2),
        "p5": round(_pct(flat_sorted, 0.05), 1),
        "p50": round(_pct(flat_sorted, 0.50), 1),
        "p95": round(_pct(flat_sorted, 0.95), 1),
        "span_sec": int(round(span)),
        "interval_sec": interval,
        "cores": cores,
        "full_speed_ratio": full_ratio,
        "low_speed_ratio": low_ratio,
        "trend": trend,
        "points": points,
    }


def _corr_buckets(store, run_id, start, end, bucket_sec, task_id=None):
    """按桶对齐“业务单元平均完成耗时”与“CPU 平均主频”。

    返回 ``[{ts_unix, mhz, avg_ms}]``：耗时取自 samples 表的 ``unit_avg_us``
    （指定 task_id 时只看该任务，否则对各任务取均值），主频取自 ``cpu_mhz``。
    """
    bucket = max(10, int(bucket_sec))
    mhz = {}
    latency = {}
    try:
        for row in store._query(  # noqa: SLF001 - 内部聚合查询
                "SELECT CAST((ts_unix - ?) / ? AS INTEGER) AS b, AVG(actual_value) AS v"
                " FROM samples WHERE run_id=? AND metric='cpu_mhz' AND ts_unix>=? AND ts_unix<?"
                " AND actual_value>0 GROUP BY b",
                (start, float(bucket), run_id, start, end)):
            mhz[int(row["b"] or 0)] = float(row["v"] or 0.0)
    except Exception:                                       # noqa: BLE001
        mhz = {}
    sql = ("SELECT CAST((ts_unix - ?) / ? AS INTEGER) AS b, AVG(actual_value) AS v"
           " FROM samples WHERE run_id=? AND metric='unit_avg_us' AND ts_unix>=? AND ts_unix<?"
           " AND actual_value>0")
    params = [start, float(bucket), run_id, start, end]
    if task_id:
        sql += " AND task_id=?"
        params.append(task_id)
    sql += " GROUP BY b"
    try:
        for row in store._query(sql, tuple(params)):        # noqa: SLF001
            latency.setdefault(int(row["b"] or 0), []).append(float(row["v"] or 0.0))
    except Exception:                                       # noqa: BLE001
        latency = {}
    out = []
    for idx in sorted(set(mhz) & set(latency)):
        values = latency[idx]
        out.append({
            "ts_unix": start + idx * bucket,
            "mhz": round(mhz[idx], 1),
            "avg_ms": round(sum(values) / float(len(values)) / 1000.0, 3),
        })
    return out


def freq_latency_correlation(store, run_id, start=None, end=None, bucket_sec=60, task_id=None):
    """业务单元平均完成耗时与 CPU 运行主频的关联性分析。

    做法：按桶（默认 1 分钟）取“该桶内业务单元平均完成耗时”与“该桶 CPU 平均主频”，
    计算皮尔逊相关系数、线性回归斜率（每升高 100 MHz 耗时变化多少毫秒），
    并做主频分档表（低 / 中 / 高 / 满频四档的耗时均值），供报告给出结论。
    """
    start, end = _run_window(store, run_id, start, end)
    rows = _corr_buckets(store, run_id, start, end, bucket_sec, task_id)
    out = {
        "run_id": run_id, "task_id": task_id, "bucket_sec": bucket_sec,
        "count": len(rows), "pearson": None, "slope_ms_per_100mhz": None,
        "bands": [], "points": rows, "verdict": None, "mhz_range": [None, None],
        "ms_range": [None, None],
    }
    if len(rows) < 3:
        return out
    xs = [r["mhz"] for r in rows]
    ys = [r["avg_ms"] for r in rows]
    r = _pearson(xs, ys)
    if r is not None:
        out["pearson"] = round(r, 3)
        mx = sum(xs) / float(len(xs))
        my = sum(ys) / float(len(ys))
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx > 0:
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
            out["slope_ms_per_100mhz"] = round(slope * 100.0, 2)
        out["fit"] = {"intercept_ms": round(my - (out["slope_ms_per_100mhz"] or 0.0) / 100.0 * mx, 3),
                      "mean_mhz": round(mx, 1), "mean_ms": round(my, 3)}
    out["mhz_range"] = [round(min(xs), 1), round(max(xs), 1)]
    out["ms_range"] = [round(min(ys), 3), round(max(ys), 3)]

    # 主频分档：按主频排序后四等分（频段边界用实测值，避免虚拟化环境没有标称主频）
    order = sorted(range(len(rows)), key=lambda i: xs[i])
    bands = []
    labels = ("最低档", "次低档", "次高档", "最高档")
    size = max(1, int(math.ceil(len(order) / 4.0)))
    for band_idx in range(4):
        idxs = order[band_idx * size:(band_idx + 1) * size]
        if not idxs:
            continue
        band_x = [xs[i] for i in idxs]
        band_y = [ys[i] for i in idxs]
        bands.append({
            "label": labels[band_idx],
            "mhz_avg": round(sum(band_x) / float(len(band_x)), 1),
            "mhz_min": round(min(band_x), 1),
            "mhz_max": round(max(band_x), 1),
            "avg_ms": round(sum(band_y) / float(len(band_y)), 3),
            "count": len(idxs),
        })
    out["bands"] = bands

    if out["pearson"] is None:
        out["verdict"] = "主频或耗时数据在该时间段内几乎没有波动，无法计算相关性。"
    else:
        strength = ("强负相关" if r <= -0.6 else "中等负相关" if r <= -0.3 else
                    "弱负相关" if r < -0.1 else "基本无关" if r <= 0.1 else
                    "弱正相关" if r < 0.3 else "中等正相关" if r < 0.6 else "强正相关")
        if r <= -0.3:
            text = ("CPU 主频与业务单元平均完成耗时呈%s（r=%.2f）：主频升高时耗时下降，说明业务单元"
                    "受处理器计算能力约束，主频是影响该业务耗时的主要因素之一。" % (strength, r))
            if out["slope_ms_per_100mhz"] is not None:
                text += "主频每升高 100 MHz，平均完成耗时约变化 %.1f ms。" % out["slope_ms_per_100mhz"]
        elif r >= 0.3:
            text = ("CPU 主频与业务单元平均完成耗时呈%s（r=%.2f）：主频升高时耗时反而上升，多为"
                    "“负载越高、主频越高、排队也越长”的伴生现象，应结合加载速度与队列深度一起看。"
                    % (strength, r))
        else:
            text = ("CPU 主频与业务单元平均完成耗时%s（r=%.2f）：主频波动不足以解释耗时变化，"
                    "耗时主要受排队深度、内存带宽或 IO / 网络等其它部件影响。" % (strength, r))
        if out["bands"]:
            first, last = out["bands"][0], out["bands"][-1]
            if first["avg_ms"] and last["avg_ms"]:
                diff = last["avg_ms"] - first["avg_ms"]
                text += ("分档看，主频由 %.0f MHz 升到 %.0f MHz 时，平均完成耗时由 %.2f s 变为 %.2f s（%+.2f s）。"
                         % (first["mhz_avg"], last["mhz_avg"], first["avg_ms"] / 1000.0,
                            last["avg_ms"] / 1000.0, diff / 1000.0))
        out["verdict"] = text
    return out


def freq_series(store, run_id, start=None, end=None, max_points=600,
                per_core=False, normalized=False):
    """CPU 运行主频曲线数据（逐核 / 归一化可选）。

    数据来自 ``cpu_freq`` 表（5 秒一条、按核压缩），解码后按 max_points 等间距抽样。
    ``normalized=True`` 时以标称（最高）主频为 100% 换算成百分比曲线：
    睿频状态会超过 100%，降频状态低于 100%，便于把几十个核叠在同一张图上比较。
    """
    decoded = _decode_freq_rows(store, run_id, start, end)
    if not decoded:
        return {"run_id": run_id, "core_count": 0, "points": [], "core_series": [],
                "unit": "%" if normalized else "MHz", "nominal": None,
                "normalized": bool(normalized), "source": None, "source_label": None,
                "start_ts": start, "end_ts": end,
                "window_sec": (int(round(float(end) - float(start)))
                               if start is not None and end is not None else None),
                "earliest_ts": None, "sample_step": 1}

    core_count = max(len(d["cores"]) for d in decoded)
    nominal = None
    for d in decoded:
        if d.get("nominal"):
            nominal = float(d["nominal"])
            break
    source = None
    for d in decoded:
        if d.get("source"):
            source = d["source"]
            break
    all_values = [v for d in decoded for v in d["cores"] if v is not None]
    observed_max = max(all_values) if all_values else 1.0
    scale = None
    if normalized:
        base = nominal or observed_max or 1.0
        scale = 100.0 / base

    step = max(1, int(math.ceil(len(decoded) / float(max(1, int(max_points))))))
    sampled = decoded[::step]
    if decoded and sampled and sampled[-1] is not decoded[-1]:
        sampled.append(decoded[-1])

    points = []
    per_core_points = [[] for _ in range(core_count)]
    for d in sampled:
        known = [v for v in d["cores"] if v is not None]
        if not known:
            continue
        conv = (lambda v: round(v * scale, 2)) if normalized else (lambda v: round(v, 1))
        avg = sum(known) / len(known)
        points.append({
            "ts_unix": d["ts_unix"],
            "avg": conv(avg),
            "min": conv(min(known)),
            "max": conv(max(known)),
        })
        for i, v in enumerate(d["cores"]):
            if i < core_count and v is not None:
                per_core_points[i].append((d["ts_unix"], conv(v)))
    core_series = []
    if per_core:
        for i, pts in enumerate(per_core_points):
            if pts:
                core_series.append({"core": i, "points": pts})
    try:
        earliest, _latest = store.freq_range(run_id)
    except AttributeError:
        earliest = None
    window = None
    if start is not None and end is not None:
        window = max(1, int(round(float(end) - float(start))))
    return {
        "run_id": run_id,
        "core_count": core_count,
        "nominal": nominal,
        "normalized": bool(normalized),
        "unit": "%" if normalized else "MHz",
        "points": points,
        "core_series": core_series,
        "sample_step": step,
        "source": source,
        "source_label": _freq_source_label(source),
        "start_ts": start,
        "end_ts": end,
        "window_sec": window,
        "earliest_ts": earliest,
    }


def _freq_source_label(source):
    try:
        from .cpufreq import SOURCE_LABELS

        return SOURCE_LABELS.get(source)
    except Exception:                                       # noqa: BLE001
        return None


#: “运行控制页实时曲线”能显示的指标全集（按资源分类）。报告按这份清单逐项落表，
#: 与页面上的下拉框一一对应，不遗漏任何一类。
CURVE_GROUPS = (
    ("CPU", ("cpu_percent", "cpu_mhz", "cpu_load_percent", "cpu_other_percent")),
    ("内存", ("mem_used_mib", "mem_load_mib", "mem_other_mib")),
    ("磁盘", ("disk_util_percent", "disk_read_mbps", "disk_write_mbps",
              "io_load_mbps", "io_other_mbps")),
    ("网络", ("net_rx_mbps", "net_tx_mbps", "net_load_mbps", "net_other_mbps")),
)

#: “业务单元”维度下按任务统计的指标（每个任务一组）
TASK_CURVE_METRICS = ("unit_rate", "unit_avg_us", "latency_avg_ms", "latency_p90_ms",
                      "inflight", "dropped", "timeout", "success_rate", "error_rate")


def curve_bucket_for(span_sec):
    """统计区间 → 曲线粒度（秒）。与采集分层一致：≤1 小时 3 秒、≤12 小时 1 分钟、
    ≤1 周 3 分钟、更长 1 小时。"""
    span = float(span_sec or 0)
    if span <= 3600:
        return 3
    if span <= 43200:
        return 60
    if span <= 604800:
        return 180
    return 3600


def _summarize_points(points):
    """把 [{actual,count,vmin,vmax}] 汇总成 平均 / 最小 / 最大 / P95 / 点数。"""
    total = 0.0
    weight = 0
    lo = None
    hi = None
    values = []
    for p in points:
        value = p.get("actual")
        if value is None:
            continue
        cnt = int(p.get("count") or 1)
        total += float(value) * cnt
        weight += cnt
        values.append(float(value))
        vmin = p.get("vmin")
        vmax = p.get("vmax")
        lo = float(vmin) if lo is None and vmin is not None else lo
        hi = float(vmax) if hi is None and vmax is not None else hi
        if vmin is not None:
            lo = min(lo, float(vmin))
        if vmax is not None:
            hi = max(hi, float(vmax))
    if not weight:
        return {"avg": None, "min": None, "max": None, "p95": None, "n": 0}
    values.sort()
    idx = min(len(values) - 1, max(0, int(round(0.95 * (len(values) - 1)))))
    return {
        "avg": round(total / weight, 3),
        "min": None if lo is None else round(lo, 3),
        "max": None if hi is None else round(hi, 3),
        "p95": round(values[idx], 3),
        "n": weight,
    }


def curve_report(store, run_id, start, end, tasks=None, max_points=480):
    """按统计区间整理“页面实时曲线能显示的全部指标”，供报告落表与画图。

    返回：
      bucket_sec / start_ts / end_ts
      groups:   [{group, rows: [{metric,label,unit,avg,min,max,p95,n}]}]
      series:   {metric: [(ts_unix, value)]}（系统级，按资源分类画图用）
      tasks:    [{task_id, rows:[...], series:{metric: [(ts,value)]}}]
    所有指标一次取回（底层是单条多指标聚合 SQL），1 周区间也只有毫秒到百毫秒级。
    """
    start = float(start)
    end = float(end)
    bucket = curve_bucket_for(end - start)
    system_metrics = [m for _g, names in CURVE_GROUPS for m in names]
    packed = {}
    try:
        packed = store.aggregate_many(run_id, system_metrics, None, start, end, bucket)
    except AttributeError:                          # 兼容自定义 store 实现
        for name in system_metrics:
            packed[name] = store.aggregate_samples(run_id, name, None, start, end, bucket)

    groups = []
    series = {}
    for group, names in CURVE_GROUPS:
        rows = []
        for name in names:
            points = packed.get(name) or []
            if not points:
                continue
            stat = _summarize_points(points)
            rows.append({
                "metric": name,
                "label": METRIC_LABELS.get(name, name),
                "unit": _unit_of(name),
                "avg": stat["avg"], "min": stat["min"], "max": stat["max"],
                "p95": stat["p95"], "n": stat["n"],
            })
            series[name] = [(p["ts_unix"], p["actual"]) for p in points
                            if p.get("actual") is not None]
        if rows:
            groups.append({"group": group, "rows": rows})

    rows_tasks = []
    for task in (tasks if tasks is not None else (store.get_tasks(run_id) or [])):
        tid = task.get("task_id")
        if not tid:
            continue
        try:
            one = store.aggregate_many(run_id, list(TASK_CURVE_METRICS) + [task.get("primary_metric") or ""],
                                       tid, start, end, bucket)
        except AttributeError:
            one = {}
        rows = []
        task_series = {}
        for name in TASK_CURVE_METRICS:
            points = one.get(name) or []
            if not points:
                continue
            stat = _summarize_points(points)
            rows.append({
                "metric": name,
                "label": METRIC_LABELS.get(name, name),
                "unit": _unit_of(name),
                "avg": stat["avg"], "min": stat["min"], "max": stat["max"],
                "p95": stat["p95"], "n": stat["n"],
            })
            task_series[name] = [(p["ts_unix"], p["actual"]) for p in points
                                 if p.get("actual") is not None]
        primary = task.get("primary_metric")
        if primary and one.get(primary):
            task_series["primary"] = [(p["ts_unix"], p["actual"]) for p in one[primary]
                                      if p.get("actual") is not None]
            task_series["primary_target"] = [(p["ts_unix"], p["target"]) for p in one[primary]
                                             if p.get("target") is not None]
        if rows or task_series:
            rows_tasks.append({"task_id": tid, "load_type": task.get("load_type"),
                               "rows": rows, "series": task_series})

    return {
        "run_id": run_id,
        "start_ts": start,
        "end_ts": end,
        "bucket_sec": bucket,
        "axis_unit": axis_unit(bucket),
        "max_points": int(max_points),
        "groups": groups,
        "series": series,
        "tasks": rows_tasks,
    }
