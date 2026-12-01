"""轻量异步作业（1.9.17 起，1.10.0 分队列并发）。

用于「多时间段对比」这类需要几十秒的统计：接口立即返回作业号，页面轮询
``/api/v1/jobs/{id}`` 拿到“当前在做什么、做到百分之几”，不再靠前端等 30 秒
然后报“请求超时”。

设计取舍：
* 作业只存内存（对比结果本来就是即时查看、不落库），进程重启后自然消失，
  不会像导出那样在库里留下“永远 running”的僵尸记录；
* **按种类分队列**（1.10.0）：``compare``（多时间段对比）与 ``default`` 各有自己的
  工作线程与排队，两人同时点对比不会互相排队；每个队列的并发度可配，
  默认都是 1——单机 SQLite 上并发太高反而互相抢锁，默认值保守、需要时再调；
* 作业自身带取消标记，长任务在每个时间段之间检查，能及时停下。
"""

import threading
import time
import traceback
import uuid

from .logutil import get_logger

#: 结束的作业在内存中保留的条数（够页面回看，不至于无限增长）
KEEP_FINISHED = 30

#: 作业种类 → 队列。未列出的种类走 default
LANE_OF_KIND = {"compare": "compare"}


def _now():
    return time.time()


def _clamp_workers(value, default=1):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(1, min(4, number))


class Job(object):
    """一个可查询进度的后台任务。"""

    def __init__(self, kind, run_id=None, actor=None, payload=None, lane="default"):
        self.id = "job-%s" % uuid.uuid4().hex[:16]
        self.kind = kind
        self.lane = lane
        self.run_id = run_id
        self.actor = actor
        self.payload = payload or {}
        self.status = "pending"          # pending / running / done / failed / stopped
        self.progress = 0.0
        self.stage = "排队中"
        self.detail = ""
        self.result = None
        self.error = None
        self.created_at = _now()
        self.started_at = None
        self.finished_at = None
        self._cancel = threading.Event()

    # ---------------------------------------------------------------- 进度
    def report(self, progress=None, stage=None, detail=None):
        if progress is not None:
            self.progress = max(0.0, min(100.0, float(progress)))
        if stage is not None:
            self.stage = stage
        if detail is not None:
            self.detail = detail

    def cancel(self):
        self._cancel.set()

    def should_stop(self):
        return self._cancel.is_set()

    def finished(self):
        return self.status in ("done", "failed", "stopped")

    def as_dict(self):
        return {
            "id": self.id,
            "kind": self.kind,
            "lane": self.lane,
            "run_id": self.run_id,
            "status": self.status,
            "progress": round(float(self.progress), 1),
            "stage": self.stage,
            "detail": self.detail,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_sec": round((self.finished_at or _now()) - (self.started_at or self.created_at), 1),
        }


class _Lane(object):
    """一条队列：自己的待办列表、自己的一组工作线程。"""

    def __init__(self, name, workers, runner):
        self.name = name
        self.workers = max(1, int(workers))
        self.runner = runner
        self.queue = []
        self.threads = []
        self.running = 0
        self.lock = threading.RLock()

    def spawn(self, stopping):
        with self.lock:
            self.threads = [t for t in self.threads if t.is_alive()]
            while len(self.threads) < self.workers:
                thread = threading.Thread(target=self._loop, args=(stopping,),
                                          name="job-%s-%d" % (self.name, len(self.threads)),
                                          daemon=True)
                thread.start()
                self.threads.append(thread)

    def _loop(self, stopping):
        while not stopping.is_set():
            item = None
            with self.lock:
                if self.queue:
                    item = self.queue.pop(0)
                    self.running += 1
            if item is None:
                time.sleep(0.2)
                continue
            job, fn = item
            try:
                if job.status != "stopped":
                    self.runner(job, fn)
            finally:
                with self.lock:
                    self.running = max(0, self.running - 1)

    def stats(self):
        with self.lock:
            return {"lane": self.name, "workers": self.workers,
                    "running": self.running, "queued": len(self.queue)}


class JobManager(object):
    """作业登记 + 分队列工作线程。"""

    def __init__(self, concurrency=None):
        self.log = get_logger()
        self._lock = threading.RLock()
        self._jobs = {}
        self._stopping = threading.Event()
        concurrency = concurrency or {}
        self.lanes = {
            "default": _Lane("default", _clamp_workers(concurrency.get("workers")), self._run),
            "compare": _Lane("compare", _clamp_workers(concurrency.get("compare_workers")), self._run),
        }

    # ---------------------------------------------------------------- 提交
    def submit(self, kind, run_id, fn, actor=None, payload=None):
        """fn(job) 在工作线程里执行；返回值作为 job.result。"""
        lane_name = LANE_OF_KIND.get(kind, "default")
        lane = self.lanes[lane_name]
        job = Job(kind, run_id=run_id, actor=actor, payload=payload, lane=lane_name)
        with self._lock:
            self._jobs[job.id] = job
        with lane.lock:
            lane.queue.append((job, fn))
        self._trim()
        lane.spawn(self._stopping)
        return job

    def _trim(self):
        if len(self._jobs) <= KEEP_FINISHED + 10:
            return
        finished = [j for j in self._jobs.values() if j.finished()]
        finished.sort(key=lambda j: j.finished_at or j.created_at)
        for job in finished[:max(0, len(self._jobs) - KEEP_FINISHED)]:
            self._jobs.pop(job.id, None)

    # ---------------------------------------------------------------- 查询
    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return job.as_dict() if job else None

    def list(self, run_id=None, limit=20):
        with self._lock:
            items = [j for j in self._jobs.values() if not run_id or j.run_id == run_id]
            items.sort(key=lambda j: j.created_at, reverse=True)
            return [j.as_dict() for j in items[:limit]]

    def lane_status(self):
        """各队列的工作线程数、排队与在执行数（页面用来说明“为什么不排队了”）。"""
        return [self.lanes[name].stats() for name in ("compare", "default")]

    def cancel(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            if job.status == "pending":
                job.status = "stopped"
                job.stage = "已取消"
                job.finished_at = _now()
            elif job.status == "running":
                job.cancel()
                job.stage = "正在停止"
            return job.as_dict()

    def shutdown(self):
        self._stopping.set()
        for lane in self.lanes.values():
            for thread in list(lane.threads):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    # ---------------------------------------------------------------- 执行
    def _run(self, job, fn):
        job.status = "running"
        job.started_at = _now()
        job.stage = "开始执行"
        self.log.info("作业开始：%s %s run=%s（队列 %s）", job.kind, job.id, job.run_id, job.lane)
        try:
            job.result = fn(job)
            if job.should_stop():
                job.status = "stopped"
                job.stage = "已停止"
            else:
                job.status = "done"
                job.stage = "已完成"
                job.progress = 100.0
        except Exception as exc:                                  # noqa: BLE001
            job.status = "failed"
            job.stage = "执行失败"
            job.error = "%s" % exc
            self.log.error("作业失败：%s %s: %s\n%s", job.kind, job.id, exc,
                           traceback.format_exc()[-1200:])
        finally:
            job.finished_at = _now()
            self._trim()
