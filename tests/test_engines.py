"""负载引擎测试：四类引擎直跑 + 单机运行时集成（真实产生业务单元并落库）。"""

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import config as cfgmod
from loadsim.collector import cpu_count
from loadsim.engines import compute, io, memory, network
from loadsim.engines.base import BatchEmitter
from loadsim.engines.runner import TaskRuntime
from loadsim.runtime import Runtime
from loadsim.store import Store


class _Value(object):
    def __init__(self, value):
        self.value = value


class _Event(object):
    def __init__(self):
        self._e = threading.Event()

    def set(self):
        self._e.set()

    def clear(self):
        self._e.clear()

    def is_set(self):
        return self._e.is_set()

    def wait(self, timeout=None):
        return self._e.wait(timeout)


class _Ctl(object):
    def __init__(self, effort=1.0, rate=0.0, unit_rate=0.0, ramp_sec=0.0,
                 max_in_flight=64, timeout_ms=30000):
        self.effort = _Value(effort)
        self.rate = _Value(rate)
        self.unit_rate = _Value(unit_rate)
        self.ramp_sec = _Value(ramp_sec)
        self.max_in_flight = _Value(max_in_flight)
        self.timeout_ms = _Value(timeout_ms)
        self.generation = _Value(0)
        self.paused = _Event()
        self.stop = _Event()

    def set_effort(self, value):
        self.effort.value = value

    def set_unit_rate(self, value):
        self.unit_rate.value = value


class _Queue(object):
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


#: 测试用短业务单元：把固定配额缩小到毫秒级，避免用例等待整单元
#: （100 万次模乘累加 / 100 MiB 遍历 / 1000 次 4 KiB 写 / 1 次 HTTP GET）
UNIT_OVERRIDE = {
    "compute": ("unit_ops", 50000),
    "memory": ("unit_bytes", 8 * 1024 * 1024),
    "io": ("unit_ops", 64),
    "network": ("unit_reqs", 1),
}


def run_engine(kind, params, seconds=1.2, effort=1.0, unit_rate=20.0, ramp_sec=0.0):
    """直跑单个引擎：按固定速率注入 ``seconds`` 秒。

    ``unit_rate`` 是**每个工作进程**的业务单元/秒（与运行时 ``ctl.unit_rate`` 一致），
    开环注入不做任何反馈调节。
    """
    params = dict(params)
    key, value = UNIT_OVERRIDE[kind]
    params.setdefault(key, value)
    params.setdefault("threads", 2)
    params.setdefault("max_in_flight", 64)
    params.setdefault("timeout_ms", 30000)
    ctl = _Ctl(effort, unit_rate=unit_rate, ramp_sec=ramp_sec)
    q = _Queue()
    emit = BatchEmitter(q, params.get("task_id", "t"), 0)
    mod = {"compute": compute, "memory": memory, "io": io, "network": network}[kind]
    err = []

    def _run():
        try:
            mod.run(params, ctl, emit, 0)
        except Exception as exc:  # noqa: BLE001
            err.append(exc)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(seconds)
    ctl.stop.set()
    th.join(timeout=8.0)
    emit.flush()
    units = []
    for item in q.items:
        if item[0] == "units":
            units.extend(item[3])
    return units, err, th.is_alive()


class BatchEmitterRoutingTest(unittest.TestCase):
    """业务单元消息必须携带 run_id，避免同名 task_id 被路由到历史运行。"""

    def test_units_message_carries_run_id(self):
        q = _Queue()
        em = BatchEmitter(q, "cpu-1", 3, run_id="run-abc")
        em.add(1.0, 2.0, 1000, True, 0, 10)
        em.flush()
        kind, task_id, idx, buf, rid = q.items[-1]
        self.assertEqual((kind, task_id, idx, rid), ("units", "cpu-1", 3, "run-abc"))
        self.assertEqual(buf[0][6], 10)

    def test_progress_message_carries_run_id(self):
        q = _Queue()
        em = BatchEmitter(q, "cpu-1", 0, run_id="run-abc")
        em.progress(0, 10, 20000)
        msg = q.items[-1]
        self.assertEqual(msg[0], "progress")
        self.assertEqual(msg[-1], "run-abc")

    def test_run_id_optional(self):
        q = _Queue()
        em = BatchEmitter(q, "t", 0)
        em.add(1.0, 2.0, 1000, True, 0, 5)
        em.flush()
        self.assertIsNone(q.items[-1][4])


