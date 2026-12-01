"""1.10.0 新增能力的用例：图内中文、报告模版、自身开销附录、角色门禁、队列分离。

对应改进项：
* S-2 角色权限落地（viewer 写操作被拒）
* S-3 报告图内中文（点阵字库与中英混排排版）
* S-4 报告“软件自身开销”附录（self_metrics 落库与成表）
* M-2 作业与导出分队列并发（报告不挡导出、同队列不抢同一条）
* M-4 报告模版配置化（封面字段、自定义文本块、章节启停）
"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import cnfont, reportcfg
from loadsim.analysis import report_segments
from loadsim.auth import AuthManager, hash_password
from loadsim.charts import Canvas, panel_chart, text_width
from loadsim.exporters.service import ExportService
from loadsim.jobs import JobManager
from loadsim.store import Store
from loadsim.util import to_iso

BASE_TS = 1793700000.0
HOUR = 3600
OLD_TS = BASE_TS - 2 * HOUR


def _config():
    return {
        "scenario_id": "wiz-1100-test",
        "name": "1.10.0 用例",
        "host_id": "localhost",
        "config_hash": "cafe110000000000",
        "timezone": "Asia/Shanghai",
        "sample_interval_sec": 3,
        "control_interval_sec": 5,
        "aggregate_interval_sec": 60,
        "schedule": {"windows": [{"mode": "always", "unit_rates": {"compute": 4.0}}]},
        "tasks": [{"task_id": "compute-1", "type": "compute",
                   "target": {"unit_rate": 4.0, "workers": 1, "threads": 1},
                   "work_unit": {"unit_ops": 1000000}, "control": {"period_sec": 5}}],
    }


class _ReportFixture(object):
    """一份最小可出报告的运行数据（2 小时、逐分钟采样、每分钟 1 个业务单元）。"""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_1100_")
        self.store = Store(os.path.join(self.tmp, "loadsim.db"))
        self.run_id = "run-1100"
        self.store.create_run(self.run_id, _config())
        self.store.update_run(self.run_id, status="completed",
                              start_ts=to_iso(OLD_TS), end_ts=to_iso(BASE_TS))
        self.store.create_task(self.run_id, "row-1", "compute-1", "compute", {"unit_rate": 4.0})
        units = []
        for i in range(120):
            start = OLD_TS + i * 60
            units.append((self.run_id, "compute-1", i + 1, start, start + 0.3, 300000, 1, 0, 1,
                          None, "localhost", "cafe110000000000"))
        self.store.add_work_units(units)
        rows = []
        for i in range(0, 2 * HOUR, 60):
            ts = OLD_TS + i
            rows += [
                (self.run_id, None, ts, "cpu_percent", None, 55.0),
                (self.run_id, None, ts, "cpu_mhz", None, 3000.0 + (i % 200)),
                (self.run_id, None, ts, "cpu_load_percent", None, 12.0),
                (self.run_id, None, ts, "cpu_other_percent", None, 43.0),
                (self.run_id, None, ts, "mem_used_mib", None, 8192.0),
                (self.run_id, None, ts, "mem_load_mib", None, 900.0),
                (self.run_id, None, ts, "mem_other_mib", None, 7292.0),
                (self.run_id, "compute-1", ts, "unit_rate", None, 1.0),
                (self.run_id, "compute-1", ts, "unit_avg_us", None, 300000.0),
            ]
        self.store.add_samples(rows)
        # 自检记录（每分钟一条，模拟运行期写入）
        self.store.add_self_metrics([
            (self.run_id, OLD_TS + i * 60, 0.8 + 0.01 * (i % 5), 27, 9.0, 12.5, 240.0, 9,
             50 * 1048576 + i * 1024)
            for i in range(30)
        ])

    def service(self):
        return ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})

    def docx_text(self, options):
        path = self.service().export_docx(self.run_id, options)
        with zipfile.ZipFile(path) as zf:
            return zf.read("word/document.xml").decode("utf-8").replace("<w:br/>", "")

    def cleanup(self):
        try:
            self.store.close()
        except Exception:                                    # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class ChineseChartTest(unittest.TestCase):
    """S-3：图内中文（点阵字库 + 中英混排宽度）。"""

    def test_font_covers_report_labels(self):
        # 报告图里实际用到的中文措辞必须全覆盖，否则图上会出现问号
        labels = ["资源利用率", "模拟负载", "其他程序", "业务单元速率", "平均完成耗时",
                  "第 1 段", "系统指标与业务单元指标", "内存", "磁盘", "网络", "运行主频",
                  "各类资源使用强度", "时刻", "全部资源", "已用", "读取", "写入", "接收", "发送"]
        missing = [ch for text in labels for ch in text
                   if cnfont.is_wide(ch) and not cnfont.has(ch)]
        self.assertEqual(missing, [], "缺字：%s" % "".join(sorted(set(missing))))
        self.assertGreater(cnfont.count(), 100)

    def test_text_width_counts_cjk_as_wide(self):
        self.assertGreater(text_width("内存", 2), text_width("AB", 2))
        self.assertEqual(text_width("", 2), 0)
        # 混排：中文 + 英文 + 数字，宽度应为各段之和
        mixed = text_width("内存 8192 MiB", 2)
        self.assertGreater(mixed, text_width("内存", 2))

    def test_panel_chart_renders_chinese_title(self):
        path = os.path.join(tempfile.mkdtemp(prefix="cnchart_"), "cn.png")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        pts = [(i * 60.0, 40.0 + (i % 5)) for i in range(20)]
        panel_chart(path, "第 1 段  各类资源利用率（%）",
                    [{"title": "CPU 利用率（%）",
                      "series": [{"label": "模拟负载", "points": pts, "color": "blue"}],
                      "y_range": (0, 100)}],
                    x_range=(0, 19 * 60.0), subtitle="统计区间 2026-11-16 09:00 ~ 17:00")
        self.assertTrue(os.path.exists(path))
        self.assertGreater(os.path.getsize(path), 1000)

    def test_canvas_draws_wide_glyph_without_error(self):
        canvas = Canvas(200, 40)
        # 缺字（生僻字）不能抛异常，按问号回退
        canvas.text(4, 4, "内存 8192 MiB 龘", scale=2)
        self.assertGreater(sum(1 for b in canvas.buf if b), 0)

    def test_unknown_wide_char_falls_back(self):
        self.assertFalse(cnfont.has("龘"))
        self.assertTrue(cnfont.is_wide("（"))


class ReportTemplateTest(unittest.TestCase):
    """M-4：报告模版配置化。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tpl_")
        self.path = os.path.join(self.tmp, "report_template.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults_and_roundtrip(self):
        self.assertEqual(reportcfg.load(self.path)["period"], "1h")
        saved = reportcfg.save(self.path, {
            "sections": ["periods", "curves_res"],
            "period": "24h",
            "cover": {"org": "Example Telecom Co., Ltd.", "doc_no": "LS-001",
                      "prepared_by": "张三", "reviewed_by": "李四", "approved_by": "王五"},
            "blocks": [{"after": "end", "title": "结论", "body": "负载稳定。\n无异常。"}],
        })
        self.assertEqual(saved["period"], "24h")
        loaded = reportcfg.load(self.path)
        self.assertEqual(loaded["cover"]["org"], "Example Telecom Co., Ltd.")
        self.assertEqual(len(loaded["blocks"]), 1)
        self.assertEqual(loaded["sections"], ["periods", "curves_res"])

    def test_validation_rejects_and_clamps(self):
        clean, issues = reportcfg.validate({"period": "2h", "sections": [],
                                            "blocks": [{"after": "nowhere", "title": "x"}]})
        self.assertTrue(issues)
        self.assertEqual(clean["period"], "1h")
        # 章节全清空时按“全部章节”处理，不生成只有封面的空报告
        self.assertEqual(len(clean["sections"]), len(reportcfg.SECTION_KEYS))
        # 非法位置回落到“全文末尾”，而不是丢弃整块
        self.assertEqual(clean["blocks"][0]["after"], "end")
        with self.assertRaises(Exception):
            reportcfg.save(self.path, {"period": "bad"})

    def test_merge_prefers_request(self):
        saved = reportcfg.defaults()
        saved["period"] = "12h"
        saved["cover"] = {"org": "自存单位"}
        merged = reportcfg.merge(saved, {"period": "1w", "sections": ["periods"]})
        self.assertEqual(merged["period"], "1w")
        self.assertEqual(merged["sections"], ["periods"])
        # 请求里没带的封面字段保留已保存值
        self.assertEqual(merged["cover"]["org"], "自存单位")

    def test_saved_template_used_by_docx(self):
        fx = _ReportFixture()
        self.addCleanup(fx.cleanup)
        svc = fx.service()
        svc.save_template({
            "sections": ["config", "periods"],
            "period": "1h",
            "cover": {"org": "Example Telecom Co., Ltd.", "doc_no": "LS-2026-011",
                      "prepared_by": "张三", "reviewed_by": "李四", "approved_by": "王五"},
            "blocks": [
                {"after": "cover", "title": "测试目的", "body": "验证高峰期业务承载能力。"},
                {"after": "periods", "title": "分段结论", "body": "两段耗时基本持平。"},
                {"after": "curves_res", "title": "不该出现的块", "body": "该章未勾选。"},
            ],
        })
        text = fx.docx_text({"template": {"sections": ["config", "periods"]}})
        self.assertIn("Example Telecom Co., Ltd.", text)
        self.assertIn("LS-2026-011", text)
        self.assertIn("张三", text)
        self.assertIn("验证高峰期业务承载能力", text)
        self.assertIn("两段耗时基本持平", text)
        # 未勾选的章节，挂在它后面的文本块不应输出
        self.assertNotIn("不该出现的块", text)


class OverheadAppendixTest(unittest.TestCase):
    """S-4：报告“软件自身开销”附录。"""

    def test_appendix_lists_write_cost_and_resources(self):
        fx = _ReportFixture()
        self.addCleanup(fx.cleanup)
        text = fx.docx_text({"template": {"sections": ["config", "overhead"]}})
        self.assertIn("测试软件自身开销与数据规模", text)
        self.assertIn("单批采样写入耗时", text)
        self.assertIn("采样入库速率", text)
        self.assertIn("本软件 CPU 占用", text)
        self.assertIn("自检记录条数", text)
        # 附录里要出现真实数值（写入耗时 0.8~0.84 ms 区间）
        self.assertIn("0.8", text.replace(" ", ""))

    def test_appendix_handles_run_without_self_metrics(self):
        fx = _ReportFixture()
        self.addCleanup(fx.cleanup)
        fx.store._exec("DELETE FROM self_metrics", ())
        text = fx.docx_text({"template": {"sections": ["config", "overhead"]}})
        self.assertIn("测试软件自身开销与数据规模", text)
        self.assertIn("没有留下自检记录", text)
        # 数据规模仍然给出（采样行数、业务单元数）
        self.assertIn("采样记录行数", text)

    def test_appendix_can_be_unchecked(self):
        fx = _ReportFixture()
        self.addCleanup(fx.cleanup)
        text = fx.docx_text({"template": {"sections": ["config"]}})
        self.assertNotIn("测试软件自身开销与数据规模", text)

    def test_self_metrics_table_created_on_old_db(self):
        tmp = tempfile.mkdtemp(prefix="self_mig_")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "old.db")
        store = Store(path)
        self.addCleanup(store.close)
        cols = [r["name"] for r in store._conn.execute("PRAGMA table_info(self_metrics)")]
        for name in ("write_ms", "rows_per_sec", "cpu_percent", "rss_mib", "db_bytes"):
            self.assertIn(name, cols)


