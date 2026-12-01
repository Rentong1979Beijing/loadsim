"""运行时编排：run 生命周期、调度驱动、采样、闭环控制、热更新与恢复。"""

import json
import os
import queue
import struct
import threading
import time
import traceback
import zlib
from collections import deque

from .analysis import auto_segments, ensure_segments
from .collector import SystemCollector
from .config import apply_patch
from .errors import ErrorCode, LoadsimError
from .logutil import AuditLog, get_logger
from .schedule import Schedule
from .store import new_id
from .util import from_iso, now_iso, to_iso

#: 采样入库的最小间隔（秒）。1.9.18 起默认按 3 秒记录一条：
#: 一台机器 16 个系统指标 + 若干业务指标的 1 秒原始采样，一天要 150 万行以上，
#: 一周上千万行，既占空间也让曲线查询变慢；3 秒对“5 分钟实时曲线”仍有 100 个点，
#: 足以反映真实运行。需要更密的数据可在场景配置里改小（不低于 1 秒）。
RECORD_MIN_INTERVAL = 3
#: 连续型系统指标的滑动平均窗口（秒）：入库前对最近若干个采样点求均值，
#: 压掉单次采样的尖刺（曲线更平滑、更接近真实占用）。
SMOOTH_WINDOW_SEC = 9
#: 参与 3 秒滑动平均的系统指标（利用率 / 占用 / 吞吐等连续型指标）
SMOOTH_METRICS = ("cpu_percent", "cpu_mhz", "mem_used_mib", "disk_read_mbps",
                  "disk_write_mbps", "disk_util_percent", "net_rx_mbps", "net_tx_mbps",
                  # 资源占用归因（模拟负载 / 其他程序分开统计）
                  "cpu_load_percent", "cpu_other_percent", "mem_load_mib", "mem_other_mib",
                  "io_load_mbps", "io_other_mbps", "net_load_mbps", "net_other_mbps")

#: 每次采样写入 samples 表的系统级指标（顺序即入库顺序）
SYSTEM_SAMPLE_METRICS = ("cpu_percent", "cpu_mhz", "cpu_load_percent", "cpu_other_percent",
                         "mem_used_mib", "mem_load_mib", "mem_other_mib",
                         "disk_read_mbps", "disk_util_percent", "disk_write_mbps",
                         "io_load_mbps", "io_other_mbps",
                         "net_rx_mbps", "net_tx_mbps", "net_load_mbps", "net_other_mbps")

#: 逐核主频的入库间隔（秒）。主频是 MHz 级连续量，1 秒一条既要画实时曲线、
#: 又要留足存储余量：5 秒一条、zlib 压缩后 96 核约 220 字节，一天约 4 万条（8 MB），
#: 实时曲线（5 分钟窗）因此有 60 个点，1 小时窗按 5 秒聚合也足够细。
FREQ_SAMPLE_SEC = 5

#: “软件自身开销”的落库间隔（秒）。1 分钟一条：报告附录要的是量级与稳定性，
#: 不是逐秒抖动；一天 1440 行，对库体积可忽略。
SELF_METRIC_SEC = 60


def _base_utilization(cfg):
    """场景级基准利用率（%）。

    向导创建的场景显式携带 ``utilization``；旧版手工 YAML 场景以计算型任务的
    CPU 利用率目标作为基准。速率口径的手工场景没有利用率字段时，若生效时段
    指定了利用率，则把配置的速率视为 100% 负载，按 util/100 折算。
    """
    try:
        if cfg.get("utilization") is not None:
            return float(cfg["utilization"])
    except (TypeError, ValueError):
        pass
    for task in cfg.get("tasks") or []:
        if task.get("type") == "compute":
            try:
                util = float((task.get("target") or {}).get("cpu_util_percent") or 0)
            except (TypeError, ValueError):
                util = 0.0
            if util > 0:
                return util
    windows = ((cfg.get("schedule") or {}).get("windows") or [])
    if any(w.get("utilization") is not None for w in windows):
        return 100.0
    return 0.0


class RunContext(object):
    def __init__(self, run_id, cfg, schedule, store):
        self.run_id = run_id
        self.cfg = cfg
        self.schedule = schedule
        self.store = store
        self.tasks = {}
        self.status = "pending"
        #: 创建后的保护期（monotonic 秒）：期间调度扫描不处理该实例，
        #: 保证 create_run 返回的状态（created / scheduled / running）不会被并发的
        #: 调度 tick 抢先改写。
        self.guard_until = 0.0
        self.window_key = None
        self.last_sample_ts = 0.0
        self.last_control_ts = {}
        self.last_status_ts = 0.0
        self.started_at = None
        self.stopped_at = None
        self.messages = []
        self.lock = threading.RLock()
        # ---- 分时段设备平均利用率与平滑过渡 ----
        #: 场景级基准利用率（各任务目标值即按该利用率折算得到）
        self.base_util = _base_utilization(cfg)
        #: 当前生效的利用率（平滑过渡的实时值）
        self.applied_util = self.base_util
        #: 目标利用率（当前生效时间段要求的利用率）
        self.util_target = self.base_util
        self.trans_from = self.base_util
        self.trans_start = 0.0
        self.trans_dur = 0
        # ---- 分时段业务单元加载速度（个/秒）与平滑过渡 ----
        #: 当前生效时间段要求的各任务目标速率
        self.rate_targets = {}
        #: 上一个生效时间段的标识 + 速率，用于判断是否需要切换
        self.rate_sig = None
        #: 切换起点（每个任务当时的实际速率）与过渡时长
        self.rate_from = {}
        self.rate_start = 0.0
        self.rate_dur = 0

    def task_list(self):
        return [self.tasks[k] for k in sorted(self.tasks.keys())]

    def summary(self):
        with self.lock:
            tasks = [t.get_status() for t in self.task_list()]
        total = sum(t["units_total"] for t in tasks)
        return {
            "run_id": self.run_id,
            "scenario_id": self.cfg.get("scenario_id"),
            "name": self.cfg.get("name"),
            "status": self.status,
            "host_id": self.cfg.get("host_id"),
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "config_hash": self.cfg.get("config_hash"),
            "schedule": self.schedule.describe(),
            "window": self.schedule.state_at().to_dict(),
            "units_total": total,
            "tasks": tasks,
        }


