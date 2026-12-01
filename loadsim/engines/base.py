"""负载引擎公共设施：统一任务接口、控制器共享量、业务单元批量上报。"""

import os
import time
import traceback

from ..logutil import get_logger

#: 业务单元记录统一字段（FR-09）
UNIT_FIELDS = ("unit_seq", "start_unix", "end_unix", "duration_us", "success", "bytes", "ops", "error_code")

DEFAULT_BATCH = 128
DEFAULT_FLUSH_SEC = 0.5

#: 进度上报间隔（秒）：业务单元较长时仍能给出平滑的瞬时速率与单元进度，
#: 供闭环控制与界面展示使用
PROGRESS_INTERVAL_SEC = 0.5


class TaskControl(object):
    """父子进程共享的控制量。由父进程创建，作为参数传入子进程。

    负载采用开环注入：``unit_rate``（业务单元/秒，按工作进程均分）是唯一的下发依据，
    不做任何反馈调节；``ramp_sec`` 控制速率爬坡时长，``max_in_flight`` 是内存与
    并发保护的硬上限，``timeout_ms`` 是单个业务单元的执行截止时间。
    """

    def __init__(self, ctx, effort=1.0, rate=0.0, block_kib=0, msg_bytes=0, generation=0,
                 unit_rate=0.0, ramp_sec=0.0, max_in_flight=1000, timeout_ms=30000):
        self.effort = ctx.Value("d", float(effort))          # 仅用于展示爬坡进度（开环下不调节）
        self.rate = ctx.Value("d", float(rate))              # 兼容旧字段（字节/请求速率）
        self.block_kib = ctx.Value("i", int(block_kib))
        self.msg_bytes = ctx.Value("i", int(msg_bytes))
        self.unit_rate = ctx.Value("d", float(unit_rate))    # 每个工作进程的业务单元/秒
        self.ramp_sec = ctx.Value("d", float(ramp_sec))      # 速率爬坡时长（秒）
        self.max_in_flight = ctx.Value("i", int(max_in_flight))
        self.timeout_ms = ctx.Value("i", int(timeout_ms))
        self.generation = ctx.Value("i", int(generation))
        self.paused = ctx.Event()
        self.stop = ctx.Event()

    # 便捷访问
    def set_effort(self, value):
        self.effort.value = max(0.0, min(1.0, float(value)))

    def get_effort(self):
        return self.effort.value

    def set_unit_rate(self, value):
        self.unit_rate.value = max(0.0, float(value))

    def get_unit_rate(self):
        return self.unit_rate.value

    def request_stop(self):
        self.stop.set()


class BatchEmitter(object):
    """把业务单元聚合成批次投递到队列，降低 IPC 开销（NFR-01）。"""

    def __init__(self, queue, task_id, worker_index, batch_size=DEFAULT_BATCH, flush_sec=DEFAULT_FLUSH_SEC,
                 run_id=None):
        self.q = queue
        self.task_id = task_id
        self.worker_index = worker_index
        # run_id 随消息上报：多个运行可能使用相同 task_id（如向导统一生成 cpu-1），
        # 父进程按 run_id 精确路由，避免业务单元记到历史运行上。
        self.run_id = run_id
        self.batch_size = batch_size
        self.flush_sec = flush_sec
        self.buf = []
        self.last_flush = time.monotonic()
        self.seq = 0
        self.dropped = 0

    def add(self, start_unix, end_unix, duration_us, success=True, bytes_=0, ops=0, error_code=None):
        self.seq += 1
        self.buf.append((self.seq, start_unix, end_unix, int(duration_us),
                         1 if success else 0, int(bytes_ or 0), int(ops or 0), error_code))
        if len(self.buf) >= self.batch_size:
            self.flush()

    def tick(self):
        if self.buf and (time.monotonic() - self.last_flush) >= self.flush_sec:
            self.flush()

    def stat(self, payload):
        """上报执行侧统计快照（在途数、丢弃数、超时数、实际速率），不落业务单元表。"""
        try:
            self.q.put(("stat", self.task_id, self.worker_index, dict(payload or {}), self.run_id))
        except Exception:  # 队列已关闭
            pass

    def progress(self, bytes_=0, ops=0, dur_us=0.0):
        """上报业务单元内部的进度增量（不落成业务单元）。

        业务单元较长（约 1 分钟）时，父进程仍需要秒级的瞬时速率来做闭环控制，
        因此把单元内部的完成量单独上报，只用于速率统计，不增加业务单元计数。
        """
        if not bytes_ and not ops and not dur_us:
            return
        try:
            self.q.put(("progress", self.task_id, self.worker_index,
                        [(int(bytes_ or 0), int(ops or 0), float(dur_us or 0.0))], self.run_id))
        except Exception:  # 队列已关闭
            pass

    def flush(self):
        if not self.buf:
            self.last_flush = time.monotonic()
            return
        try:
            self.q.put(("units", self.task_id, self.worker_index, self.buf, self.run_id))
            self.buf = []
        except Exception:  # 队列关闭 / 父进程已退出
            self.dropped += len(self.buf)
            self.buf = []
        self.last_flush = time.monotonic()