class RoleGuardTest(unittest.TestCase):
    """S-2：角色门禁（viewer 只读）。"""

    def _handler_stub(self, users):
        from types import SimpleNamespace

        tmp = tempfile.mkdtemp(prefix="role_")
        self.addCleanup(shutil.rmtree, tmp, True)
        store = Store(os.path.join(tmp, "db.sqlite"))
        self.addCleanup(store.close)
        auth = AuthManager({"users": users}, tmp)
        handler_cls = self._handler_class()
        return SimpleNamespace(ctx=SimpleNamespace(auth=auth, store=store)), handler_cls

    def _handler_class(self):
        from loadsim import api as api_mod

        return api_mod.Handler

    def test_viewer_write_is_rejected(self):
        users = [
            {"username": "admin", "password_hash": hash_password("Admin@12345"), "role": "admin"},
            {"username": "viewer", "password_hash": hash_password("Viewer@12345"), "role": "viewer"},
            {"username": "op", "password_hash": hash_password("Operator@12345"), "role": "operator"},
        ]
        stub, handler_cls = self._handler_stub(users)
        ident = {"username": "viewer", "auth": "session"}
        with self.assertRaises(Exception) as ctx:
            handler_cls._check_role(stub, ident, "POST", "/api/v1/runs")
        self.assertIn("只读账号", str(ctx.exception))
        # 退出登录与改自己的口令仍允许
        handler_cls._check_role(stub, ident, "POST", "/api/v1/auth/logout")
        handler_cls._check_role(stub, ident, "POST", "/api/v1/auth/password")

    def test_operator_and_admin_can_write(self):
        users = [
            {"username": "admin", "password_hash": hash_password("Admin@12345"), "role": "admin"},
            {"username": "op", "password_hash": hash_password("Operator@12345"), "role": "operator"},
        ]
        stub, handler_cls = self._handler_stub(users)
        for name in ("admin", "op"):
            handler_cls._check_role(stub, {"username": name, "auth": "session"},
                                    "POST", "/api/v1/runs")
        # 令牌调用方不受角色限制（脚本 / CI）
        handler_cls._check_role(stub, {"username": "token", "auth": "token"},
                                "DELETE", "/api/v1/runs/x")

    def test_denied_write_is_audited(self):
        users = [{"username": "viewer", "password_hash": hash_password("Viewer@12345"),
                  "role": "viewer"}]
        stub, handler_cls = self._handler_stub(users)
        with self.assertRaises(Exception):
            handler_cls._check_role(stub, {"username": "viewer", "auth": "session"},
                                    "POST", "/api/v1/runs")
        actions = [it["action"] for it in stub.ctx.store.list_audit(20)]
        self.assertIn("permission_denied", actions)


