"""任务生命周期测试（1.9.12）：重复启动不得铺出两代工作进程。

现场问题：``start()`` 在 spawn 完所有子进程之后才把 status 置为 running，
调度线程与接口并发调用 ``start()`` 时会各铺一代（64 核机器即 128 个进程），
被覆盖登记的那一代成为孤儿继续注入，实测吞吐成倍虚高于设定值。
"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.engines.runner import TaskRuntime, _child_alive


class _Queue(object):
    """替身队列：生命周期测试不关心业务单元上报。"""

    def put(self, *args, **kwargs):
        return None

    def get(self, *args, **kwargs):
        raise KeyboardInterrupt

    def close(self):
        return None


def _make_task(workers=4):
    task_cfg = {
        "task_id": "net-1", "type": "network", "enabled": True,
        "target": {
            "protocol": "http", "role": "client", "remote_host": "127.0.0.1",
            "remote_port": 9, "connections": 1, "unit_rate": 10.0,
            "workers": workers, "bind_interfaces": [],
        },
        "work_unit": {"unit_reqs": 1},
        "control": {"period_sec": 5, "tolerance": 10},
    }
    scenario_cfg = {"platform": {"resolved_profile": ""}, "work_unit_sample_ratio": 1.0}
    return TaskRuntime("run-1", task_cfg, scenario_cfg, _Queue())


class ConcurrentStartTest(unittest.TestCase):
    def test_concurrent_start_spawns_single_generation(self):
        rt = _make_task(workers=8)
        spawned = []
        lock = threading.Lock()

        def fake_spawn(idx, params=None):
            time.sleep(0.01)                     # 模拟 spawn 的真实耗时
            with lock:
                spawned.append(idx)

        with mock.patch.object(rt, "preflight", return_value=[]), \
                mock.patch.object(rt, "_spawn", side_effect=fake_spawn):
            threads = [threading.Thread(target=rt.start) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(10)

        self.assertEqual(len(spawned), rt.worker_count,
                         "并发 start() 只允许铺一代工作进程，实际 %d 个" % len(spawned))
        self.assertEqual(rt.status, "running")

    def test_start_after_running_is_noop(self):
        rt = _make_task(workers=2)
        spawned = []
        with mock.patch.object(rt, "preflight", return_value=[]), \
                mock.patch.object(rt, "_spawn", side_effect=lambda idx, params=None: spawned.append(idx)):
            rt.start()
            rt.start()
            rt.start()
        self.assertEqual(len(spawned), rt.worker_count)


class StrayReapTest(unittest.TestCase):
    """兜底清理：登记过但还活着的子进程必须能被杀掉。"""

    def setUp(self):
        if not hasattr(os, "fork"):
            self.skipTest("需要 os.fork 支持")
        self.rt = _make_task(workers=2)

    def _fork_sleeper(self):
        pid = os.fork()
        if pid == 0:                              # 子进程：睡 30 秒后自杀
            try:
                time.sleep(30)
            finally:
                os._exit(0)
        return pid

    def test_reap_kills_registered_stray(self):
        pid = self._fork_sleeper()
        self.rt._worker_pids.add(pid)
        try:
            self.assertTrue(_child_alive(pid))
            self.assertEqual(self.rt._reap_strays(), 1)
            self.assertFalse(_child_alive(pid))
        finally:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass

    def test_reap_is_noop_without_strays(self):
        self.assertEqual(self.rt._reap_strays(), 0)

    def test_child_alive_rejects_self_and_bogus(self):
        self.assertFalse(_child_alive(os.getpid()))        # ppid 不是自己
        self.assertFalse(_child_alive(0))
        self.assertFalse(_child_alive(-1))
        self.assertFalse(_child_alive("x"))


class SelfCheckWarnTest(unittest.TestCase):
    """实测超过设定 1.5 倍时要有明确告警，避免再被误判成"限速失效"。"""

    def test_over_rate_warns_once(self):
        rt = _make_task(workers=2)
        rt.status = "running"
        rt.worker_count = 2
        rt.workers = []
        rt.primary_target = 20.0
        rt.actual = {"primary_actual": 60.0}
        for _ in range(4):
            rt._selfcheck_workers(time.monotonic(), 60.0, 20.0, 1.0)
        msgs = [w["message"] for w in rt._warnings]
        self.assertTrue(any("1.5 倍" in m for m in msgs), msgs)
        self.assertEqual(len([m for m in msgs if "1.5 倍" in m]), 1)


if __name__ == "__main__":
    unittest.main()
