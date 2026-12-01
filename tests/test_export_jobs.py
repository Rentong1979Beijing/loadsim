"""导出任务队列：进度、停止、继续、删除、重启后的僵尸状态清理（1.9.17）。

现场问题：CSV 导出跑着跑着永远停在 running，后面的任务一直 pending；
服务重启后旧记录永远是 running，页面上既不能停也不能删。
"""

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import config as cfgmod
from loadsim.exporters.service import ExportService
from loadsim.store import Store

SCENARIO = {
    "scenario_id": "export-job-001",
    "name": "导出任务测试",
    "timezone": "Asia/Shanghai",
    "tasks": [{"task_id": "cpu-1", "type": "compute",
               "target": {"cpu_util_percent": 50, "workers": 1},
               "work_unit": {"iterations": 1000}}],
}

BASE = 1750000000.0


class ExportJobTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_expjob_")
        self.store = Store(os.path.join(self.tmp, "test.db"))
        self.cfg = cfgmod.validate(SCENARIO)
        self.store.upsert_scenario(self.cfg)
        self.store.create_run("run-e", self.cfg)
        self.store.create_task("run-e", "t1", "cpu-1", "compute", {"unit_rate": 2})
        rows = [("run-e", "cpu-1", i, BASE + i, BASE + i + 1, 200000 + i, 1, 0, 0, None, "h", "c")
                for i in range(400)]
        self.store.add_work_units(rows)
        self.svc = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})

    def tearDown(self):
        try:
            self.svc.shutdown()
        except Exception:                                        # noqa: BLE001
            pass
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait(self, exp_id, want=("done", "failed", "stopped"), timeout=30):
        deadline = time.time() + timeout
        row = None
        while time.time() < deadline:
            row = self.store.get_export(exp_id)
            if row and row["status"] in want:
                return row
            time.sleep(0.05)
        return row

    def test_csv_reports_progress_and_finishes(self):
        exp = self.svc.submit("run-e", "csv", actor="tester")
        # 工作线程可能在 submit 返回前就接手甚至跑完，pending / running / done 都算正常
        self.assertIn(exp["status"], ("pending", "running", "done"))
        done = self._wait(exp["id"])
        self.assertEqual(done["status"], "done", done.get("message"))
        self.assertEqual(done["progress"], 100.0)
        self.assertEqual(done["stage"], "已完成")
        self.assertTrue(os.path.exists(done["path"]))
        with open(done["path"], encoding="utf-8-sig") as fh:
            lines = fh.read().strip().splitlines()
        self.assertEqual(len(lines), 401)                        # 表头 + 400 条

    def test_csv_row_cap_keeps_task_completable(self):
        exp = self.svc.submit("run-e", "csv", actor="tester", options={"max_rows": 50})
        done = self._wait(exp["id"])
        self.assertEqual(done["status"], "done")
        self.assertIn("已导出前 50 条", done["detail"] or "")
        with open(done["path"], encoding="utf-8-sig") as fh:
            self.assertEqual(len(fh.read().strip().splitlines()), 51)

    def test_pending_can_be_stopped_and_resumed(self):
        # 直接造一条排队记录，避免和工作线程抢时序
        exp_id = self.store.add_export("run-e", "csv", None, status="pending")
        stopped = self.svc.cancel(exp_id, actor="tester")
        self.assertEqual(stopped["status"], "stopped")
        resumed = self.svc.resume(exp_id, actor="tester")
        # 工作线程可能已经接手甚至跑完（导出变快后会这样），三种状态都算正常
        self.assertIn(resumed["status"], ("pending", "running", "done"))
        done = self._wait(exp_id)
        self.assertEqual(done["status"], "done")

    def test_interrupted_task_can_be_resumed(self):
        exp_id = self.store.add_export("run-e", "xlsx", None, status="interrupted")
        self.store.update_export(exp_id, message="服务重启中断")
        self.svc.resume(exp_id)
        done = self._wait(exp_id, timeout=60)
        self.assertEqual(done["status"], "done", done.get("message"))

    def test_start_marks_stale_running_as_interrupted(self):
        exp_id = self.store.add_export("run-e", "csv", None, status="running")
        self.store.update_export(exp_id, stage="正在写入 CSV", heartbeat=time.time() - 3600)
        self.svc.start()
        row = self._wait(exp_id, want=("interrupted",), timeout=5)
        self.assertEqual(row["status"], "interrupted")
        self.assertIn("继续", row["message"])

    def test_delete_removes_record_and_file(self):
        exp = self.svc.submit("run-e", "csv")
        done = self._wait(exp["id"])
        path = done["path"]
        self.assertTrue(os.path.exists(path))
        self.svc.delete(exp["id"])
        self.assertIsNone(self.store.get_export(exp["id"]))
        self.assertFalse(os.path.exists(path))

    def test_delete_while_running_is_allowed(self):
        exp = self.svc.submit("run-e", "csv")
        self._wait(exp["id"], want=("running", "done"), timeout=5)
        self.svc.delete(exp["id"])
        self.assertIsNone(self.store.get_export(exp["id"]))


if __name__ == "__main__":
    unittest.main()