class Runtime(object):
    """单机运行时：一个进程内管理全部 run。"""

    def __init__(self, store, base_config, export_service=None):
        self.log = get_logger()
        self.store = store
        self.base = base_config
        self.audit = AuditLog(store, self.log)
        self.export_service = export_service
        self.runs = {}
        self.lock = threading.RLock()
        self.collector = SystemCollector()
        self._queue = None
        self._stop = threading.Event()
        self._threads = []
        self._reader = None
        self._last_purge = 0.0
        self._mp_ctx = None
        #: 统计汇总累加器：{bucket_ts: {(metric, key): [total, count]}}
        self._stat_acc = {}
        #: 多分辨率汇总额加器：{(run_id, level): {(bucket, metric, task_key): 单元}}
        self._rollup_acc = {}
        self._stat_flush = 0.0
        #: 连续型系统指标的滑动平均缓冲区：{metric: deque(最近 N 个原始值)}
        self._smooth_buf = {}
        #: 每个 run 上一次写逐核主频的时刻（用于按 FREQ_SAMPLE_SEC 降采样）
        self._freq_last = {}
        #: 每个 run 的“软件自身开销”累加器（1.10.0）：{run_id: [写批次, 耗时合计ms, 行数, 上次落库时刻]}
        self._self_acc = {}
        #: 最近一次采样中“模拟负载”贡献的网络吞吐（Mbps），供概览实时值使用
        self.load_net_mbps = 0.0

    # ------------------------------------------------------------------ 基础
    def _queue_obj(self):
        if self._queue is None:
            import multiprocessing as mp

            self._mp_ctx = self._mp_ctx or mp.get_context()
            self._queue = self._mp_ctx.Queue(maxsize=20000)
        return self._queue

    def start(self):
        self._queue_obj()
        t = threading.Thread(target=self._reader_loop, name="unit-reader", daemon=True)
        t.start()
        self._reader = t
        t2 = threading.Thread(target=self._tick_loop, name="runtime-tick", daemon=True)
        t2.start()
        self._threads.append(t2)
        self.log.info("运行时已启动（采样/控制周期由各场景配置决定）")

    def shutdown(self, stop_runs=True):
        self._stop.set()
        for t in self._threads:
            t.join(timeout=3.0)
        if stop_runs:
            for run_id, ctx in list(self.runs.items()):
                # 只在真正加载负载时停止；“等待生效时间段 / 待启动”的任务保持原状态，
                # 服务恢复后由 restore() 继续等待窗口，避免重启把定时任务作废。
                if ctx.status not in ("running", "paused", "starting"):
                    continue
                try:
                    self.stop_run(run_id, actor="shutdown", cleanup=True)
                except Exception as exc:
                    self.log.warning("关闭时停止 run %s 失败: %s", run_id, exc)
        try:
            if self._queue is not None:
                self._queue.close()
        except Exception:
            pass
        self.log.info("运行时已停止")

    # ----------------------------------------------------------------- 队列读
    def _reader_loop(self):
        q = self._queue
        last_flush = time.monotonic()
        while not self._stop.is_set():
            try:
                item = q.get(timeout=0.3)
            except queue.Empty:
                item = None
            except (EOFError, OSError):
                break
            if item:
                kind = item[0]
                # 消息末尾携带 run_id（兼容不含 run_id 的旧消息）
                msg_run_id = item[4] if len(item) > 4 else None
                if kind == "units":
                    _, task_id, worker_index, units = item[:4]
                    ctx = self._ctx_by_run(msg_run_id) or self._find_ctx_by_task(task_id)
                    if ctx:
                        task = ctx.tasks.get(task_id)
                        if task:
                            try:
                                task.ingest(units, worker_index)
                            except Exception as exc:
                                self.log.warning("业务单元处理失败: %s", exc)
                elif kind == "progress":
                    _, task_id, worker_index, rows = item[:4]
                    ctx = self._ctx_by_run(msg_run_id) or self._find_ctx_by_task(task_id)
                    if ctx:
                        task = ctx.tasks.get(task_id)
                        if task:
                            task.ingest_progress(rows)
                elif kind == "stat":
                    # 开环注入统计：在途数、丢弃数、超时数、实际下发速率
                    _, task_id, worker_index, payload = item[:4]
                    ctx = self._ctx_by_run(msg_run_id) or self._find_ctx_by_task(task_id)
                    if ctx:
                        task = ctx.tasks.get(task_id)
                        if task:
                            try:
                                task.ingest_stat(payload, worker_index)
                            except Exception as exc:  # noqa: BLE001
                                self.log.warning("统计快照处理失败: %s", exc)
                elif kind == "error":
                    _, task_id, worker_index, detail = item[:4]
                    ctx = self._ctx_by_run(msg_run_id) or self._find_ctx_by_task(task_id)
                    self.log.error("任务 %s 工作进程 %s 异常: %s", task_id, worker_index, detail.get("message"))
                    if ctx:
                        task = ctx.tasks.get(task_id)
                        if task:
                            task.error_code = detail.get("code")
                            task.message = detail.get("message")
                            task.status = "error"
                        self.store.add_event(ctx.run_id, "error", {
                            "task_id": task_id, "worker": worker_index,
                            "code": detail.get("code"), "message": detail.get("message"),
                        }, actor="worker")
            now = time.monotonic()
            if now - last_flush >= 1.0:
                for ctx in self._snapshot_ctxs():
                    for task in ctx.task_list():
                        task.flush_db(self.store)
                last_flush = now

    def _ctx_by_run(self, run_id):
        if not run_id:
            return None
        with self.lock:
            return self.runs.get(run_id)

    def _find_ctx_by_task(self, task_id):
        """仅按 task_id 兜底（兼容不带 run_id 的旧消息）。

        历史运行可能保留同名 task_id（如向导统一生成的 cpu-1），因此只匹配仍在
        活动的上下文；已停止/已完成的运行不参与兜底，避免新运行的业务单元被记到
        历史运行上。
        """
        with self.lock:
            for ctx in self.runs.values():
                if task_id in ctx.tasks and ctx.status in ("running", "paused", "starting"):
                    return ctx
        return None

    def _snapshot_ctxs(self):
        with self.lock:
            return list(self.runs.values())

    # ------------------------------------------------------------------ 主循环
    def _tick_loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:  # 保证常驻不崩溃（NFR-03）
                self.log.error("运行时 tick 异常: %s\n%s", exc, traceback.format_exc()[-1500:])
            self._stop.wait(0.5)

    def _tick(self):
        now = time.time()
        mono = time.monotonic()
        system = self.collector.sample()
        try:
            for ctx in self._snapshot_ctxs():
                # 单个运行的异常不得中断整轮 tick：否则后续运行与
                # _flush_stats 都会被跳过，汇总桶会一直为空。
                try:
                    with ctx.lock:
                        state = self._tick_schedule(ctx, now, mono)
                        if state is not None and state.active:
                            if state.unit_rates:
                                self._tick_rate(ctx, state, now)
                            else:
                                self._tick_utilization(ctx, state, now)
                        self._tick_sample(ctx, system, now, mono)
                        self._tick_control(ctx, system, mono)
                except Exception as exc:                # noqa: BLE001
                    self.log.error("运行 %s 采样/控制异常：%s",
                                   getattr(ctx, "run_id", "?"), exc)
        finally:
            try:
                self._flush_stats(now)
            except Exception as exc:                    # noqa: BLE001
                self.log.warning("刷新统计汇总异常：%s", exc)
            try:
                self._maybe_purge(now)
            except Exception as exc:                    # noqa: BLE001
                self.log.debug("清理过期数据异常：%s", exc)

    def _tick_schedule(self, ctx, now, mono):
        # 创建后的保护期内不处理：状态由 create_run 自己决定，避免竞态
        if mono < getattr(ctx, "guard_until", 0.0):
            return None
        # created（待启动）状态由用户手动启动，调度器不得自动激活
        if ctx.status in ("completed", "stopped", "error", "created"):
            return None
        state = ctx.schedule.state_at(now)
        if state.active:
            if ctx.status in ("scheduled", "pending"):
                self._activate(ctx, state, now)
        elif ctx.status == "running":
            self._deactivate(ctx, state, now)
        elif state.exhausted:
            # 多窗口调度：仅当所有窗口均为绝对时间段且均已越过结束时间时才整体结束；
            # 否则（含每周循环等窗口）保持 scheduled，等待下一次生效窗口自动重新激活。
            # 注意：从未被激活过（例如窗口已全部过期、或服务重启后错过窗口）也在此结束，
            # 避免长期停留在 scheduled 状态、让人误以为“到点会跑”。
            ctx.status = "completed"
            ctx.stopped_at = now_iso()
            self.store.update_run(ctx.run_id, status="completed", end_ts=ctx.stopped_at)
            self.store.add_event(ctx.run_id, "schedule_exit",
                                 {"reason": state.reason, "ever_started": bool(ctx.started_at)},
                                 actor="scheduler")
            self.log.info("[%s] 所有生效时间段均已结束，运行标记为已完成（曾启动=%s）",
                          ctx.run_id, bool(ctx.started_at))
        return state

    def _tick_utilization(self, ctx, state, now):
        """按当前生效时间段调整设备平均利用率，并在切换时平滑过渡。

        每个生效时间段可指定 ``utilization``（%）与 ``transition_sec``（秒）。
        切换时利用率按 smoothstep 曲线从上一水平渐变到新水平，避免真实负载突变。
        """
        if not ctx.base_util or ctx.base_util <= 0:
            return
        target = state.utilization if state.utilization is not None else ctx.base_util
        try:
            target = float(target)
        except (TypeError, ValueError):
            target = ctx.base_util
        if abs(target - ctx.util_target) > 1e-6:
            ctx.util_target = target
            ctx.trans_from = ctx.applied_util
            ctx.trans_start = now
            try:
                ctx.trans_dur = max(0, int(state.transition_sec or 0))
            except (TypeError, ValueError):
                ctx.trans_dur = 0
            if ctx.trans_dur:
                self.log.info("[%s] 生效时间段切换：利用率 %.1f%% → %.1f%%，%d 秒平滑过渡",
                              ctx.run_id, ctx.trans_from, target, ctx.trans_dur)
        if ctx.trans_dur > 0 and (now - ctx.trans_start) < ctx.trans_dur:
            p = max(0.0, min(1.0, (now - ctx.trans_start) / float(ctx.trans_dur)))
            eased = p * p * (3.0 - 2.0 * p)      # smoothstep：起止平缓、中段变化快
            util = ctx.trans_from + (ctx.util_target - ctx.trans_from) * eased
        else:
            util = ctx.util_target
        if abs(util - ctx.applied_util) < 0.01:
            return
        ctx.applied_util = util
        for task in ctx.task_list():
            if task.status in ("running", "paused"):
                try:
                    task.apply_utilization(util, ctx.base_util)
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("[%s/%s] 应用分时段利用率失败: %s", ctx.run_id, task.task_id, exc)

    def _tick_rate(self, ctx, state, now):
        """按当前生效时间段下发各类型业务单元的加载速度（个/秒）。

        新版向导中每个生效时间段直接给出速率（低 / 中 / 高档建议值），
        这里把速率原样下发，不再经过“利用率 → 速率”的折算；
        切换窗口时按 ``transition_sec`` 做 smoothstep 平滑，避免真实负载突变。
        """
        rates = dict(state.unit_rates or {})
        sig = (state.window_key or "-", tuple(sorted(rates.items())))
        if ctx.rate_sig != sig:
            ctx.rate_sig = sig
            ctx.rate_targets = {}
            for task in ctx.task_list():
                if task.status not in ("running", "paused"):
                    continue
                target = rates.get(task.load_type)
                if not target or target <= 0:
                    target = task.base_unit_rate()
                if target and target > 0:
                    ctx.rate_targets[task.task_id] = float(target)
            ctx.rate_from = {}
            for task in ctx.task_list():
                try:
                    ctx.rate_from[task.task_id] = float((task.target or {}).get("unit_rate") or 0)
                except (TypeError, ValueError):
                    ctx.rate_from[task.task_id] = 0.0
            ctx.rate_start = now
            try:
                ctx.rate_dur = max(0, int(state.transition_sec or 0))
            except (TypeError, ValueError):
                ctx.rate_dur = 0
            if ctx.rate_dur:
                self.log.info("[%s] 生效时间段切换：业务单元加载速度 %s，%d 秒平滑过渡",
                              ctx.run_id,
                              "，".join("%s=%s 个/秒" % (k, rates[k]) for k in sorted(rates)),
                              ctx.rate_dur)
        if not ctx.rate_targets:
            return
        if ctx.rate_dur > 0 and (now - ctx.rate_start) < ctx.rate_dur:
            p = max(0.0, min(1.0, (now - ctx.rate_start) / float(ctx.rate_dur)))
            eased = p * p * (3.0 - 2.0 * p)
        else:
            eased = 1.0
        for task in ctx.task_list():
            if task.status not in ("running", "paused"):
                continue
            want = ctx.rate_targets.get(task.task_id)
            if not want:
                continue
            start = ctx.rate_from.get(task.task_id, want)
            value = start + (want - start) * eased if eased < 1.0 else want
            try:
                task.apply_unit_rate(value)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("[%s/%s] 应用分时段加载速度失败: %s", ctx.run_id, task.task_id, exc)

    def _activate(self, ctx, state, now):
        started = []
        # 网络服务端先于客户端启动：客户端启动时会做端口可达性检查，
        # 若服务端尚未 bind 会被判成"目标不可达"（同一运行里两个任务几乎同时启动）。
        tasks = sorted(ctx.task_list(), key=lambda t: 0 if (
            t.load_type == "network" and str(t.target.get("role") or "") == "server") else 1)
        for task in tasks:
            if not task.cfg.get("enabled", True):
                continue
            if task.status in ("running", "paused"):
                continue
            try:
                task.start()
                started.append(task.task_id)
                self.store.update_task(self._task_row_id(ctx, task.task_id),
                                       status="running", started_at=now_iso(), error_code=None)
                self.store.add_event(ctx.run_id, "task_start",
                                     {"task_id": task.task_id, "workers": task.worker_count},
                                     actor="scheduler")
            except LoadsimError as exc:
                task.status = "error"
                task.error_code = exc.code
                task.message = exc.message
                self.store.update_task(self._task_row_id(ctx, task.task_id),
                                       status="error", error_code=exc.code, message=exc.message)
                self.store.add_event(ctx.run_id, "error",
                                     {"task_id": task.task_id, "code": exc.code, "message": exc.message},
                                     actor="scheduler")
                self.log.error("任务 %s 启动失败: %s", task.task_id, exc)
        ctx.status = "running"
        ctx.window_key = state.window_key
        ctx.started_at = ctx.started_at or now_iso()
        self.store.update_run(ctx.run_id, status="running", start_ts=ctx.started_at)
        self.store.add_event(ctx.run_id, "schedule_enter",
                             {"window": state.window_key, "tasks": started, "reason": state.reason},
                             actor="scheduler")
        self.audit.record("run_start", ctx.run_id, {"tasks": started, "window": state.window_key})

    def _deactivate(self, ctx, state, now):
        for task in ctx.task_list():
            if task.status in ("running", "paused"):
                task.stop(cleanup=True)
                self.store.update_task(self._task_row_id(ctx, task.task_id),
                                       status="inactive", stopped_at=now_iso(), actual=task.get_status())
                self.store.add_event(ctx.run_id, "task_stop", {"task_id": task.task_id}, actor="scheduler")
        # 多窗口：除非所有窗口都已过期，否则退出后保持 scheduled 等待下一次窗口；
        # 仅当全部窗口均为绝对时间段且均越过结束时间（state.exhausted）才整体完成。
        if state.exhausted:
            ctx.status = "completed"
            ctx.stopped_at = now_iso()
            self.store.update_run(ctx.run_id, status="completed", end_ts=ctx.stopped_at)
        else:
            ctx.status = "scheduled"
            self.store.update_run(ctx.run_id, status="scheduled")
        try:
            self.flush_rollups(ctx.run_id, now)
        except Exception as exc:                            # noqa: BLE001
            self.log.debug("退出窗口时刷新曲线汇总失败：%s", exc)
        self.store.add_event(ctx.run_id, "schedule_exit", {"reason": state.reason}, actor="scheduler")
        self.log.info("[%s] 退出生效窗口，任务已停止（%s）", ctx.run_id, state.reason)

    def _smooth_system(self, system, interval):
        """对连续型系统指标做“3 秒滑动平均”（入库前），返回平滑后的新字典。

        采集仍是每 1 秒一次原始值；窗口按采样间隔折算（默认 3 个采样点）。
        这样存进 samples 表的就是平滑值，概览与运行控制两条实时曲线都不会
        因为单次采样的抖动而出现毛刺。
        """
        if not system:
            return system
        window = max(1, int(round(float(SMOOTH_WINDOW_SEC) / max(1, int(interval)))))
        if window <= 1:
            return system
        out = dict(system)
        for name in SMOOTH_METRICS:
            raw = system.get(name)
            buf = self._smooth_buf.get(name)
            if buf is None:
                buf = self._smooth_buf[name] = deque(maxlen=window)
            if raw is None:
                continue
            try:
                buf.append(float(raw))
            except (TypeError, ValueError):
                continue
            out[name] = round(sum(buf) / len(buf), 3)
        return out

    def _tick_sample(self, ctx, system, now, mono):
        interval = max(RECORD_MIN_INTERVAL,
                       int(ctx.cfg.get("sample_interval_sec") or RECORD_MIN_INTERVAL))
        if now - ctx.last_sample_ts < interval:
            return
        ctx.last_sample_ts = now
        # 网络吞吐的“模拟负载部分”取各负载任务自报的实测速率之和
        # （内核不提供按进程归属的网络计数，用业务侧实测值最贴近真实）
        net_load = 0.0
        task_rows = []
        stats = []
        for task in ctx.task_list():
            if task.status not in ("running", "paused"):
                continue
            m = task.collect_metrics(system)
            try:
                net_load += float(m.get("metrics", {}).get("net_mbps") or 0.0)
            except (TypeError, ValueError):
                pass
            for row in task.sample_rows(system, now):
                if row[5] is None:
                    continue
                task_rows.append(row)
                # 汇总桶只保留“按时段统计”需要的指标，键为业务类型。
                # 业务单元类指标在首个单元完成前采样值为 0（或空），
                # 直接累加会把“近 1 小时平均耗时”拉成 0.00 s，故此类 0 值丢弃。
                if row[3] in self.store.STAT_METRICS:
                    value = float(row[5])
                    if row[3] in ("unit_avg_us", "unit_rate", "latency_avg_ms") and value <= 0:
                        continue
                    stats.append((row[3], task.load_type, value))
        if net_load:
            system = dict(system)
            system["net_load_mbps"] = round(net_load, 3)
            total_net = (system.get("net_rx_mbps") or 0.0) + (system.get("net_tx_mbps") or 0.0)
            system["net_other_mbps"] = round(max(0.0, total_net - net_load), 3)
        self.load_net_mbps = round(net_load, 3)
        system = self._smooth_system(system, interval)
        rows = [(ctx.run_id, None, now, name, None, system.get(name)) for name in SYSTEM_SAMPLE_METRICS]
        rows.extend(task_rows)
        for name in SYSTEM_SAMPLE_METRICS:
            value = system.get(name)
            if value is not None:
                stats.append((name, "system", float(value)))
        write_started = time.monotonic()
        self.store.add_samples(rows)
        self._tick_self(ctx, system, now, time.monotonic() - write_started, len(rows))
        self._tick_freq(ctx, system, now)
        self._accumulate_stats(stats, now)
        # 多分辨率汇总：同一批采样同时累加到 60 / 180 / 3600 秒三级，
        # 曲线按窗口选层级读取，1 周窗口因此不必扫 20 万行原始采样。
        self._accumulate_rollups(ctx.run_id, rows, now)

    def _tick_self(self, ctx, system, now, write_seconds, rows):
        """每分钟落一条“软件自身开销”，供报告附录自证不拖累被测机。

        只记增量与瞬时值：写批次、写耗时、入库行数、进程树 CPU/内存、库体积。
        这些数与业务采样同一时刻、同一事务路径，报告里可以直接和“采样间隔 3 秒”
        对照——例如写入耗时 1.2 ms，占 3 秒采样周期的 0.04%，说明瓶颈不在采集侧。
        """
        acc = self._self_acc.setdefault(ctx.run_id, [0, 0.0, 0, 0.0])
        acc[0] += 1
        acc[1] += max(0.0, float(write_seconds)) * 1000.0
        acc[2] += int(rows or 0)
        if now - acc[3] < SELF_METRIC_SEC:
            return
        span = max(1e-6, now - acc[3]) if acc[3] else SELF_METRIC_SEC
        write_ms = (acc[1] / acc[0]) if acc[0] else None
        rate = (acc[2] / span) if span else None
        cpu = system.get("cpu_load_percent")
        rss = system.get("mem_load_mib")
        pids = system.get("load_pids")
        try:
            size = self.store.db_size_bytes()
        except Exception:                                    # noqa: BLE001
            size = None
        self.store.add_self_metrics([(
            ctx.run_id, now,
            round(write_ms, 3) if write_ms is not None else None,
            acc[2],
            round(rate, 2) if rate is not None else None,
            round(float(cpu), 2) if cpu is not None else None,
            round(float(rss), 1) if rss is not None else None,
            int(pids) if pids is not None else None,
            int(size) if size is not None else None,
        )])
        self._self_acc[ctx.run_id] = [0, 0.0, 0, now]

    def _tick_freq(self, ctx, system, now):
        """逐核主频降采样入库（默认 5 秒一条，压缩存放）。

        同时记录本次采样所用的数据来源（aperf / cpufreq / cpuinfo），
        报告与页面据此说明曲线是"实测值"还是"内核上报的恒定值"。
        """
        values = system.get("per_core_mhz")
        if not values:
            return
        if now - self._freq_last.get(ctx.run_id, 0.0) < FREQ_SAMPLE_SEC:
            return
        self._freq_last[ctx.run_id] = now
        packed = [0 if v is None else min(65535, max(0, int(round(float(v))))) for v in values]
        try:
            blob = zlib.compress(struct.pack("<%dH" % len(packed), *packed), 6)
        except (struct.error, ValueError):
            return
        self.store.add_freq_samples([(ctx.run_id, now, len(packed),
                                      system.get("cpu_mhz_nominal"), blob,
                                      system.get("cpu_mhz_source"))])

    def _accumulate_stats(self, items, now):
        """把采样值累加到 5 分钟汇总桶（供“近 1 小时/12 小时/24 小时/周/月”统计）。"""
        if not items:
            return
        span = self.store.STAT_BUCKET_SEC
        bucket = int(now // span) * span
        acc = self._stat_acc.setdefault(bucket, {})
        for metric, key, value in items:
            cell = acc.get((metric, key))
            if cell is None:
                acc[(metric, key)] = [value, 1]
            else:
                cell[0] += value
                cell[1] += 1

    def _accumulate_rollups(self, run_id, rows, now):
        """把一次采样累加到 60 / 180 / 3600 秒三级汇总（供曲线查询）。

        只写“已经结束的桶”：当前桶还在累积，等下一个桶开始或运行停止时再落库，
        因此写进去的每个格都是完整值，查询侧不需要再考虑尾部半格。
        """
        if not rows:
            return
        levels = self.store.ROLLUP_LEVELS
        for level in levels:
            bucket = int(now // level) * level
            acc = self._rollup_acc.setdefault((run_id, level), {})
            for row in rows:
                metric = row[3]
                target = row[4]
                value = row[5]
                if value is None:
                    continue
                task_key = row[1] or ""
                cell = acc.get((bucket, metric, task_key))
                if cell is None:
                    acc[(bucket, metric, task_key)] = [float(value), 1, float(value), float(value),
                                                       float(now), float(now),
                                                       0.0 if target is None else float(target),
                                                       0 if target is None else 1]
                else:
                    try:
                        v = float(value)
                    except (TypeError, ValueError):
                        continue
                    cell[0] += v
                    cell[1] += 1
                    cell[2] = min(cell[2], v)
                    cell[3] = max(cell[3], v)
                    cell[5] = float(now)
                    if target is not None:
                        cell[6] += float(target)
                        cell[7] += 1
            self._flush_rollups(run_id, level, bucket)

    def _flush_rollups(self, run_id, level, current_bucket):
        """落库所有早于当前桶的汇合格（只有完整桶才写，避免半格被当成最终值）。"""
        acc = self._rollup_acc.get((run_id, level))
        if not acc:
            return
        rows = []
        done = []
        for key in acc:
            bucket, metric, task_key = key
            if bucket >= current_bucket:
                continue
            cell = acc[key]
            rows.append((int(level), run_id, metric, task_key, int(bucket),
                         round(cell[0], 6), int(cell[1]),
                         round(cell[2], 6), round(cell[3], 6),
                         round(cell[4], 3), round(cell[5], 3),
                         round(cell[6], 6), int(cell[7])))
            done.append(key)
        for key in done:
            acc.pop(key, None)
        if not rows:
            return
        try:
            self.store.add_rollup_rows(rows)
        except Exception as exc:                            # noqa: BLE001
            self.log.warning("写入曲线汇总失败（%d 行）：%s", len(rows), exc)
            return
        # 水位线只记“已经落库的最早桶起点”，查询据此判断哪段能走汇总层；
        # 同时记录“已覆盖到哪”（末桶 + 一格），两者之间才允许读汇总——
        # 只记起点的话，回填中途被中断会把没写到的区间误判成有数据。
        earliest = min(r[4] for r in rows)
        covered = max(r[4] for r in rows) + int(level)
        try:
            self.store.set_rollup_from(run_id, level, earliest)
            self.store.set_rollup_covered_to(run_id, level, covered)
        except Exception as exc:                            # noqa: BLE001
            self.log.debug("更新汇总水位线失败：%s", exc)

    def flush_rollups(self, run_id, now=None):
        """运行停止/暂停时把当前桶也落库（否则最后一分钟的数据要等下次运行才可见）。"""
        now = float(now if now is not None else time.time())
        for level in self.store.ROLLUP_LEVELS:
            bucket = int(now // level) * level
            self._flush_rollups(run_id, level, bucket + level)

    def _flush_stats(self, now):
        """把汇总桶写入数据库。

        当前桶也一并写入（用已累加的 partial 值覆盖），这样“近 1 小时 / 24 小时”
        等统计在运行开始一两分钟后就能看到数据，而不必等满一个 5 分钟桶；
        桶结束后再写入最终值并从内存移除。
        """
        if not self._stat_acc:
            return
        if now - self._stat_flush < 60:
            return
        self._stat_flush = now
        span = self.store.STAT_BUCKET_SEC
        current = int(now // span) * span
        rows = []
        for bucket in sorted(self._stat_acc):
            if bucket > current:
                continue
            for (metric, key), (total, count) in self._stat_acc[bucket].items():
                if count:
                    rows.append((metric, key, int(bucket), float(total), int(count)))
            if bucket < current:
                self._stat_acc.pop(bucket, None)
        # 兜底：异常情况下（例如时钟回拨）不要无限增长
        for bucket in [b for b in self._stat_acc if b < current - 6 * 3600]:
            self._stat_acc.pop(bucket, None)
        if rows:
            try:
                self.store.add_stat_buckets(rows)
            except Exception as exc:                        # noqa: BLE001
                # 不再静默丢弃：记录原因，并通过 /stats/history 的 stat_error 字段
                # 反馈到页面，避免“该时段暂无汇总”无从排查。
                self.store.stat_write_error = "%s" % exc
                self.log.warning("写入统计汇总失败（%d 行）：%s", len(rows), exc)

    def _tick_control(self, ctx, system, mono):
        for task in ctx.task_list():
            if task.status not in ("running", "paused"):
                continue
            period = max(1, int(task.control.get("period_sec") or 5))
            last = ctx.last_control_ts.get(task.task_id, 0.0)
            if mono - last < period:
                continue
            ctx.last_control_ts[task.task_id] = mono
            try:
                result = task.control_step(system, mono)
            except Exception as exc:
                self.log.warning("[%s/%s] 控制步失败: %s", ctx.run_id, task.task_id, exc)
                continue
            self.store.update_task(
                self._task_row_id(ctx, task.task_id),
                status=task.status,
                actual=task.get_status(),
                stable=1 if task.stability.stable else 0,
                error_code=task.error_code,
                message=task.message,
            )
            if task.effort >= 0.999 and result.get("actual") is not None \
                    and result.get("target") and result["actual"] < result["target"] * 0.9:
                self.store.add_event(ctx.run_id, "target_limited", {
                    "task_id": task.task_id, "target": result["target"], "actual": result["actual"],
                }, actor="controller")

    def _maybe_purge(self, now):
        if now - self._last_purge < 3600:
            return
        self._last_purge = now
        days = int(self.base.get("retention_days") or 0)
        if days <= 0:
            return
        if getattr(self, "_purging", False):
            return
        # 历史数据可能很大：放到后台线程分批清理，避免阻塞 tick 循环（采样/控制）
        self._purging = True

        def _worker():
            try:
                deleted = self.store.purge_old_data(days)
                if deleted.get("runs"):
                    self.log.info("数据保留清理完成：%s", deleted)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("数据保留清理失败: %s", exc)
            finally:
                self._purging = False

        threading.Thread(target=_worker, name="retention-purge", daemon=True).start()

    # ------------------------------------------------------------------- runs
    def _task_row_id(self, ctx, task_id):
        for row in getattr(ctx, "_task_rows", []):
            if row["task_id"] == task_id:
                return row["id"]
        rows = self.store.get_tasks(ctx.run_id)
        ctx._task_rows = rows
        for row in rows:
            if row["task_id"] == task_id:
                return row["id"]
        return None

    def create_run(self, cfg, note="", auto_start=True, actor="user"):
        run_id = new_id("run")
        cfg = dict(cfg)
        self.store.upsert_scenario(cfg)
        self.store.create_run(run_id, cfg, note=note)
        ctx = RunContext(run_id, cfg, Schedule(cfg.get("schedule") or {}, cfg.get("timezone", "")), self.store)
        for task_cfg in cfg.get("tasks", []):
            row_id = new_id("task")
            self.store.create_task(run_id, row_id, task_cfg["task_id"], task_cfg["type"], task_cfg["target"])
            from .engines.runner import TaskRuntime

            ctx.tasks[task_cfg["task_id"]] = TaskRuntime(
                run_id, task_cfg, cfg, self._queue_obj(), self._mp_ctx, store=self.store)
        ctx._task_rows = self.store.get_tasks(run_id)
        # 先定状态、再登记到 self.runs：调度线程按 0.5 秒一轮扫描，
        # 若先登记后定状态，扫描可能读到默认的 pending 状态、把“待启动”任务提前拉起
        # （表现为 auto_start=False 创建后立刻 running）。
        state = ctx.schedule.state_at()
        # 登记期间先挂一个“调度器不处理”的状态（created），避免 0.5 秒一轮的调度扫描
        # 在状态尚未确定时读到 pending 就把“待启动”任务提前拉起；
        # 真正的状态在本方法末尾按 auto_start 与窗口状态写入。
        ctx.status = "created"
        ctx.guard_until = time.monotonic() + 1.0
        with self.lock:
            self.runs[run_id] = ctx
        self.log.info("[%s] 创建测试任务：场景=%s 名称=%s 任务数=%d auto_start=%s 操作者=%s",
                      run_id, cfg.get("scenario_id"), cfg.get("name"), len(ctx.tasks), auto_start, actor)
        self.store.add_event(run_id, "run_created", {"scenario_id": cfg.get("scenario_id"), "note": note}, actor=actor)
        self.audit.record("run_create", run_id, {"scenario_id": cfg.get("scenario_id")}, actor=actor)

        if auto_start and state.active:
            ctx.status = "pending"
            self._activate(ctx, state, time.time())
        elif auto_start:
            # 需要自动启动但当前不在任何生效窗口内：等待窗口
            ctx.status = "scheduled"
            self.store.update_run(run_id, status="scheduled")
            self.store.add_event(run_id, "schedule_wait", {"reason": state.reason}, actor="scheduler")
        else:
            # 仅创建、不启动：进入「待启动」状态，等待用户显式点击“启动”。
            # created 状态不会被调度 tick 自动激活，避免创建后被时间窗口立即拉起。
            self.store.update_run(run_id, status="created")
            self.store.add_event(run_id, "run_created_wait",
                                 {"reason": "等待手动启动"}, actor=actor)
        return ctx.summary()

    def start_run(self, run_id, actor="user"):
        ctx = self._get_ctx(run_id)
        if ctx.status in ("running", "paused"):
            return ctx.summary()
        if ctx.status in ("stopped", "completed"):
            raise LoadsimError(ErrorCode.RUN_STATE_INVALID, "该 run 已结束，请重新创建", field="run_id")
        state = ctx.schedule.state_at()
        if not state.active:
            ctx.status = "scheduled"
            self.store.update_run(run_id, status="scheduled")
            self.store.add_event(run_id, "schedule_wait", {"reason": state.reason}, actor=actor)
            self.log.info("[%s] 进入等待生效状态：%s（操作者=%s）", run_id, state.reason, actor)
            return ctx.summary()
        self.log.info("[%s] 启动运行（窗口=%s，操作者=%s）", run_id, state.window_key, actor)
        self._activate(ctx, state, time.time())
        self.audit.record("run_start", run_id, {}, actor=actor)
        return ctx.summary()

    def stop_run(self, run_id, actor="user", cleanup=True):
        ctx = self._get_ctx(run_id, allow_missing=True)
        if ctx is None:
            row = self.store.get_run(run_id)
            if not row:
                raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id, field="run_id")
            if row["status"] in ("running", "paused"):
                self.store.update_run(run_id, status="stopped", end_ts=now_iso())
            return {"run_id": run_id, "status": "stopped"}
        with ctx.lock:
            for task in ctx.task_list():
                if task.status in ("running", "paused"):
                    task.stop(cleanup=cleanup)
                    self.store.update_task(self._task_row_id(ctx, task.task_id),
                                           status="stopped", stopped_at=now_iso(), actual=task.get_status())
            ctx.status = "stopped"
            ctx.stopped_at = now_iso()
        self.store.update_run(run_id, status="stopped", end_ts=ctx.stopped_at)
        # 停止前把当前未满的汇总格也落库，报告与曲线立刻能看到最后一段
        try:
            self.flush_rollups(run_id)
        except Exception as exc:                            # noqa: BLE001
            self.log.debug("收尾刷新曲线汇总失败：%s", exc)
        self.store.add_event(run_id, "run_stop", {"actor": actor}, actor=actor)
        self.audit.record("run_stop", run_id, {}, actor=actor)
        try:
            ensure_segments(self.store, ctx.run_id, ctx.cfg, auto=True)
        except Exception as exc:
            self.log.warning("自动聚合段创建失败: %s", exc)
        if self.export_service and (ctx.cfg.get("export") or {}).get("auto_export"):
            for fmt in (ctx.cfg.get("export") or {}).get("formats", ["xlsx", "docx"]):
                self.export_service.submit(run_id, fmt, actor=actor)
        return ctx.summary()

    def delete_run(self, run_id, actor="user"):
        """删除历史测试任务（含其中的业务单元、采样、对比段、事件、导出）。

        运行中 / 已暂停的实例必须先停止，避免边删除边写库。
        """
        ctx = self.runs.get(run_id)
        row = None if ctx else self.store.get_run(run_id)
        status = ctx.status if ctx is not None else (row or {}).get("status")
        if not status:
            raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id, field="run_id")
        if status in ("running", "paused", "starting"):
            raise LoadsimError(ErrorCode.RUN_STATE_INVALID,
                               "测试任务正在运行，请先停止后再删除", field="status")
        if ctx is not None:
            try:
                self.stop_run(run_id, actor=actor, cleanup=True)
            except Exception as exc:  # 已停止的实例清理失败不应阻断删除
                self.log.warning("删除前停止 run %s 失败：%s", run_id, exc)
            with self.lock:
                self.runs.pop(run_id, None)
        counts = self.store.delete_run(run_id)
        self.audit.record("run_delete", run_id, counts, actor=actor)
        self.log.info("已删除测试任务 %s：%s", run_id, counts)
        return {"deleted": run_id, "counts": counts}

    def pause_run(self, run_id, actor="user"):
        ctx = self._get_ctx(run_id)
        if ctx.status not in ("running",):
            raise LoadsimError(ErrorCode.RUN_STATE_INVALID, "只有 running 状态可暂停，当前 %s" % ctx.status)
        with ctx.lock:
            for task in ctx.task_list():
                if task.status == "running":
                    task.pause()
                    self.store.update_task(self._task_row_id(ctx, task.task_id), status="paused")
            ctx.status = "paused"
        self.store.update_run(run_id, status="paused")
        try:
            self.flush_rollups(run_id)
        except Exception as exc:                            # noqa: BLE001
            self.log.debug("暂停时刷新曲线汇总失败：%s", exc)
        self.store.add_event(run_id, "run_pause", {}, actor=actor)
        self.audit.record("run_pause", run_id, {}, actor=actor)
        return ctx.summary()

    def resume_run(self, run_id, actor="user"):
        ctx = self._get_ctx(run_id)
        if ctx.status != "paused":
            raise LoadsimError(ErrorCode.RUN_STATE_INVALID, "只有 paused 状态可恢复，当前 %s" % ctx.status)
        state = ctx.schedule.state_at()
        with ctx.lock:
            for task in ctx.task_list():
                if task.status == "paused":
                    task.resume()
                    self.store.update_task(self._task_row_id(ctx, task.task_id), status="running")
            ctx.status = "running"
        self.store.update_run(run_id, status="running")
        self.store.add_event(run_id, "run_resume", {"window_active": state.active}, actor=actor)
        self.audit.record("run_resume", run_id, {}, actor=actor)
        return ctx.summary()

    def update_targets(self, run_id, patch, actor="user"):
        """FR-06：运行中调整目标；支持全局与 tasks 级补丁。"""
        ctx = self._get_ctx(run_id)
        results = []
        with ctx.lock:
            task_patches = patch.get("tasks") if isinstance(patch, dict) else None
            global_patch = {k: v for k, v in (patch or {}).items() if k not in ("tasks",)}
            if global_patch:
                new_cfg = apply_patch(ctx.cfg, global_patch)
                ctx.cfg.update({k: new_cfg[k] for k in ("sample_interval_sec", "control_interval_sec",
                                                        "aggregate_interval_sec") if k in new_cfg})
                if "schedule" in global_patch:
                    ctx.schedule = Schedule(new_cfg.get("schedule") or {}, new_cfg.get("timezone", ""))
                    ctx.cfg["schedule"] = new_cfg["schedule"]
                self.store.upsert_scenario(ctx.cfg)
                self.store.update_run(run_id, config_json=json.dumps(ctx.cfg, ensure_ascii=False),
                                      config_hash=new_cfg.get("config_hash"))
                results.append({"scope": "scenario", "changed": global_patch})
            if task_patches:
                if not isinstance(task_patches, list):
                    raise LoadsimError(ErrorCode.BAD_REQUEST, "tasks 补丁应为数组", field="tasks")
                for item in task_patches:
                    tid = item.get("task_id")
                    if tid not in ctx.tasks:
                        raise LoadsimError(ErrorCode.TASK_NOT_FOUND, "任务不存在：%s" % tid, field="tasks")
                    patch_body = {k: v for k, v in item.items() if k != "task_id"}
                    res = ctx.tasks[tid].update_target(patch_body)
                    self.store.update_task(self._task_row_id(ctx, tid),
                                           target=ctx.tasks[tid].target,
                                           status=ctx.tasks[tid].status)
                    self.store.add_event(run_id, "target_change",
                                         {"task_id": tid, "changed": res["changed"]}, actor=actor)
                    self.audit.record("target_change", run_id,
                                      {"task_id": tid, "changed": res["changed"]}, actor=actor)
                    results.append({"scope": tid, **res})
        return {"run_id": run_id, "results": results, "summary": ctx.summary()}

    def add_segment(self, run_id, name, start, end, task_id=None, actor="user", auto=False):
        ctx = self._get_ctx(run_id, allow_missing=True)
        if not name:
            raise LoadsimError(ErrorCode.BAD_REQUEST, "对比段名称不能为空", field="name")
        try:
            s_ts = start if isinstance(start, (int, float)) else from_iso(str(start))
            e_ts = end if isinstance(end, (int, float)) else from_iso(str(end))
        except (TypeError, ValueError):
            # 调用方传了 "task" / "now" 之类占位符时要给出 400 与可读提示，
            # 不能让它冒成 500（现场联调时按 500 排查方向会跑偏）
            raise LoadsimError(ErrorCode.BAD_REQUEST,
                               "时间段起止时间格式不正确：%s ~ %s（应为 ISO 时间如 "
                               "2026-11-10T15:00:00 或 epoch 秒）" % (start, end), field="start")
        if e_ts <= s_ts:
            raise LoadsimError(ErrorCode.BAD_REQUEST, "对比段结束时间必须晚于开始时间", field="end")
        seg_id = self.store.add_segment(run_id, name, s_ts, e_ts, task_id=task_id, actor=actor, auto=auto)
        self.store.add_event(run_id, "segment_add",
                             {"segment_id": seg_id, "name": name, "start": to_iso(s_ts), "end": to_iso(e_ts)},
                             actor=actor)
        if ctx:
            self.audit.record("segment_add", run_id, {"segment_id": seg_id, "name": name}, actor=actor)
        return self.store.get_segment(seg_id)

    def delete_segment(self, run_id, seg_id, actor="user"):
        self.store.delete_segment(seg_id)
        self.store.add_event(run_id, "segment_delete", {"segment_id": seg_id}, actor=actor)
        self.audit.record("segment_delete", run_id, {"segment_id": seg_id}, actor=actor)
        return {"deleted": seg_id}

    def get_run_summary(self, run_id):
        ctx = self.runs.get(run_id)
        if ctx:
            return ctx.summary()
        row = self.store.get_run(run_id)
        if not row:
            raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在：%s" % run_id, field="run_id")
        return {
            "run_id": run_id,
            "scenario_id": row["scenario_id"],
            "status": row["status"],
            "host_id": row["host_id"],
            "started_at": row["start_ts"],
            "stopped_at": row["end_ts"],
            "config_hash": row["config_hash"],
            "tasks": [dict(t, target=t["target"], actual=t["actual"]) for t in self.store.get_tasks(run_id)],
            "schedule": (row.get("config") or {}).get("schedule"),
        }

    def list_runs(self, limit=50):
        out = []
        for row in self.store.list_runs(limit=limit):
            ctx = self.runs.get(row["id"])
            if ctx:
                row = dict(row)
                row["status"] = ctx.status
            out.append(row)
        return out

    # ------------------------------------------------------------------ 恢复
    def restore(self):
        """服务重启后恢复运行记录与调度状态（FR-18 / AC-14）。"""
        rows = self.store.active_runs()
        restored = 0
        for row in rows:
            cfg = json.loads(row["config_json"]) if row.get("config_json") else None
            if not cfg:
                continue
            run_id = row["id"]
            if run_id in self.runs:
                continue
            try:
                ctx = RunContext(run_id, cfg, Schedule(cfg.get("schedule") or {}, cfg.get("timezone", "")), self.store)
                from .engines.runner import TaskRuntime

                for task_cfg in cfg.get("tasks", []):
                    ctx.tasks[task_cfg["task_id"]] = TaskRuntime(
                        run_id, task_cfg, cfg, self._queue_obj(), self._mp_ctx, store=self.store)
                ctx._task_rows = self.store.get_tasks(run_id)
                was_created = row.get("status") == "created"
                ctx.status = "created" if was_created else "scheduled"
                ctx.started_at = row.get("start_ts")
                with self.lock:
                    self.runs[run_id] = ctx
                if was_created:
                    # 待启动的测试任务：仅恢复为对象，等待用户手动启动，不自动拉起
                    self.store.add_event(run_id, "restore", {"status": "created"}, actor="system")
                    restored += 1
                    continue
                state = ctx.schedule.state_at()
                if state.active:
                    self._activate(ctx, state, time.time())
                else:
                    ctx.status = "scheduled"
                    self.store.update_run(run_id, status="scheduled")
                self.store.add_event(run_id, "restore", {"window_active": state.active,
                                                          "reason": state.reason}, actor="system")
                restored += 1
            except Exception as exc:
                self.log.error("恢复 run %s 失败: %s", run_id, exc)
                self.store.add_event(run_id, "restore_failed", {"error": str(exc)}, actor="system")
        if restored:
            self.log.info("已恢复 %d 个未完成的 run", restored)
        return restored

    # ------------------------------------------------------------------ 辅助
    def _get_ctx(self, run_id, allow_missing=False):
        with self.lock:
            ctx = self.runs.get(run_id)
        if ctx is None:
            if allow_missing:
                return None
            raise LoadsimError(ErrorCode.RUN_NOT_FOUND, "run 不存在或未在本进程运行：%s" % run_id, field="run_id")
        return ctx

    def task_handles(self, run_id):
        ctx = self._get_ctx(run_id)
        return ctx.tasks

    def status(self):
        return {
            "runs": len(self.runs),
            "active": [ctx.summary() for ctx in self._snapshot_ctxs()],
            "collector": {
                "platform": self.collector.platform,
                "cores": self.collector.cores,
                "partial_metrics": self.collector.partial,
            },
        }
