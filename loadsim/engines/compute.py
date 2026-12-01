"""计算型负载模拟（FR-02）：模乘累加循环，整数 + 浮点混合。

业务单元 = 固定业务量：**100 万次模乘累加运算**（整数与浮点混合，且带防止编译器
优化的内存写回），见 ``loadsim.units``。负载量的调节方式是"每秒投放多少个计算单元"
（开环固定速率），与机器性能无关；机器越慢，同样速率下排队越久、延迟越大。

计算量可按 ``shards`` 分片并发执行：每个分片负责一部分迭代，最后由执行线程汇总并
写回结果（写回同时起到"防止编译器把循环优化掉"的作用）。任务默认按处理器核数启动
多个工作进程，因此整体负载可以铺满被测服务器的所有核。
"""

import time

from ..units import COMPUTE_UNIT_OPS
from .base import apply_affinity
from .loop import TIMEOUT, DeadlineExceeded, OpenLoop

_POOL = {"executor": None, "shards": 0}

#: 模乘累加的乘子/增量/模数（取 2^31-1，保持整数溢出可控）
_MUL = 1103515245
_ADD = 12345
_MOD = 2147483647

#: 每执行多少次迭代检查一次截止时间（兼顾超时响应与循环开销）
_CHECK_EVERY = 4096


def _chunk(n, seed, sink, slot, deadline):
    """执行 n 次模乘累加，结果写回 sink[slot]。

    - 整数部分：x = (x * a + c) % m，即"模乘累加"；
    - 浮点部分：y = y * 1.0000000001 + x * 1e-9，与整数结果耦合，无法被常量折叠；
    - 写回：sink[slot] 是被调用方持有的可变容器，保证循环结果被真实使用。
    """
    x = (int(seed) | 1) % _MOD
    y = 1.0 + (x & 0xFFFF) / 65536.0
    a, c, m = _MUL, _ADD, _MOD
    for i in range(n):
        x = (x * a + c) % m
        y = y * 1.0000000001 + x * 1e-9
        if y > 1e12:
            y = 1.0
        if not (i & (_CHECK_EVERY - 1)) and time.monotonic() > deadline:
            raise DeadlineExceeded()
    sink[slot] = (x, y)
    return (x ^ int(y)) & 0x7FFFFFFF


def _split(total, shards):
    """把 total 次迭代切成 shards 份（尽量平均，最后一份吃余数）。"""
    shards = max(1, min(int(shards), max(1, total)))
    base = total // shards
    sizes = [base] * shards
    sizes[-1] += total - base * shards
    return [s for s in sizes if s > 0]


def _shard_pool(shards):
    from concurrent.futures import ThreadPoolExecutor

    if _POOL["executor"] is None or _POOL["shards"] != shards:
        if _POOL["executor"] is not None:
            try:
                _POOL["executor"].shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        _POOL["executor"] = ThreadPoolExecutor(max_workers=shards,
                                               thread_name_prefix="compute-shard")
        _POOL["shards"] = shards
    return _POOL["executor"]


def run(params, ctl, emit, index):
    apply_affinity(params.get("affinity") or [])
    unit_ops = int(params.get("unit_ops") or 0) or COMPUTE_UNIT_OPS
    shards = max(1, int(params.get("shards") or 1))
    sizes = _split(unit_ops, shards)
    sink = [None] * len(sizes)
    state = {"seed": (index + 1) * 7919}
    pool = _shard_pool(len(sizes)) if len(sizes) > 1 else None

    def execute(seq, deadline):
        seed = state["seed"]
        state["seed"] = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        try:
            if pool is None:
                _chunk(unit_ops, seed, sink, 0, deadline)
            else:
                futures = [pool.submit(_chunk, size, seed + i * 101, sink, i, deadline)
                           for i, size in enumerate(sizes)]
                for fut in futures:
                    fut.result()
        except DeadlineExceeded:
            return False, 0, unit_ops, TIMEOUT
        except Exception as exc:  # noqa: BLE001
            return False, 0, unit_ops, getattr(exc, "code", None) or "EXEC_ERROR"
        # 结果参与后续种子，确保计算量不会被优化掉
        state["seed"] = (sink[0][0] if sink and sink[0] else seed) & 0x7FFFFFFF
        return True, 0, unit_ops, None

    loop = OpenLoop(ctl, emit, index, execute,
                    threads=int(params.get("threads") or 1),
                    max_in_flight=int(params.get("max_in_flight") or 64),
                    timeout_sec=float(params.get("timeout_ms") or 30000) / 1000.0,
                    name="%s/compute#%d" % (params.get("task_id"), index))
    loop.run()


# ---------------------------------------------------------------- 兼容旧接口
_RATE_CACHE = {}


def measure_rate(mode="mixed", min_seconds=0.004, seed=104729):
    """实测本机每秒可完成的迭代次数（供容量估算/自检使用）。

    结果按 ``mode`` 缓存：同一进程内重复调用直接复用首次实测值，避免
    反复占用 CPU 做同样的标定。
    """
    key = (str(mode), float(min_seconds), int(seed))
    if key in _RATE_CACHE:
        return _RATE_CACHE[key]
    n = 2000
    while True:
        t0 = time.monotonic()
        _chunk(n, seed, [None], 0, time.monotonic() + 60)
        elapsed = time.monotonic() - t0
        if elapsed >= min_seconds or n >= 4000000:
            break
        n *= 4
    rate = n / max(elapsed, 1e-9)
    _RATE_CACHE[key] = rate
    return rate


def calibrate_iterations(mode="mixed", unit_sec=0.01):
    """按目标单元耗时折算迭代次数（兼容旧调用；新口径下业务单元量值固定）。"""
    try:
        unit_sec = float(unit_sec)
    except (TypeError, ValueError):
        unit_sec = 0.01
    unit_sec = min(max(unit_sec, 0.001), 1.0)
    return max(500, min(int(measure_rate(mode) * unit_sec), 1000000000))


def unit_seconds(iterations, mode="mixed"):
    return float(iterations) / max(measure_rate(mode), 1e-9)


def estimate_unit_seconds(iterations, mode="mixed"):
    """估算给定迭代次数的耗时（自检与预估用）。"""
    try:
        return unit_seconds(iterations, mode)
    except Exception:  # noqa: BLE001
        t0 = time.monotonic()
        _chunk(max(1000, int(iterations) // 10), 1, [None], 0, time.monotonic() + 60)
        return (time.monotonic() - t0) * 10
