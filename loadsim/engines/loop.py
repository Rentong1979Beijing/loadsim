"""开环负载注入骨架（Generator / Executor 分离 + 令牌桶 + 有界队列）。

设计要点（对应需求第 1、6、7、8 条）：

1. **开环固定速率**：生成器（Generator）每 10 ms（``TICK_SEC``）触发一次，
   按令牌桶取出本周期应下发的业务单元数量并投递到执行队列。下发量是硬指标，
   与设备响应快慢无关；设备慢只会造成积压、延迟升高、超时/丢弃，绝不主动降速。
2. **生成 / 执行分离**：生成器与执行器（Executor）运行在不同线程，中间用
   **有界阻塞队列**连接，防止生成过快瞬间撑爆内存。
3. **过载保护**：在途业务单元数达到 ``max_in_flight`` 时，新单元直接记为
   ``DROPPED`` 并继续按设定速率下发（不阻塞、不降速、不无限创建线程）。
4. **超时中断**：每个单元带 ``request_timeout_ms`` 截止时间，执行体必须使用单调
   时钟判断截止并尽快返回；网络交互由 socket 超时/selectors 强制中断并回收连接。
5. **单调时钟**：所有耗时统计只用 ``time.monotonic()``，不受系统时间跳变影响。
6. **可中断**：``ctl.stop`` 置位后生成器与执行器都会在毫秒级退出并回收资源。
"""

import queue
import threading
import time

from ..logutil import get_logger

#: 时间轮步长（秒）：每 10 ms 触发一次令牌分配
TICK_SEC = 0.010

#: 令牌桶容量：保留 100 ms 的突发量，既能吸收调度抖动，又不会形成明显脉冲
BUCKET_SEC = 0.100

#: 统计上报间隔（秒）
STAT_INTERVAL = 0.5

#: 错误码
DROPPED = "DROPPED"
TIMEOUT = "TIMEOUT"


class DeadlineExceeded(Exception):
    """业务单元执行超过 request_timeout_ms（由执行体主动抛出）。"""


class TokenBucket(object):
    """单调时钟令牌桶（开环限速的唯一依据，不做任何反馈调节）。"""

    __slots__ = ("rate", "tokens", "last")

    def __init__(self, rate=0.0, now=None):
        self.rate = max(0.0, float(rate or 0.0))
        self.tokens = 0.0
        self.last = now if now is not None else time.monotonic()

    def refill(self, now):
        dt = now - self.last
        self.last = now
        if dt <= 0:
            return self.tokens
        cap = max(self.rate * BUCKET_SEC, 1.0)
        self.tokens = min(cap, self.tokens + dt * self.rate)
        return self.tokens

    def take(self, count, now):
        """取出至多 ``count`` 个令牌，返回实际可取数量（不阻塞）。"""
        if count <= 0:
            return 0
        self.refill(now)
        got = int(min(self.tokens, count))
        if got > 0:
            self.tokens -= got
        return got


class _Counter(object):
    """线程安全的计数器集合。"""

    __slots__ = ("lock", "issued", "dropped", "timeout", "completed", "failed", "inflight", "peak")

    def __init__(self):
        self.lock = threading.Lock()
        self.issued = 0
        self.dropped = 0
        self.timeout = 0
        self.completed = 0
        self.failed = 0
        self.inflight = 0
        self.peak = 0

    def bump(self, **kwargs):
        with self.lock:
            for key, value in kwargs.items():
                setattr(self, key, getattr(self, key) + value)
                if key == "inflight" and self.inflight > self.peak:
                    self.peak = self.inflight

    def snapshot(self):
        with self.lock:
            return {
                "issued": self.issued,
                "dropped": self.dropped,
                "timeout": self.timeout,
                "completed": self.completed,
                "failed": self.failed,
                "inflight": self.inflight,
                "peak_inflight": self.peak,
            }


