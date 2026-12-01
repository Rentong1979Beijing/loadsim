"""报告模版与 CPU 主频采集测试。

覆盖：cpu_freq 存取与解码、freq_series 归一化、periodic_stats 单位时间切段、
按模版生成 DOCX、审计记录导出。
"""

import datetime
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.analysis import (freq_latency_correlation, freq_series, freq_stats,
                              periodic_stats, report_segments, utilization_series)
from loadsim.exporters.service import ExportService
from loadsim.store import Store
from loadsim.util import to_iso

HOUR = 3600
BASE_TS = 1793700000.0          # 固定基准时间，避免用例随机器时间漂移
OLD_TS = BASE_TS - 3 * HOUR     # 测试开始时间（取整点前 3 小时）
TZ_CN = datetime.timezone(datetime.timedelta(hours=8), "Asia/Shanghai")


def _local(ts):
    """测试期望值：按 Asia/Shanghai 格式化（与报告里 Asia/Shanghai 场景一致）。"""
    return datetime.datetime.fromtimestamp(ts, TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def _config():
    return {
        "scenario_id": "wiz-report-test",
        "name": "报告模版测试",
        "host_id": "localhost",
        "config_hash": "deadbeefcafe0000",
        "timezone": "Asia/Shanghai",
        "sample_interval_sec": 1,
        "control_interval_sec": 5,
        "aggregate_interval_sec": 5,
        "schedule": {
            "windows": [
                {"mode": "always", "unit_rates": {"compute": 8.0, "memory": 2.0},
                 "transition_sec": 5},
            ]
        },
        "tasks": [
            {
                "task_id": "compute-1",
                "type": "compute",
                "target": {"unit_rate": 8.0, "workers": 4, "threads": 1},
                "work_unit": {"unit_ops": 1000000},
                "control": {"period_sec": 5},
            },
            {
                "task_id": "memory-1",
                "type": "memory",
                "target": {"unit_rate": 2.0, "workers": 1, "threads": 2},
                "work_unit": {"unit_bytes": 209715200},
                "control": {"period_sec": 5},
            },
        ],
    }


class ReportDataTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_report_")
        self.store = Store(os.path.join(self.tmp, "loadsim.db"))
        self.run_id = "run-report-1"
        self.store.create_run(self.run_id, _config())
        self.store.update_run(self.run_id, status="completed",
                              start_ts=to_iso(OLD_TS), end_ts=to_iso(BASE_TS))
        self.store.create_task(self.run_id, "row-1", "compute-1", "compute", {"unit_rate": 8.0})
        self.store.create_task(self.run_id, "row-2", "memory-1", "memory", {"unit_rate": 2.0})
        self._seed_units()
        self._seed_samples()
        self._seed_freq()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ 造数
    def _seed_units(self):
        """3 个小时各 60 个计算单元 + 15 个内存单元（每秒 1 个）。"""
        rows = []
        uid = 0
        for hour in range(3):
            for i in range(60):
                uid += 1
                start = OLD_TS + hour * HOUR + i * 60
                rows.append((self.run_id, "compute-1", uid, start, start + 0.4, 400000, 1, 0, 1, None,
                             "localhost", "deadbeefcafe0000"))
            for i in range(15):
                uid += 1
                start = OLD_TS + hour * HOUR + i * 240
                rows.append((self.run_id, "memory-1", uid, start, start + 1.2, 1200000, 1, 0, 1, None,
                             "localhost", "deadbeefcafe0000"))
        self.store.add_work_units(rows)

    def _seed_samples(self):
        rows = []
        for i in range(0, 3 * HOUR, 60):
            ts = OLD_TS + i
            mhz = 3200.0 + (i % 300)
            rows.append((self.run_id, "compute-1", ts, "unit_rate", None, 7.6))
            rows.append((self.run_id, "memory-1", ts, "unit_rate", None, 1.9))
            rows.append((self.run_id, None, ts, "cpu_mhz", None, mhz))
            rows.append((self.run_id, None, ts, "cpu_percent", None, 55.0))
            # 业务单元平均耗时与主频负相关：主频越高，耗时越短（便于验证关联性分析）
            rows.append((self.run_id, "compute-1", ts, "unit_avg_us", None, 1600000000.0 / mhz))
            # 资源占用归因：模拟负载 / 其他程序
            rows.append((self.run_id, None, ts, "cpu_load_percent", None, 30.0))
            rows.append((self.run_id, None, ts, "cpu_other_percent", None, 25.0))
            rows.append((self.run_id, None, ts, "mem_used_mib", None, 8192.0))
            rows.append((self.run_id, None, ts, "mem_load_mib", None, 3072.0))
            rows.append((self.run_id, None, ts, "mem_other_mib", None, 5120.0))
            rows.append((self.run_id, None, ts, "io_load_mbps", None, 20.0))
            rows.append((self.run_id, None, ts, "io_other_mbps", None, 5.0))
            rows.append((self.run_id, None, ts, "net_load_mbps", None, 400.0))
            rows.append((self.run_id, None, ts, "net_other_mbps", None, 100.0))
        self.store.add_samples(rows)

    def _seed_freq(self):
        rows = []
        for i in range(0, 3 * HOUR, 30):
            ts = OLD_TS + i
            values = [2000 + (i % 500) + core * 25 for core in range(8)]
            blob = zlib.compress(struct.pack("<8H", *values), 6)
            rows.append((self.run_id, ts, 8, 3800.0, blob))
        self.store.add_freq_samples(rows)

    # ------------------------------------------------------------------ 用例
    def test_freq_series_decode(self):
        data = freq_series(self.store, self.run_id, OLD_TS, BASE_TS)
        self.assertEqual(data["core_count"], 8)
        self.assertGreater(len(data["points"]), 10)
        first = data["points"][0]
        self.assertLessEqual(first["min"], first["avg"])
        self.assertLessEqual(first["avg"], first["max"])
        self.assertAlmostEqual(data["nominal"], 3800.0)
        self.assertEqual(data["unit"], "MHz")

    def test_freq_series_normalized_and_per_core(self):
        data = freq_series(self.store, self.run_id, OLD_TS, BASE_TS,
                           per_core=True, normalized=True)
        self.assertTrue(data["normalized"])
        self.assertEqual(data["unit"], "%")
        self.assertEqual(len(data["core_series"]), 8)
        self.assertLessEqual(max(p["max"] for p in data["points"]), 100.0)
        self.assertGreater(max(p["max"] for p in data["points"]), 40.0)

    def test_freq_series_empty(self):
        data = freq_series(self.store, "run-not-exist", None, None)
        self.assertEqual(data["points"], [])
        self.assertEqual(data["core_count"], 0)

    def test_freq_series_keeps_source_and_window(self):
        """逐核主频要带上数据来源与窗口起止：前端据此标"实测/驱动上报"，图轴按整周期画。"""
        rows = []
        for i in range(0, 600, 5):
            ts = BASE_TS + i
            blob = zlib.compress(struct.pack("<2H", 3000, 3200), 6)
            rows.append((self.run_id, ts, 2, 3800.0, blob, "aperf"))
        self.store.add_freq_samples(rows)
        data = freq_series(self.store, self.run_id, BASE_TS, BASE_TS + 600,
                           per_core=True, normalized=True)
        self.assertEqual(data["source"], "aperf")
        self.assertIn("APERF", data["source_label"])
        self.assertAlmostEqual(data["start_ts"], BASE_TS)
        self.assertAlmostEqual(data["end_ts"], BASE_TS + 600)
        self.assertEqual(data["window_sec"], 600)
        # 归一化分母是标称主频 3800，而不是本时段观测到的最大值
        avg = (3000 + 3200) / 2.0
        self.assertAlmostEqual(data["points"][0]["avg"], round(avg * 100.0 / 3800.0, 2), places=2)

    def test_freq_source_column_migrated(self):
        """1.9.15 之前建的库没有 cpu_freq.source 列，打开时必须自动补上。"""
        import sqlite3

        path = os.path.join(tempfile.mkdtemp(prefix="freq_mig_"), "old.sqlite")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE cpu_freq (run_id TEXT NOT NULL, ts_unix REAL NOT NULL, ts TEXT NOT NULL,"
            " cores INTEGER NOT NULL, nominal REAL, data BLOB NOT NULL)")
        conn.commit()
        conn.close()
        store = Store(path)
        self.addCleanup(store.close)
        cols = [r["name"] for r in store._conn.execute("PRAGMA table_info(cpu_freq)")]
        self.assertIn("source", cols)
        store.add_freq_samples([("run-x", BASE_TS, 1, 3000.0, b"\x00\x00", "cpuinfo")])
        rows = store.query_freq_samples("run-x")
        self.assertEqual(rows[0]["source"], "cpuinfo")

    def test_periodic_stats_hourly(self):
        stats = periodic_stats(self.store, self.run_id, "1h")
        self.assertEqual(stats["unit_sec"], HOUR)
        self.assertEqual(len(stats["periods"]), 3)
        total = 0
        for period in stats["periods"]:
            item = period["tasks"]["compute-1"]
            self.assertEqual(item["count"], 60)
            total += item["count"]
            self.assertAlmostEqual(item["avg_us"], 400000.0, places=0)
            self.assertAlmostEqual(item["throughput"], 60 / 3600.0, places=3)
            # 加载速度取自生效时段的 unit_rates（按业务类型）
            self.assertAlmostEqual(item["rate"], 8.0, places=3)
            self.assertIsNotNone(period["cpu_mhz"])
        self.assertEqual(total, 180)
        self.assertIn("memory-1", stats["periods"][0]["tasks"])

    def test_periodic_stats_custom_range(self):
        stats = periodic_stats(self.store, self.run_id, "24h", OLD_TS, OLD_TS + 2 * HOUR)
        self.assertEqual(len(stats["periods"]), 1)
        item = stats["periods"][0]["tasks"]["compute-1"]
        self.assertEqual(item["count"], 120)      # 仅前两个小时
        self.assertAlmostEqual(stats["unit_sec"], 24 * HOUR)

    def test_docx_template_sections(self):
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(self.run_id, {
            "template": {
                "sections": ["hardware", "config", "periods", "curves_live", "curves_res"],
                "period": "1h",
                "freq": {"per_core": True, "normalized": True},
            }
        })
        self.assertTrue(os.path.exists(path))
        self.assertGreater(os.path.getsize(path), 8000)
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8")
        for text in ("本服务器主要配置情况", "本次模拟负载的配置详情",
                     "分时段业务表现与 CPU 运行主频", "资源利用率实时曲线"):
            self.assertIn(text, xml)

    # ------------------------------ 分时段曲线章节与时间标准（1.9.19 新增）
    def test_report_segments_keep_start_and_merge_when_too_many(self):
        plan = report_segments(OLD_TS, BASE_TS, HOUR, max_segments=24)
        self.assertEqual(plan["count"], 3)
        self.assertEqual(plan["factor"], 1)
        # 段边界从运行开始时刻起切分，第一段起点必须等于测试开始时刻
        self.assertAlmostEqual(plan["segments"][0]["start_unix"], OLD_TS)
        self.assertAlmostEqual(plan["segments"][-1]["end_unix"], BASE_TS)

        week = OLD_TS + 7 * 24 * HOUR
        big = report_segments(OLD_TS, week, HOUR, max_segments=24)
        self.assertLessEqual(big["count"], 24)
        self.assertGreater(big["factor"], 1)
        self.assertAlmostEqual(big["segments"][0]["start_unix"], OLD_TS)
        self.assertAlmostEqual(big["segments"][-1]["end_unix"], week)
        # 合并后每段仍覆盖整数个单位时长
        for seg in big["segments"][:-1]:
            self.assertAlmostEqual(seg["span_sec"], HOUR * big["factor"])

    def test_docx_curve_chapters_are_periodized(self):
        """实时曲线 / 资源利用率两章：每段一张表 + 一张图，且起止时刻写在段头、表题与图注里。"""
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(self.run_id, {
            "template": {"sections": ["curves_live", "curves_res"], "period": "1h"}})
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8")
        text = xml.replace("<w:br/>", "")

        # 三段，每段的起止时刻（Asia/Shanghai）都要出现：段头、表题、图注各一处以上
        for idx in range(3):
            start = OLD_TS + idx * HOUR
            end = start + HOUR
            self.assertIn("第 %d 段  %s ~ %s" % (idx + 1, _local(start), _local(end)), text)
            self.assertIn("第 %d 段系统指标统计（%s ~ %s）" % (idx + 1, _local(start), _local(end)), text)
            self.assertIn("第 %d 段各类资源利用率（%s ~ %s）" % (idx + 1, _local(start), _local(end)), text)
            self.assertIn("第 %d 段各类指标曲线（%s ~ %s）" % (idx + 1, _local(start), _local(end)), text)
            self.assertIn("第 %d 段各类资源利用率曲线（%s ~ %s）"
                          % (idx + 1, _local(start), _local(end)), text)
        self.assertIn("分时段明细", text)
        # 每段两块表 + 两张图：3 段共 6 表 + 全区间 4 表（系统/两任务/利用率/归属）以上
        self.assertGreaterEqual(text.count("<w:tbl>"), 10)
        self.assertGreaterEqual(text.count("<pic:pic"), 12)

    def test_docx_time_standard_follows_run_timezone(self):
        """报告时刻按测试任务实例的时区标注，而不是数据库里的 UTC 串或本机时区。"""
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(self.run_id, {
            "template": {"sections": ["curves_live"], "period": "1h"}})
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8")
        text = xml.replace("<w:br/>", "")
        self.assertIn("Asia/Shanghai（UTC+08:00）", text)
        self.assertIn("时间标准：本章表格与图形的起止时刻", text)
        # 概述表里不能出现原始 UTC ISO 串
        self.assertNotIn(to_iso(OLD_TS), text)
        self.assertIn(_local(OLD_TS), text)
        self.assertIn(_local(BASE_TS), text)

    def test_docx_time_standard_utc_run(self):
        """场景时区为 UTC 时，同一份数据的时间应比东八区早 8 小时。"""
        run_id = "run-report-utc"
        cfg = _config()
        cfg["timezone"] = "UTC"
        cfg["scenario_id"] = "wiz-report-utc"
        self.store.create_run(run_id, cfg)
        self.store.update_run(run_id, status="completed",
                              start_ts=to_iso(OLD_TS), end_ts=to_iso(BASE_TS))
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(run_id, {"template": {"sections": ["curves_live"], "period": "1h"}})
        with zipfile.ZipFile(path) as zf:
            text = zf.read("word/document.xml").decode("utf-8").replace("<w:br/>", "")
        self.assertIn("UTC（UTC+00:00）", text)
        self.assertIn(_local(OLD_TS - 8 * HOUR), text)
        self.assertNotIn(_local(OLD_TS), text)

    def test_docx_all_sections_with_full_speed_freq(self):
        """全章节导出（含主频统计与相关性两章）必须成功。

        1.9.15 的“95% 以上”少转义了一个 %：只要 full_speed_ratio ≥ 80%（满频运行），
        整个 DOCX 导出就抛 unsupported format character —— 用满频数据守住这条路径。
        """
        run_id = "run-report-hi"
        self.store.create_run(run_id, _config())
        self.store.update_run(run_id, status="completed",
                              start_ts=to_iso(OLD_TS), end_ts=to_iso(BASE_TS))
        self.store.create_task(run_id, "row-hi", "compute-1", "compute", {"unit_rate": 8.0})
        rows = []
        for i in range(0, 2 * HOUR, 5):
            blob = zlib.compress(struct.pack("<8H", *([3750] * 8)), 6)
            rows.append((run_id, OLD_TS + i, 8, 3800.0, blob, "aperf"))
        self.store.add_freq_samples(rows)
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(run_id, {})
        self.assertTrue(os.path.exists(path))
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8")
        for text in ("设备 CPU 主频变化情况统计分析",
                     "业务单元平均完成耗时与 CPU 主频关联性分析"):
            self.assertIn(text, xml)

    def test_docx_template_subset(self):
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(self.run_id, {"template": {"sections": ["config"], "period": "1h"}})
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("本次模拟负载的配置详情", xml)
        self.assertNotIn("分时段业务表现与 CPU 运行主频", xml)

    def test_export_audit(self):
        self.store.audit("unit_test", "demo", {"k": 1}, actor="tester")
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        csv_path = service.export_audit("csv", 100)
        self.assertTrue(os.path.exists(csv_path))
        with open(csv_path, "r", encoding="utf-8-sig") as fh:
            text = fh.read()
        self.assertIn("unit_test", text)
        self.assertIn("操作者", text)
        xlsx_path = service.export_audit("xlsx", 100)
        self.assertGreater(os.path.getsize(xlsx_path), 1000)

    def test_delete_run_purges_freq(self):
        self.store.delete_run(self.run_id)
        rows = self.store.query_freq_samples(self.run_id)
        self.assertEqual(rows, [])

    # ---------------------------------------------- 资源占用归因（1.9.14 新增）
    def test_util_series_split_load_and_other(self):
        data = utilization_series(self.store, self.run_id, 3 * HOUR,
                                  OLD_TS + 3 * HOUR, max_points=120,
                                  totals={"mem_total_mib": 16384.0, "net_cap_mbps": 10000.0,
                                          "io_cap_mbps": 1000.0})
        by_key = dict((s["key"], s) for s in data["series"])
        for key in ("cpu", "memory", "cpu_load", "cpu_other", "network_load", "disk_load"):
            self.assertIn(key, by_key)
        self.assertEqual(by_key["cpu_load"]["scope"], "load")
        self.assertEqual(by_key["cpu_other"]["scope"], "other")
        # CPU：负载 30% + 其他 25% = 全机 55%
        self.assertAlmostEqual(by_key["cpu_load"]["avg"], 30.0, places=1)
        self.assertAlmostEqual(by_key["cpu_other"]["avg"], 25.0, places=1)
        self.assertAlmostEqual(by_key["cpu"]["avg"], 55.0, places=1)
        # 内存：3072 + 5120 = 8192 MiB，占 16 GiB 的一半
        self.assertAlmostEqual(by_key["memory_load"]["avg"], 18.75, places=2)
        self.assertAlmostEqual(by_key["memory_other"]["avg"], 31.25, places=2)
        self.assertAlmostEqual(by_key["memory"]["avg"], 50.0, places=2)
        # 网络：400 Mbps 与 100 Mbps 分别占 10 Gbps 带宽
        self.assertAlmostEqual(by_key["network_load"]["avg"], 4.0, places=2)
        self.assertAlmostEqual(by_key["network_other"]["avg"], 1.0, places=2)
        self.assertEqual([s["key"] for s in data["scopes"]], ["all", "load", "other"])

    # ---------------------------------------------- 主频统计与关联性（1.9.14 新增）
    def test_freq_stats(self):
        stats = freq_stats(self.store, self.run_id, OLD_TS, BASE_TS)
        self.assertEqual(stats["core_count"], 8)
        self.assertGreater(stats["sample_count"], 100)
        self.assertLessEqual(stats["min"], stats["avg"])
        self.assertLessEqual(stats["avg"], stats["max"])
        self.assertAlmostEqual(stats["nominal"], 3800.0)
        self.assertIsNotNone(stats["std"])
        self.assertIsNotNone(stats["p95"])
        self.assertGreaterEqual(stats["p95"], stats["p50"])
        self.assertGreaterEqual(stats["p50"], stats["p5"])
        self.assertEqual(len(stats["cores"]), 8)
        # 采样值 2000~2500，标称 3800 → 满频占比应为 0
        self.assertEqual(stats["full_speed_ratio"], 0.0)
        self.assertEqual(len(stats["points"]) > 0, True)

    def test_freq_stats_empty(self):
        stats = freq_stats(self.store, "run-not-exist", None, None)
        self.assertEqual(stats["sample_count"], 0)
        self.assertIsNone(stats["avg"])

    def test_freq_latency_correlation(self):
        corr = freq_latency_correlation(self.store, self.run_id, OLD_TS, BASE_TS, bucket_sec=60)
        self.assertGreaterEqual(corr["count"], 100)
        self.assertIsNotNone(corr["pearson"])
        # 造数里耗时 = 1.6e9 / 主频，与主频强负相关
        self.assertLess(corr["pearson"], -0.3)
        self.assertIsNotNone(corr["slope_ms_per_100mhz"])
        self.assertLess(corr["slope_ms_per_100mhz"], 0)
        self.assertEqual(len(corr["bands"]), 4)
        self.assertGreater(corr["bands"][0]["avg_ms"], corr["bands"][-1]["avg_ms"])
        self.assertIn("相关", corr["verdict"])
        # 指定任务时同样能算
        one = freq_latency_correlation(self.store, self.run_id, OLD_TS, BASE_TS,
                                       bucket_sec=60, task_id="compute-1")
        self.assertLess(one["pearson"], -0.3)

    def test_freq_latency_correlation_no_data(self):
        corr = freq_latency_correlation(self.store, "run-not-exist", None, None)
        self.assertEqual(corr["count"], 0)
        self.assertIsNone(corr["pearson"])

    def test_docx_template_freq_sections(self):
        service = ExportService(self.store, {"data_dir": self.tmp, "export_dir": self.tmp})
        path = service.export_docx(self.run_id, {
            "template": {"sections": ["freq_stats", "freq_corr"], "period": "1h"}
        })
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("设备 CPU 主频变化情况统计分析", xml)
        self.assertIn("业务单元平均完成耗时与 CPU 主频关联性分析", xml)
        self.assertIn("皮尔逊相关系数", xml)
        self.assertIn("主频分档对比", xml)


if __name__ == "__main__":
    unittest.main()