class LaneTest(unittest.TestCase):
    """M-2：报告 / 数据导出 / 对比作业分队列。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lanes_")
        self.store = Store(os.path.join(self.tmp, "db.sqlite"))
        self.service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp,
                                                  "export": {"report_workers": 2,
                                                             "data_workers": 1}})

    def tearDown(self):
        try:
            self.service.shutdown()
        except Exception:                                    # noqa: BLE001
            pass
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lane_status_and_worker_counts(self):
        lanes = {it["lane"]: it for it in self.service.lane_status()}
        self.assertEqual(set(lanes), {"report", "data"})
        self.assertEqual(lanes["report"]["workers"], 2)
        self.assertEqual(lanes["data"]["workers"], 1)
        self.assertIn("docx", lanes["report"]["formats"])
        self.assertIn("xlsx", lanes["data"]["formats"])

    def test_data_lane_skips_pending_report(self):
        """数据队列不会去拿排在队首的 DOCX：这是“报告不挡导出”的关键。"""
        run_id = "run-lane"
        self.store.create_run(run_id, _config())
        exp_report = self.store.add_export(run_id, "docx", None, status="pending", message="排队中")
        exp_data = self.store.add_export(run_id, "csv", None, status="pending", message="排队中")
        claimed = self.service._claim("data")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], exp_data)
        claimed2 = self.service._claim("report")
        self.assertEqual(claimed2["id"], exp_report)
        # 同一条不会被认领两次
        self.assertIsNone(self.service._claim("data"))

    def test_job_lanes_run_in_parallel(self):
        manager = JobManager({"workers": 1, "compare_workers": 2})
        self.addCleanup(manager.shutdown)
        start = threading.Barrier(2, timeout=5)

        def slow(job):
            start.wait()
            time.sleep(0.2)
            return {"ok": True}

        a = manager.submit("compare", None, slow)
        b = manager.submit("compare", None, slow)
        deadline = time.time() + 6
        while time.time() < deadline and not (a.finished() and b.finished()):
            time.sleep(0.05)
        self.assertEqual(a.status, "done")
        self.assertEqual(b.status, "done")
        lanes = {it["lane"]: it for it in manager.lane_status()}
        self.assertEqual(lanes["compare"]["workers"], 2)

    def test_default_and_compare_lanes_are_independent(self):
        manager = JobManager({"workers": 1, "compare_workers": 1})
        self.addCleanup(manager.shutdown)
        gate = threading.Event()
        started = threading.Event()

        def blocker(job):
            started.set()
            gate.wait(5)
            return {"ok": True}

        long_job = manager.submit("compare", None, blocker)
        self.assertTrue(started.wait(5))
        short = manager.submit("report", None, lambda job: {"ok": True})
        deadline = time.time() + 5
        while time.time() < deadline and not short.finished():
            time.sleep(0.05)
        # 对比作业还卡着，另一个队列的作业已经跑完
        self.assertTrue(short.finished())
        self.assertFalse(long_job.finished())
        gate.set()
        deadline = time.time() + 5
        while time.time() < deadline and not long_job.finished():
            time.sleep(0.05)
        self.assertTrue(long_job.finished())


if __name__ == "__main__":
    unittest.main()