class BusinessUnit(object):
    """把细粒度的业务操作累积成一个"业务单元"。

    业务单元按**固定业务量**（配额）计量，见 ``loadsim.units``：
    计算型 1000 万次运算（整数/浮点各半）、内存型 100 GiB 访存量、IO 型 25 万次
    4 KiB 块操作、网络型 1024 个报文。单元内完成的量达到配额即提交一个业务单元，提交时带上
    本次单元内完成的字节数、操作次数与"开始到完成"的实际耗时，界面据此展示
    "一次计算 / 一次读写 / 一次收发"的量值与单元耗时（毫秒）。

    配额与机器性能无关：机器越快同一个单元耗时越短；目标利用率越低（插入的空闲
    越多），完成一个单元所需时间越长。单元内部的完成量通过 ``progress`` 通道按
    0.5 秒上报，供界面展示当前单元进度、供闭环控制保持秒级响应。
    """

    def __init__(self, emit, target_ops=0, target_bytes=0):
        self.target_ops = max(0, int(target_ops or 0))
        self.target_bytes = max(0, int(target_bytes or 0))
        self.emit = emit
        self.reset()

    # ------------------------------------------------------------------ 生命周期
    def reset(self):
        self.start_unix = time.time()
        self.t0 = time.monotonic()
        self.bytes = 0
        self.ops = 0
        self.dur_us = 0.0
        self.failed = 0
        self.err = None
        self._p_bytes = 0
        self._p_ops = 0
        self._p_dur = 0.0
        self._p_t0 = self.t0

    def add(self, bytes_=0, ops=0, dur_us=0.0, ok=True, err=None):
        b = int(bytes_ or 0)
        o = int(ops or 0)
        d = float(dur_us or 0.0)
        self.bytes += b
        self.ops += o
        self.dur_us += d
        if not ok:
            self.failed += 1
            if err:
                self.err = err
        self._p_bytes += b
        self._p_ops += o
        self._p_dur += d
        if (time.monotonic() - self._p_t0) >= PROGRESS_INTERVAL_SEC:
            self._flush_progress()

    def _flush_progress(self):
        if self._p_bytes or self._p_ops or self._p_dur:
            self.emit.progress(self._p_bytes, self._p_ops, self._p_dur)
            self._p_bytes = 0
            self._p_ops = 0
            self._p_dur = 0.0
        self._p_t0 = time.monotonic()

    def reached(self):
        """单元内完成的业务量是否已达固定配额（任一配额达到即算完成）。"""
        if self.target_ops > 0 and self.ops >= self.target_ops:
            return True
        if self.target_bytes > 0 and self.bytes >= self.target_bytes:
            return True
        return False

    def progress(self):
        """当前单元完成度 0~1（用于界面展示"当前单元进度"）。"""
        pct = 0.0
        if self.target_ops > 0:
            pct = max(pct, self.ops / float(self.target_ops))
        if self.target_bytes > 0:
            pct = max(pct, self.bytes / float(self.target_bytes))
        return max(0.0, min(1.0, pct))

    def empty(self):
        return self.ops <= 0 and self.bytes <= 0 and self.dur_us <= 0.0

    def close(self, force=False):
        """配额到点（或 force）时落成一个业务单元，返回是否已提交。"""
        if self.empty():
            self.reset()
            return False
        if not force and not self.reached():
            return False
        self._flush_progress()
        # 业务单元耗时取"从开始到完成"的实际时长：机器越快越短，
        # 目标利用率越低（插入空闲越多）越长。
        elapsed_us = max(0.0, (time.monotonic() - self.t0) * 1e6)
        self.emit.add(self.start_unix, time.time(), elapsed_us,
                      self.failed == 0, self.bytes, self.ops, self.err)
        self.emit.tick()
        self.reset()
        return True