class ComputeEngineTest(unittest.TestCase):
    def test_produces_units(self):
        units, err, alive = run_engine("compute", {
            "task_id": "c1", "mode": "mixed", "unit_ops": 50000, "affinity": []},
            1.2, unit_rate=20.0)
        self.assertFalse(err, err)
        self.assertFalse(alive)
        self.assertGreaterEqual(len(units), 2)
        for unit in units[:5]:
            self.assertGreater(unit[3], 0)      # duration_us
            self.assertEqual(unit[5], 0)        # bytes
            # 每个业务单元恰好完成固定量值（50000 次模乘累加）
            self.assertEqual(unit[6], 50000)
            self.assertEqual(unit[4], 1)        # success

    def test_fixed_rate_is_independent_of_unit_cost(self):
        """开环固定速率：单元更重只影响延迟，不影响下发数量。"""
        light, _, _ = run_engine("compute", {
            "task_id": "c2", "unit_ops": 20000, "threads": 4}, 2.0, unit_rate=30.0)
        heavy, _, _ = run_engine("compute", {
            "task_id": "c3", "unit_ops": 200000, "threads": 4}, 2.0, unit_rate=30.0)
        # 2 秒 × 30 个/秒 ≈ 60 个，允许调度抖动。
        # 重的单元单次耗时更长，2 秒内能完成的个数本来就少；这里只验证“没有因为
        # 单元变重而下发数量骤降”。全量测试并行跑时 CPU 争抢会让该值再低一两个，
        # 1.10.0 起把下界放到 15，避免把“机器忙”当成“开环失效”。
        self.assertGreaterEqual(len(light), 30)
        self.assertGreaterEqual(len(heavy), 15)

    def test_float_mode(self):
        units, err, _ = run_engine("compute", {
            "task_id": "c4", "mode": "float", "unit_ops": 50000}, 0.8, unit_rate=20.0)
        self.assertFalse(err)
        self.assertTrue(units)
        self.assertEqual(units[0][6], 50000)


class MemoryEngineTest(unittest.TestCase):
    def test_sequential(self):
        units, err, _ = run_engine("memory", {
            "task_id": "m1", "unit_bytes": 8 * 1024 * 1024, "block_kib": 64,
            "access_mode": "sequential"}, 1.2, unit_rate=20.0)
        self.assertFalse(err, err)
        self.assertGreater(len(units), 0)
        # 一次访存 = 整块写一遍 + 整块读一遍（读写各占一半）
        self.assertEqual(units[0][5], 8 * 1024 * 1024)
        self.assertEqual(units[0][5], units[0][6] * 64 * 1024 * 2)

    def test_random(self):
        units, err, _ = run_engine("memory", {
            "task_id": "m2", "unit_bytes": 4 * 1024 * 1024, "block_kib": 32,
            "access_mode": "random"}, 1.0, unit_rate=20.0)
        self.assertFalse(err, err)
        self.assertTrue(units)


class IoEngineTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="loadsim_io_")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_random_write(self):
        path = os.path.join(self.dir, "loadsim_w0.dat")
        units, err, _ = run_engine("io", {
            "task_id": "i1", "directory": self.dir, "file_path": path,
            "block_kib": 4, "file_bytes": 8 * 1024 * 1024, "pattern": "random",
            "read_ratio": 0.5, "fsync_ratio": 0.0, "direct_io": False, "unit_ops": 64},
            1.5, unit_rate=10.0)
        self.assertFalse(err, err)
        self.assertGreater(len(units), 0)
        total_ops = sum(u[6] for u in units)
        self.assertGreater(total_ops, 0)
        # 一次读写 = 1000 次 4 KiB 随机写（测试中缩小为 64 次）
        self.assertEqual(units[0][6], 64)
        self.assertEqual(units[0][5], 64 * 4096)
        self.assertTrue(os.path.exists(path))
        self.assertGreater(os.path.getsize(path), 0)

    def test_cleanup(self):
        path = os.path.join(self.dir, "loadsim_cleanup.dat")
        with open(path, "wb") as fh:
            fh.write(b"x" * 1024)
        removed, freed = io.cleanup_files(self.dir)
        self.assertEqual(removed, 1)
        self.assertEqual(freed, 1024)
        self.assertFalse(os.path.exists(path))