class OpenLoop(object):
    """开环注入器：生成线程（当前线程）+ 执行线程池。

    ``execute(seq, deadline_mono)`` 由各引擎实现，返回
    ``(ok, bytes, ops, error_code)``；内部应尽量按 deadline 提前返回。
    """

    def __init__(self, ctl, emit, index, execute, threads=4, max_in_flight=1000,
                 timeout_sec=30.0, name=""):
        self.ctl = ctl
        self.emit = emit
        self.index = index
        self.execute = execute
        self.threads = max(1, int(threads))
        self.max_in_flight = max(1, int(max_in_flight))
        self.timeout_sec = max(0.01, float(timeout_sec))
        self.name = name or "worker"
        self.log = get_logger("loadsim.engines.loop")

        queue_size = max(64, min(self.max_in_flight * 2, 20000))
        self.q = queue.Queue(maxsize=queue_size)
        self.counter = _Counter()
        self.bucket = TokenBucket(0.0)
        self.cur_rate = 0.0
        self.goal_rate = 0.0
        self._ramp_from = 0.0
        self._ramp_t0 = time.monotonic()
        self._stop = threading.Event()
        self._threads = []
        self._seq = 0
        self._last_stat = 0.0
        self._start_wall = time.time()
        self._last_emit_tick = time.monotonic()

    # ------------------------------------------------------------------ 速率
    def _current_rate(self, now):
        """按爬坡曲线折算当前速率：从 0（或上一水平）线性逼近目标值。"""
        goal = float(self.ctl.unit_rate.value)
        if abs(goal - self.goal_rate) > 1e-9:
            # 目标变化（启动 / 热更新 / 生效时段切换）：从当前速率平滑爬坡
            self._ramp_from = self.cur_rate
            self._ramp_t0 = now
            self.goal_rate = goal
        ramp = max(0.0, float(self.ctl.ramp_sec.value or 0.0))
        if ramp <= 0:
            self.cur_rate = self.goal_rate
            return self.cur_rate
        progress = (now - self._ramp_t0) / ramp
        if progress >= 1.0:
            self.cur_rate = self.goal_rate
        else:
            progress = max(0.0, progress)
            self.cur_rate = self._ramp_from + (self.goal_rate - self._ramp_from) * progress
        return max(0.0, self.cur_rate)

    def ramp_factor(self):
        """当前爬坡进度（0~1），供父进程判断"未达标"是否为爬坡所致。"""
        ramp = max(0.0, float(self.ctl.ramp_sec.value or 0.0))
        if ramp <= 0:
            return 1.0
        return max(0.0, min(1.0, (time.monotonic() - self._ramp_t0) / ramp))

    # ------------------------------------------------------------------ 执行器
    def _run_executor(self):
        while not self._stop.is_set():
            try:
                job = self.q.get(timeout=0.1)
            except queue.Empty:
                continue
            if job is None:
                break
            seq, t_enq, wall = job
            deadline = t_enq + self.timeout_sec
            ok, bytes_, ops, err = False, 0, 0, None
            try:
                ok, bytes_, ops, err = self.execute(seq, deadline)
            except DeadlineExceeded:
                ok, err = False, TIMEOUT
            except Exception as exc:  # noqa: BLE001  单个单元异常不得拖垮执行器
                ok = False
                err = getattr(exc, "code", None) or "EXEC_ERROR"
                self.log.debug("[%s] 业务单元执行异常: %s", self.name, exc)
            end = time.monotonic()
            dur_us = max(0.0, (end - t_enq) * 1e6)
            if ok and dur_us > self.timeout_sec * 1e6:
                # 执行体未能及时返回：按超时记账（但仍记录真实耗时）
                ok, err = False, TIMEOUT
            if not ok and err is None:
                err = "EXEC_ERROR"
            self.counter.bump(inflight=-1, completed=1, failed=(0 if ok else 1))
            if err == TIMEOUT:
                self.counter.bump(timeout=1)
            try:
                self.emit.add(wall, time.time(), dur_us, ok, bytes_, ops, err)
            except Exception:  # noqa: BLE001
                pass
            self._maybe_flush(end)

    def _maybe_flush(self, now):
        if now - self._last_emit_tick >= STAT_INTERVAL:
            self._last_emit_tick = now
            try:
                self.emit.tick()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 生成器
    def _report_stat(self, now, rate):
        snap = self.counter.snapshot()
        snap["rate"] = round(rate, 4)
        snap["queue"] = self.q.qsize()
        snap["max_in_flight"] = self.max_in_flight
        try:
            self.emit.stat(snap)
        except Exception:  # noqa: BLE001
            pass

    def _emit_dropped(self):
        now_wall = time.time()
        try:
            self.emit.add(now_wall, now_wall, 0, False, 0, 0, DROPPED)
        except Exception:  # noqa: BLE001
            pass

    def _dispatch(self, count, now):
        """把 count 个业务单元投递到队列；在途超限或队列满时记为 DROPPED。"""
        if count <= 0:
            return
        for _ in range(count):
            if self.counter.inflight >= self.max_in_flight:
                self.counter.bump(issued=1, dropped=1)
                self._emit_dropped()
                continue
            job = (self._seq, now, time.time())
            self._seq += 1
            try:
                self.q.put_nowait(job)
            except queue.Full:
                # 队列已满同样属于过载：直接丢弃并继续按速率下发，不阻塞生成器
                self.counter.bump(issued=1, dropped=1)
                self._emit_dropped()
                continue
            self.counter.bump(issued=1, inflight=1)

    def run(self):
        """阻塞运行：主线程做生成器，附带的执行线程处理业务单元。"""
        for i in range(self.threads):
            th = threading.Thread(target=self._run_executor,
                                  name="%s-exec%d" % (self.name, i), daemon=True)
            th.start()
            self._threads.append(th)
        self.log.info("[%s] 开环注入启动：执行线程 %d，最大在途 %d，超时 %.1fs，速率目标 %.3f 个/秒",
                      self.name, self.threads, self.max_in_flight, self.timeout_sec,
                      float(self.ctl.unit_rate.value))

        now = time.monotonic()
        next_tick = now
        self._ramp_t0 = now
        self.bucket = TokenBucket(0.0, now)
        last_rate = 0.0
        try:
            while not self.ctl.stop.is_set():
                now = time.monotonic()
                if self.ctl.paused.is_set():
                    self.bucket.last = now
                    time.sleep(TICK_SEC)
                    continue
                rate = self._current_rate(now)
                if abs(rate - last_rate) > 1e-9:
                    self.bucket.rate = rate
                    last_rate = rate
                self.bucket.refill(now)
                # 每个 tick 至多下发"当前可用令牌数"；取出的令牌必须从桶中扣除，
                # 否则低速率（每秒个位数）会退化成"每 tick 固定发 1 个"= 100 个/秒。
                want = int(self.bucket.tokens)
                if want > 0:
                    got = self.bucket.take(want, now)
                    if got > 0:
                        self._dispatch(got, now)
                now = time.monotonic()
                if now - self._last_stat >= STAT_INTERVAL:
                    self._last_stat = now
                    self._report_stat(now, rate)
                # 对齐到下一个 10ms 时间轮
                next_tick += TICK_SEC
                sleep_for = next_tick - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
                elif sleep_for < -TICK_SEC:
                    next_tick = time.monotonic()      # 落后过多则重新对齐，避免追帧爆发
        finally:
            self._shutdown()

    def _shutdown(self):
        self._stop.set()
        # 丢弃队列中尚未执行的单元（不计数），并唤醒所有执行线程
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        for _ in self._threads:
            try:
                self.q.put_nowait(None)
            except queue.Full:
                break
        for th in self._threads:
            th.join(timeout=2.0)
        self._report_stat(time.monotonic(), 0.0)
        try:
            self.emit.flush()
        except Exception:  # noqa: BLE001
            pass