def apply_affinity(indices, log=None):
    """绑核（仅 Linux 有效）。失败返回 False 并记录告警。"""
    if not indices:
        return True
    if not hasattr(os, "sched_setaffinity"):
        if log:
            log.warning("当前平台不支持 CPU 亲和性设置，已忽略 affinity")
        return False
    try:
        os.sched_setaffinity(0, set(int(i) for i in indices))
        return True
    except OSError as exc:
        if log:
            log.warning("设置 CPU 亲和性失败: %s", exc)
        return False


def sleep_interruptible(seconds, ctl, max_chunk=0.2):
    """可被 stop/pause 打断的睡眠。

    同时估计本进程的休眠超出量（Windows 定时器粒度可达 15 ms，Linux 通常 <1 ms），
    供 duty_sleep 在下一轮提前扣除，避免实际忙闲比长期低于目标。
    """
    global _SLEEP_OVERHEAD
    if seconds <= 0:
        return
    t0 = time.monotonic()
    end = t0 + seconds
    interrupted = False
    while True:
        if ctl.stop.is_set():
            interrupted = True
            break
        remain = end - time.monotonic()
        if remain <= 0:
            break
        time.sleep(min(remain, max_chunk))
    if interrupted or seconds < 0.002:
        return
    over = (time.monotonic() - t0) - seconds
    if over > 0:
        _SLEEP_OVERHEAD = 0.7 * _SLEEP_OVERHEAD + 0.3 * min(over, 0.05)
    else:
        _SLEEP_OVERHEAD *= 0.9


def wait_if_paused(ctl):
    while ctl.paused.is_set() and not ctl.stop.is_set():
        time.sleep(0.05)


#: 本进程估计的休眠超出量（秒），由 sleep_interruptible 更新
_SLEEP_OVERHEAD = 0.0


def duty_sleep(busy_seconds, effort):
    """按占空比在业务单元后休眠，使忙碌时间占比趋近 effort。

    返回值已扣除本进程的休眠超出量，使 x86_64 与 ARM64、Linux 与开发机之间的
    忙闲比一致；扣除量为负时按 0 处理。
    """
    effort = max(0.0005, min(1.0, effort))
    if effort >= 0.999:
        return 0.0
    want = min(busy_seconds * (1.0 / effort - 1.0), 5.0)
    if want <= 0:
        return 0.0
    return max(0.0, want - _SLEEP_OVERHEAD)


def worker_loop(kind, params, ctl, queue, index, runner):
    """子进程入口包装：异常兜底上报，避免静默退出。"""
    log = get_logger("loadsim.worker")
    emit = BatchEmitter(queue, params["task_id"], index, run_id=params.get("run_id"))
    try:
        runner(params, ctl, emit, index)
    except Exception as exc:  # noqa: BLE001
        log.error("worker %s/%s 异常退出: %s\n%s", params.get("task_id"), index, exc, traceback.format_exc())
        try:
            queue.put(("error", params["task_id"], index, {
                "code": "TASK_START_FAILED", "message": str(exc), "traceback": traceback.format_exc()[-2000:],
            }, params.get("run_id")))
        except Exception:
            pass
    finally:
        emit.flush()
        try:
            queue.put(("worker_exit", params["task_id"], index, {}, params.get("run_id")))
        except Exception:
            pass