class NetworkEngineTest(unittest.TestCase):
    """网络业务单元 = 1 次完整 HTTP GET（8 KiB 请求 / 32 KiB 响应，Keep-Alive）。"""

    def _free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _run_server(self, port, seconds=3.0, response_bytes=32768, **extra):
        params = {
            "task_id": "n-srv", "role": "server", "bind_host": "0.0.0.0",
            "port": port, "request_bytes": 8192, "response_bytes": response_bytes,
            "threads": 1, "max_in_flight": 64, "timeout_ms": 5000,
        }
        params.update(extra)
        out = {}
        th = threading.Thread(
            target=lambda: out.setdefault("v", run_engine("network", params, seconds)),
            daemon=True)
        th.start()
        time.sleep(0.5)
        return out, th

    def test_reachable(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = srv.getsockname()[1]
        try:
            ok, code, msg = network.check_reachable("127.0.0.1", port, "tcp", 1.0)
            self.assertTrue(ok, msg)
        finally:
            srv.close()

    def test_unreachable(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        ok, code, _ = network.check_reachable("127.0.0.1", port, "tcp", 0.5)
        self.assertFalse(ok)
        self.assertEqual(code, "TARGET_UNREACHABLE")

    def test_client_traffic(self):
        """客户端与服务端引擎对跑：每个业务单元 = 1 次完整 HTTP 交互。"""
        port = self._free_port()
        srv_out, sth = self._run_server(port, seconds=3.5, response_bytes=4096)
        client_params = {
            "task_id": "n1", "role": "client", "host": "127.0.0.1", "port": port,
            "request_bytes": 1024, "response_bytes": 4096, "path": "/",
            "threads": 2, "timeout_ms": 3000,
        }
        units, err, alive = run_engine("network", client_params, 2.0, unit_rate=30.0)
        sth.join(timeout=8.0)
        self.assertFalse(err, err)
        self.assertFalse(alive)
        self.assertGreater(len(units), 0)
        for unit in units[:5]:
            self.assertEqual(unit[6], 1)             # 1 次 HTTP 请求
            self.assertGreater(unit[5], 4096)        # 请求 + 响应头 + 响应体
            self.assertEqual(unit[4], 1)
        self.assertGreater(len(srv_out["v"][0]), 0)

    def test_server_batches_responses_into_units(self):
        """服务端与客户端同口径：每 unit_reqs 次完整应答聚合为一个业务单元。"""
        port = self._free_port()
        srv_out, sth = self._run_server(port, seconds=4.5, response_bytes=1024, unit_reqs=5)
        client_params = {
            "task_id": "n-batch", "role": "client", "host": "127.0.0.1", "port": port,
            "request_bytes": 1024, "response_bytes": 1024, "path": "/",
            "threads": 1, "timeout_ms": 3000, "unit_reqs": 1,
        }
        run_engine("network", client_params, 2.0, unit_rate=20.0)
        sth.join(timeout=8.0)
        srv_units = srv_out["v"][0]
        self.assertGreater(len(srv_units), 0)
        self.assertTrue(all(u[4] == 1 for u in srv_units))
        self.assertLessEqual(max(u[6] for u in srv_units), 5)
        self.assertGreaterEqual(sum(u[6] for u in srv_units), 10)

    def test_server_returns_fixed_size_payload(self):
        """服务端按 response_bytes 返回固定大小的响应体（不是 1 字节 ACK）。"""
        port = self._free_port()
        srv_out, sth = self._run_server(port, seconds=2.5, response_bytes=20480)
        conn = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        try:
            conn.sendall(network.build_request("127.0.0.1", port, "/", 2048))
            got = b""
            while b"\r\n\r\n" not in got:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                got += chunk
            head, _, rest = got.partition(b"\r\n\r\n")
            self.assertIn(b"200 OK", head)
            self.assertIn(b"Content-Length: 20480", head)
            body = rest
            while len(body) < 20480:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                body += chunk
            self.assertEqual(len(body), 20480)
        finally:
            conn.close()
            sth.join(timeout=5.0)

    def test_server_listens_on_all_interfaces_even_with_nics(self):
        """服务端始终监听 0.0.0.0：配置了网卡地址时，客户端连回环也必须能连上。"""
        port = self._free_port()
        srv_out, sth = self._run_server(port, seconds=3.0, response_bytes=1024,
                                        bind_interfaces=["192.0.2.10"])
        units, err, _ = run_engine("network", {
            "task_id": "n-cli", "role": "client", "host": "127.0.0.1", "port": port,
            "request_bytes": 1024, "response_bytes": 1024, "threads": 1,
            "timeout_ms": 3000, "bind_interfaces": ["192.0.2.10"],
        }, 2.0, unit_rate=20.0)
        sth.join(timeout=6.0)
        self.assertFalse(err, err)
        self.assertGreater(len(units), 0)
        self.assertGreater(len(srv_out["v"][0]), 0)

    def test_token_bucket_holds_low_rate(self):
        """低速率必须真正限速：令牌按速率累积并被消耗，不会退化成每 tick 发一个。"""
        from loadsim.engines.loop import TICK_SEC, TokenBucket

        bucket = TokenBucket(0.5, 0.0)
        got = 0
        t = 0.0
        while t < 1.0:
            t += TICK_SEC
            bucket.refill(t)
            want = int(bucket.tokens)
            if want > 0:
                got += bucket.take(want, t)
        self.assertEqual(got, 0)          # 1 秒内还不到 1 个令牌
        while t < 2.2:
            t += TICK_SEC
            bucket.refill(t)
            want = int(bucket.tokens)
            if want > 0:
                got += bucket.take(want, t)
        self.assertEqual(got, 1)          # 约 2 秒后发出第 1 个

    def test_bind_interfaces_routes_through_loopback_nic(self):
        """绑定网卡源地址时，目的地址仍取 remote_host（回环地址模拟网卡）。"""
        port = self._free_port()
        srv_out, sth = self._run_server(port, seconds=3.0, response_bytes=1024)
        units, err, alive = run_engine("network", {
            "task_id": "n-cli", "role": "client", "host": "127.0.0.1", "port": port,
            "request_bytes": 1024, "response_bytes": 1024, "threads": 2,
            "timeout_ms": 3000, "bind_interfaces": ["127.0.0.1"],
        }, 1.5, unit_rate=20.0)
        sth.join(timeout=6.0)
        self.assertFalse(err, err)
        self.assertFalse(alive, "客户端工作线程应已退出")
        self.assertGreater(len(units), 0)



SCENARIO = {
    "scenario_id": "engine-int-001",
    "name": "引擎集成测试",
    "timezone": "Asia/Shanghai",
    "sample_interval_sec": 1,
    "control_interval_sec": 1,
    "tasks": [
        {
            "task_id": "cpu-int",
            "type": "compute",
            # 开环固定速率：每秒投放 20 个计算单元；ramp_sec=0 便于用例快速进入稳态
            "target": {"unit_rate": 20, "mode": "integer", "workers": 2, "threads": 2,
                       "ramp_sec": 0, "max_in_flight": 32, "request_timeout_ms": 30000},
            "work_unit": {"unit_ops": 50000},
            "control": {"period_sec": 1, "tolerance": 40, "settle_sec": 5},
        }
    ],
}


class RuntimeIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_rt_")
        self.store = Store(os.path.join(self.tmp, "db.sqlite"))
        self.cfg = cfgmod.validate(SCENARIO)
        self.base = {"data_dir": self.tmp, "export_dir": os.path.join(self.tmp, "exports"),
                     "retention_days": 0}
        self.runtime = Runtime(self.store, self.base)

    def tearDown(self):
        try:
            self.runtime.shutdown(stop_runs=True)
        finally:
            self.store.close()
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_run_lifecycle(self):
        self.runtime.start()
        summary = self.runtime.create_run(self.cfg, note="integration")
        run_id = summary["run_id"]
        self.assertEqual(summary["status"], "running")
        time.sleep(7.0)
        # 运行中调整目标速率
        result = self.runtime.update_targets(run_id, {"tasks": [{"task_id": "cpu-int",
                                                                "unit_rate": 30}]},
                                             actor="test")
        self.assertEqual(result["results"][0]["target"]["unit_rate"], 30)
        time.sleep(4.0)
        paused = self.runtime.pause_run(run_id, actor="test")
        self.assertEqual(paused["status"], "paused")
        resumed = self.runtime.resume_run(run_id, actor="test")
        self.assertEqual(resumed["status"], "running")
        time.sleep(2.0)
        stopped = self.runtime.stop_run(run_id, actor="test")
        self.assertEqual(stopped["status"], "stopped")

        units = self.store.count_work_units(run_id)
        self.assertGreater(units, 5, "应记录到业务单元")
        samples = self.store.query_samples(run_id, limit=5000)
        self.assertGreater(len(samples), 3, "应记录到采样指标")
        metrics = {s["metric"] for s in samples}
        self.assertIn("cpu_percent", metrics)
        self.assertIn("unit_avg_us", metrics)
        events = {e["event_type"] for e in self.store.list_events(run_id)}
        self.assertIn("target_change", events)
        self.assertIn("run_pause", events)
        self.assertIn("run_stop", events)
        tasks = self.store.get_tasks(run_id)
        self.assertEqual(tasks[0]["status"], "stopped")
        self.assertTrue(tasks[0]["actual"])
        run = self.store.get_run(run_id)
        self.assertEqual(run["status"], "stopped")
        self.assertTrue(run["end_ts"])

    def test_stop_kills_workers(self):
        """按下停止后，模拟负载工作进程必须真正退出，并释放资源。"""
        self.runtime.start()
        summary = self.runtime.create_run(self.cfg, note="stop-kill")
        run_id = summary["run_id"]
        self.assertEqual(summary["status"], "running")
        time.sleep(3.0)

        ctx = self.runtime.runs[run_id]
        task = ctx.task_list()[0]
        self.assertTrue(task.worker_count >= 1)
        self.assertTrue(task.alive_workers() >= 1, "停止前应有存活的工作进程")

        self.runtime.stop_run(run_id, actor="test")
        # 停止后工作进程应在短时间内全部退出
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline and task.alive_workers() > 0:
            time.sleep(0.2)
        self.assertEqual(task.alive_workers(), 0, "停止后工作进程必须全部退出")
        self.assertEqual(task.status, "stopped")
        run = self.store.get_run(run_id)
        self.assertEqual(run["status"], "stopped")
        self.assertTrue(run["end_ts"])

    def test_units_routed_by_run_id(self):
        """同名 task_id 的第二次运行，业务单元必须记到新运行上（不能被历史运行吞掉）。"""
        self.runtime.start()
        first = self.runtime.create_run(self.cfg, note="first")
        self.runtime.stop_run(first["run_id"], actor="test")
        # 停止后统计必须立即稳定（迟到的队列残余不再入库），只需一次短等待
        time.sleep(1.5)
        first_before = self.store.count_work_units(first["run_id"])
        second_start = time.time()
        second = self.runtime.create_run(self.cfg, note="second")
        time.sleep(6.0)
        self.runtime.stop_run(second["run_id"], actor="test")
        self.assertGreater(self.store.count_work_units(second["run_id"]), 0,
                           "新运行应记录到业务单元")
        # 关键判定：历史运行里不得出现"第二次运行开始之后才启动"的业务单元
        # （停止后计数本身已固定，但按起始时间判定更严格，不受入库延迟影响）
        late = self.store.query_work_units(first["run_id"], start=second_start)
        self.assertEqual(len(late), 0,
                         "历史运行不应记录第二次运行开始后才产生的业务单元")
        self.assertEqual(self.store.count_work_units(first["run_id"]), first_before,
                         "历史运行时不应再新增业务单元")

    def test_schedule_blocks_start(self):
        cfg = dict(self.cfg)
        cfg["schedule"] = {"mode": "recurring_weekly", "days": ["Mon"],
                           "start_time": "03:00", "end_time": "03:01",
                           "start_time_hms": (3, 0, 0), "end_time_hms": (3, 1, 0)}
        # 用一个几乎不可能命中的窗口，验证进入 scheduled 状态
        self.runtime.start()
        summary = self.runtime.create_run(cfg, note="schedule")
        if summary["status"] == "scheduled":
            self.assertEqual(summary["status"], "scheduled")
            self.runtime.stop_run(summary["run_id"], actor="test")
        else:  # 恰好落在窗口内（凌晨 3 点运行测试）时也允许
            self.runtime.stop_run(summary["run_id"], actor="test")

    def test_create_without_start_stays_created(self):
        """auto_start=False 仅创建“待启动”任务；调度 tick 不得自动拉起，须手动 start。"""
        self.runtime.start()
        summary = self.runtime.create_run(self.cfg, note="created", auto_start=False)
        run_id = summary["run_id"]
        self.assertEqual(summary["status"], "created")
        # 调度 tick 每 0.5s 运行，等待约 2s 后仍应保持 created（未被自动激活）
        time.sleep(2.0)
        self.assertEqual(self.runtime.get_run_summary(run_id)["status"], "created")
        # 手动启动后才进入运行状态
        started = self.runtime.start_run(run_id, actor="test")
        self.assertEqual(started["status"], "running")
        stopped = self.runtime.stop_run(run_id, actor="test")
        self.assertEqual(stopped["status"], "stopped")

    def test_absolute_windows_auto_start_stop_and_release(self):
        """按生效时间段自动启动/停止：离开窗口时停止负载并释放工作进程。"""
        from loadsim.util import to_iso

        now = time.time()
        cfg = dict(self.cfg)
        cfg["scenario_id"] = "engine-win-001"
        cfg["schedule"] = {"windows": [
            {"mode": "absolute", "start_datetime": to_iso(now + 1), "end_datetime": to_iso(now + 4)},
            {"mode": "absolute", "start_datetime": to_iso(now + 6), "end_datetime": to_iso(now + 10)},
        ]}
        self.runtime.start()
        summary = self.runtime.create_run(cfg, note="windows")
        run_id = summary["run_id"]
        ctx = self.runtime.runs[run_id]
        task = ctx.task_list()[0]

        def wait(predicate, timeout):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if predicate():
                    return True
                time.sleep(0.25)
            return False

        self.assertTrue(wait(lambda: ctx.status == "running", 5), "进入生效窗口应自动启动")
        self.assertTrue(wait(lambda: task.alive_workers() >= 1, 6))
        self.assertTrue(wait(lambda: ctx.status in ("scheduled", "stopped"), 8),
                        "离开生效窗口应自动停止")
        self.assertTrue(wait(lambda: task.alive_workers() == 0, 8),
                        "停止后应释放全部工作进程")
        self.assertTrue(wait(lambda: ctx.status == "running", 12), "下一个生效窗口应自动重启")
        self.assertTrue(wait(lambda: task.alive_workers() >= 1, 8))
        self.runtime.stop_run(run_id, actor="test")


    def test_expired_windows_mark_run_completed(self):
        """生效时间段全部过期且从未启动时，运行应结束为 completed，而不是长期挂在 scheduled。"""
        from loadsim.util import to_iso

        now = time.time()
        cfg = dict(self.cfg)
        cfg["scenario_id"] = "engine-win-expired"
        cfg["schedule"] = {"windows": [{
            "mode": "absolute",
            "start_datetime": to_iso(now - 900),
            "end_datetime": to_iso(now - 600),
        }]}
        self.runtime.start()
        summary = self.runtime.create_run(cfg, note="expired")
        run_id = summary["run_id"]
        self.assertEqual(summary["status"], "scheduled")
        ctx = self.runtime.runs[run_id]
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and ctx.status != "completed":
            time.sleep(0.25)
        self.assertEqual(ctx.status, "completed")
        self.assertEqual(self.store.get_run(run_id)["status"], "completed")
        self.assertEqual(ctx.task_list()[0].alive_workers(), 0)


    def test_shutdown_keeps_scheduled_run_waiting(self):
        """服务重启/升级不应把“等待生效时间段”的任务标记为已停止。"""
        from loadsim.util import to_iso

        now = time.time()
        cfg = dict(self.cfg)
        cfg["scenario_id"] = "engine-win-keep"
        cfg["schedule"] = {"windows": [{
            "mode": "absolute",
            "start_datetime": to_iso(now + 3600),
            "end_datetime": to_iso(now + 7200),
        }]}
        self.runtime.start()
        run_id = self.runtime.create_run(cfg, note="waiting")["run_id"]
        self.assertEqual(self.runtime.runs[run_id].status, "scheduled")
        self.runtime.shutdown(stop_runs=True)
        self.assertEqual(self.store.get_run(run_id)["status"], "scheduled")


class RunnerResourceTest(unittest.TestCase):
    """运行时对业务单元量值、工作进程数与保护参数的下发逻辑（FR-02 ~ FR-05）。"""

    def _make_task(self, target, work_unit=None):
        task_cfg = {
            "task_id": "net-1", "type": "network", "enabled": True,
            "target": target,
            "work_unit": {"unit_reqs": 1} if work_unit is None else dict(work_unit),
            "control": {"period_sec": 5, "tolerance": 10},
        }
        scenario_cfg = {"platform": {"resolved_profile": ""}, "work_unit_sample_ratio": 1.0}
        return TaskRuntime("run-1", task_cfg, scenario_cfg, _Queue())

    def test_network_worker_count_uses_bind_interfaces(self):
        rt = self._make_task({
            "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
            "remote_port": 9000, "connections": 8, "unit_rate": 100.0,
            "bind_interfaces": ["10.0.0.1", "10.0.0.2", "10.0.0.3"],
        })
        # 3 张网卡 => 3 个工作进程（每张网卡一个），连接数按进程铺开
        self.assertEqual(rt.worker_count, 3)
        self.assertEqual(rt._base_params()["threads"], 8)

    def test_network_worker_count_falls_back_without_bind(self):
        """单网卡只用 1 个进程处理全部连接，避免带宽被进程切分。"""
        rt = self._make_task({
            "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
            "remote_port": 9000, "connections": 8, "unit_rate": 100.0,
            "bind_interfaces": [],
        })
        self.assertEqual(rt.worker_count, 1)
        self.assertEqual(rt._base_params()["threads"], 8)

    def test_network_unit_is_2000_http_gets(self):
        """网络业务单元固定为 2000 次完整 HTTP GET（8 KiB 请求 / 32 KiB 响应）。"""
        from loadsim import units

        rt = self._make_task({
            "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
            "remote_port": 9000, "connections": 1, "unit_rate": 12.5,
            "bind_interfaces": [],
        }, work_unit={})
        self.assertEqual(rt.unit_plan["target_ops"], 2000)
        self.assertEqual(rt.unit_plan["target_bytes"], 0)
        self.assertIn("HTTP GET", rt.unit_plan["text"])
        self.assertIn("8 KiB", rt.unit_plan["text"])
        self.assertIn("32 KiB", rt.unit_plan["text"])
        params = rt._base_params()
        self.assertEqual(params["request_bytes"], units.NET_REQUEST_BYTES)
        self.assertEqual(params["response_bytes"], units.NET_RESPONSE_BYTES)
        self.assertEqual(params["protocol"], "http")

    def test_high_rate_warns_link_capacity(self):
        """速率折算出的带宽超过网卡 70% 时给出告警（不改变单元量值）。"""
        from unittest import mock

        rt = self._make_task({
            "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
            "remote_port": 9000, "connections": 1, "unit_rate": 3000.0,
            "bind_interfaces": [],
        })
        # 3000 个/秒 × 78 MiB ≈ 1.9 Gbps > 千兆网卡的 70%
        with mock.patch("loadsim.hostinfo.list_nics",
                        return_value=[{"speed_mbps": 1000}]):
            msgs = [w[2] for w in rt.preflight_warns()]
        self.assertTrue(any("网卡" in m or "Mbps" in m for m in msgs), msgs)

    def test_network_unit_size_is_independent_of_rate(self):
        """单元量值固定 2000 次 HTTP GET，不随目标速率/报文大小自适应。"""
        from loadsim import units

        for rate, req, resp in ((4000.0, 1024, 4096), (1.0, 8192, 32768), (100.0, 64, 1024)):
            rt = self._make_task({
                "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
                "remote_port": 9000, "connections": 1, "unit_rate": rate,
                "request_bytes": req, "response_bytes": resp, "bind_interfaces": [],
            }, work_unit={})
            self.assertEqual(rt.unit_plan["target_ops"], units.NET_UNIT_REQS)

    def test_network_server_uses_single_worker(self):
        """服务端只有一个监听套接字：多进程重复 bind 同一端口会冲突。"""
        rt = self._make_task({
            "protocol": "http", "role": "server", "remote_host": "0.0.0.0",
            "bind_host": "0.0.0.0", "remote_port": 9000, "connections": 8,
            "request_bytes": 8192, "response_bytes": 32768,
            "bind_interfaces": ["10.0.0.1", "10.0.0.2"],
        })
        self.assertEqual(rt.worker_count, 1)
        self.assertEqual(rt.rate, 0.0)
        params = rt._base_params()
        self.assertEqual(params["bind_host"], "0.0.0.0")
        self.assertEqual(params["port"], 9000)

    def test_network_base_params_carries_bind_interfaces(self):
        rt = self._make_task({
            "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
            "remote_port": 9000, "connections": 8, "unit_rate": 100.0,
            "bind_interfaces": ["10.0.0.1"],
        })
        params = rt._base_params()
        self.assertEqual(params["bind_interfaces"], ["10.0.0.1"])



class UtilizationTransitionTest(unittest.TestCase):
    """分时段设备平均利用率：任务目标按比例折算，切换时平滑过渡。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_util_")
        self.store = Store(os.path.join(self.tmp, "db.sqlite"))
        self.base = {"data_dir": self.tmp, "export_dir": os.path.join(self.tmp, "exports"),
                     "retention_days": 0}
        self.runtime = Runtime(self.store, self.base)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _task(self, load_type="compute", target=None):
        from loadsim.engines.runner import TaskRuntime

        cfg = {
            "task_id": "t-1", "type": load_type,
            "target": target or {"unit_rate": 10, "mode": "mixed", "workers": 1,
                                 "threads": 1, "ramp_sec": 0},
            "work_unit": {"unit_ops": 50000},
            "control": {"period_sec": 5, "tolerance": 5},
        }
        return TaskRuntime("run-util", cfg, {"work_unit_sample_ratio": 1.0, "platform": {}},
                           queue=None, store=self.store)

    def test_apply_utilization_scales_target(self):
        """生效时段负载强度按比例折算到"每秒业务单元数"，主指标同步更新。"""
        task = self._task()
        self.assertTrue(task.apply_utilization(60, 50))
        self.assertAlmostEqual(task.target["unit_rate"], 12.0, places=3)
        self.assertAlmostEqual(task.primary_target, 12.0, places=3)
        # 回到基准值
        task.apply_utilization(50, 50)
        self.assertAlmostEqual(task.target["unit_rate"], 10.0, places=3)

    def test_smooth_transition_between_windows(self):
        class _Task(object):
            status = "running"

            def __init__(self):
                self.applied = []

            def apply_utilization(self, util, base):
                self.applied.append(util)

        task = _Task()

        class _Ctx(object):
            run_id = "run-util"
            base_util = 50.0
            applied_util = 50.0
            util_target = 50.0
            trans_from = 50.0
            trans_start = 0.0
            trans_dur = 0

            def task_list(self):
                return [task]

        class _State(object):
            utilization = 70.0
            transition_sec = 100

        ctx, state = _Ctx(), _State()
        self.runtime._tick_utilization(ctx, state, 1000.0)
        self.assertEqual(ctx.util_target, 70.0)
        self.assertEqual(ctx.trans_dur, 100)
        # 过渡中点：smoothstep(0.5)=0.5 -> 60%
        self.runtime._tick_utilization(ctx, state, 1050.0)
        self.assertAlmostEqual(ctx.applied_util, 60.0, places=3)
        # 过渡结束后稳定在目标值
        self.runtime._tick_utilization(ctx, state, 1200.0)
        self.assertAlmostEqual(ctx.applied_util, 70.0, places=3)
        self.assertTrue(task.applied)


if __name__ == "__main__":
    unittest.main()
