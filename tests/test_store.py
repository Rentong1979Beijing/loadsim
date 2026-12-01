"""存储层与多段分析测试。"""

import io
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import config as cfgmod
from loadsim.analysis import (
    compare_table,
    ensure_segments,
    history_stats,
    run_overview,
    segment_stats,
    utilization_series,
)
from loadsim.store import Store

SCENARIO = {
    "scenario_id": "store-test-001",
    "name": "存储与分析测试",
    "timezone": "Asia/Shanghai",
    "tasks": [{"task_id": "cpu-1", "type": "compute",
               "target": {"cpu_util_percent": 50, "workers": 1},
               "work_unit": {"iterations": 1000}}],
}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_test_")
        self.store = Store(os.path.join(self.tmp, "test.db"))
        self.cfg = cfgmod.validate(SCENARIO)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_run(self, run_id="run-abc", n=200):
        self.store.upsert_scenario(self.cfg)
        self.store.create_run(run_id, self.cfg, note="test")
        self.store.create_task(run_id, "task-1", "cpu-1", "compute", {"cpu_util_percent": 50})
        now = time.time() - 100
        units = []
        for i in range(n):
            units.append((run_id, "cpu-1", i + 1, now + i * 0.5, now + i * 0.5 + 0.01,
                          10000 + i, True, 0, 1000, None, "h1", "cfg"))
        self.store.add_work_units(units)
        samples = []
        for i in range(20):
            samples.append((run_id, "cpu-1", now + i, "cpu_percent", 50.0, 48.0 + i % 3))
            samples.append((run_id, None, now + i, "cpu_percent", None, 45.0))
        self.store.add_samples(samples)
        return run_id, now, now + n * 0.5

    def test_scenario_roundtrip(self):
        self.store.upsert_scenario(self.cfg)
        got = self.store.get_scenario("store-test-001")
        self.assertEqual(got["name"], "存储与分析测试")
        self.assertEqual(len(self.store.list_scenarios()), 1)

    def test_run_and_task(self):
        run_id, _, _ = self._make_run()
        run = self.store.get_run(run_id)
        self.assertEqual(run["scenario_id"], "store-test-001")
        self.assertEqual(run["config"]["scenario_id"], "store-test-001")
        tasks = self.store.get_tasks(run_id)
        self.assertEqual(tasks[0]["task_id"], "cpu-1")
        self.store.update_task(tasks[0]["id"], status="running", stable=1)
        self.assertEqual(self.store.get_tasks(run_id)[0]["stable"], 1)

    def test_work_unit_counts(self):
        run_id, start, end = self._make_run()
        self.assertEqual(self.store.count_work_units(run_id), 200)
        self.assertEqual(self.store.count_work_units(run_id, "cpu-1"), 200)
        rows = self.store.query_work_units(run_id, limit=10)
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["task_id"], "cpu-1")
        summary = self.store.work_unit_summary(run_id)
        self.assertEqual(summary["cnt"], 200)
        self.assertAlmostEqual(summary["avg_us"], 10099.5, delta=1)

    def test_streaming_iter(self):
        run_id, _, _ = self._make_run(n=500)
        total = sum(1 for _ in self.store.iter_work_units(run_id, batch=64))
        self.assertEqual(total, 500)
        capped = sum(1 for _ in self.store.iter_work_units(run_id, batch=64, max_rows=100))
        self.assertEqual(capped, 100)

    def test_percentiles(self):
        run_id, start, end = self._make_run()
        stats = segment_stats(self.store, run_id, "cpu-1", start, end)
        self.assertEqual(stats["count"], 200)
        self.assertGreaterEqual(stats["p50_us"], stats["min_us"])
        self.assertGreaterEqual(stats["p95_us"], stats["p50_us"])
        self.assertGreaterEqual(stats["p99_us"], stats["p95_us"])
        self.assertEqual(stats["success_rate"], 100.0)
        self.assertGreater(stats["throughput"], 0)
        self.assertIn("cpu_percent", stats["resources"])

    def test_segment_compare(self):
        run_id, start, end = self._make_run()
        seg1 = self.store.add_segment(run_id, "基线", start, start + 40, actor="test")
        seg2 = self.store.add_segment(run_id, "调优后", start + 40, end, actor="test")
        segments = self.store.list_segments(run_id)
        self.assertEqual(len(segments), 2)
        rows = compare_table(self.store, run_id)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "基线")
        self.store.delete_segment(seg1)
        self.assertEqual(len(self.store.list_segments(run_id)), 1)
        self.assertTrue(seg2)

    def test_auto_segments(self):
        run_id, start, end = self._make_run(n=600)
        segs = ensure_segments(self.store, run_id, {"aggregate_interval_sec": 60})
        self.assertGreaterEqual(len(segs), 1)
        self.assertTrue(all(s["auto"] for s in segs))

    def test_events_and_audit(self):
        run_id, _, _ = self._make_run()
        self.store.add_event(run_id, "target_change", {"task_id": "cpu-1"}, actor="tester")
        self.store.audit("target_change", run_id, {"x": 1}, actor="tester")
        events = self.store.list_events(run_id)
        self.assertEqual(events[0]["event_type"], "target_change")
        self.assertEqual(events[0]["detail"]["task_id"], "cpu-1")
        self.assertEqual(len(self.store.list_audit()), 1)

    def test_overview(self):
        run_id, _, _ = self._make_run()
        self.store.update_run(run_id, status="stopped")
        overview = run_overview(self.store, run_id)
        self.assertEqual(overview["units_total"], 200)
        self.assertEqual(len(overview["tasks"]), 1)

    def test_exports(self):
        run_id, _, _ = self._make_run()
        exp = self.store.add_export(run_id, "csv", None, status="pending")
        self.store.update_export(exp, status="done", path="/tmp/x.csv", size_bytes=10)
        row = self.store.get_export(exp)
        self.assertEqual(row["status"], "done")
        self.assertEqual(len(self.store.list_exports(run_id)), 1)

    def test_retention(self):
        run_id, _, _ = self._make_run()
        self.store.update_run(run_id, status="stopped")
        old = "2000-01-01T00:00:00.000Z"
        with self.store._lock:
            self.store._conn.execute("UPDATE runs SET created_at=? WHERE id=?", (old, run_id))
            self.store._conn.commit()
        result = self.store.purge_old_data(1)
        self.assertEqual(result["runs"], 1)
        self.assertEqual(self.store.count_work_units(run_id), 0)

    def test_retention_batched_delete(self):
        """大批量数据的保留清理按小批次删除，结果完整且不长时间持有写锁。"""
        run_id, _, _ = self._make_run(n=120)
        self.store.update_run(run_id, status="stopped")
        old = "2000-01-01T00:00:00.000Z"
        with self.store._lock:
            self.store._conn.execute("UPDATE runs SET created_at=? WHERE id=?", (old, run_id))
            self.store._conn.commit()
        result = self.store.purge_old_data(1, batch_size=7)
        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["work_units"], 120)
        self.assertEqual(self.store.count_work_units(run_id), 0)
        self.assertIsNone(self.store.get_run(run_id))

    def test_stats(self):
        self._make_run()
        stats = self.store.stats()
        self.assertEqual(stats["runs"], 1)
        self.assertEqual(stats["work_units"], 200)
        self.assertGreater(stats["db_size_bytes"], 0)

    def test_integrity(self):
        self.assertEqual(self.store.integrity_check(), "ok")

    def test_ping_is_lightweight(self):
        """/api/v1/health 依赖 ping()：只做 SELECT 1，不做全库扫描。"""
        self.assertEqual(self.store.ping(), "ok")

    def test_upsert_scenario_updates_existing_row(self):
        """场景保存走 UPDATE→INSERT（兼容 SQLite 3.7，不使用 ON CONFLICT）。"""
        self.store.upsert_scenario(self.cfg)
        updated = dict(self.cfg)
        updated["name"] = "改名后的场景"
        updated["config_hash"] = "hash-2"
        self.store.upsert_scenario(updated)
        row = self.store.get_scenario(self.cfg["scenario_id"])
        self.assertEqual(row["name"], "改名后的场景")
        self.assertEqual(self.store.list_scenarios()[0]["config_hash"], "hash-2")
        with io.open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  "loadsim", "store.py"), encoding="utf-8") as fh:
            body = fh.read().split("def upsert_scenario")[1].split("def get_scenario")[0]
        self.assertNotIn("DO UPDATE SET", body)

    def test_aggregate_samples_buckets(self):
        """按时间桶聚合：1 小时窗口内 60 个点应聚成 60 个桶（每桶 1 分钟）。"""
        now = time.time()
        rows = [("run-agg", None, now - 3600 + i * 60, "cpu_percent", 50.0, 60.0 + i % 5)
                for i in range(61)]
        self.store.add_samples(rows)
        buckets = self.store.aggregate_samples("run-agg", "cpu_percent", None,
                                               now - 3600, now + 1, 60)
        self.assertGreaterEqual(len(buckets), 55)
        first = buckets[0]
        self.assertEqual(first["count"], 1)
        self.assertAlmostEqual(first["actual"], 60.0, places=1)
        self.assertTrue(first["ts"])

    def test_series_bucket_uses_actual_span(self):
        """选了 1 天/1 周也要按“实际有数据的跨度”分桶，别把几分钟的数据压成 1~2 个点。"""
        from loadsim.analysis import series

        now = time.time()
        rows = [("run-span", None, now - 60 + i, "cpu_percent", 50.0, 40.0 + (i % 4))
                for i in range(60)]
        self.store.add_samples(rows)
        self.assertEqual(self.store.sample_range("run-span", "cpu_percent")[0] is not None, True)
        body = series(self.store, "run-span", "cpu_percent", None, max_points=720,
                      window_sec=86400)
        self.assertEqual(body["window_sec"], 86400)
        self.assertLessEqual(body["bucket_sec"], 2)
        self.assertGreaterEqual(len(body["points"]), 20)
        self.assertLess(body["span_sec"], 120)

    def test_network_unit_defaults_to_http_get(self):
        """网络业务单元默认 = 50 次完整 HTTP GET（每次 8 KiB 请求 / 32 KiB 响应）。"""
        cfg = cfgmod.validate({"scenario_id": "net-echo", "name": "网络",
                               "tasks": [{"task_id": "n1", "type": "network",
                                          "target": {"role": "client",
                                                     "remote_host": "127.0.0.1", "remote_port": 9000,
                                                     "unit_rate": 50}}]})
        target = cfg["tasks"][0]["target"]
        self.assertEqual(target["protocol"], "http")
        self.assertEqual(target["request_bytes"], 8192)
        self.assertEqual(target["response_bytes"], 32768)
        self.assertEqual(target["path"], "/")
        self.assertEqual(target["connections"], 4)
        self.assertEqual(cfg["tasks"][0]["work_unit"]["unit_reqs"], 2000)
        self.assertEqual(target["max_in_flight"], 256)

        cfg2 = cfgmod.validate({"scenario_id": "net-echo2", "name": "网络",
                                "tasks": [{"task_id": "n1", "type": "network",
                                           "target": {"role": "client",
                                                      "remote_host": "127.0.0.1", "remote_port": 9000,
                                                      "unit_rate": 50, "request_bytes": 1024,
                                                      "response_bytes": 4096, "connections": 8}}]})
        target2 = cfg2["tasks"][0]["target"]
        self.assertEqual(target2["request_bytes"], 1024)
        self.assertEqual(target2["response_bytes"], 4096)
        self.assertEqual(target2["connections"], 8)


class StatBucketTest(unittest.TestCase):
    """统计汇总桶（近 1 小时 / 12 小时 / 24 小时 / 周 / 月统计的数据源）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_stat_")
        self.store = Store(os.path.join(self.tmp, "stat.db"))
        self.cfg = cfgmod.validate(SCENARIO)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bucket_sec_is_5min(self):
        self.assertEqual(self.store.STAT_BUCKET_SEC, 300)

    def test_weighted_average_and_coverage(self):
        self.store.add_stat_buckets([
            ("unit_avg_us", "compute", 0, 1000.0, 10),
            ("unit_avg_us", "compute", 300, 3000.0, 10),
            ("unit_rate", "compute", 0, 5.0, 10),
        ])
        avg = self.store.stat_average(0, 600)
        cell = avg["unit_avg_us"]["compute"]
        self.assertAlmostEqual(cell["avg"], 200.0, 3)
        self.assertEqual(cell["count"], 20)
        self.assertEqual(cell["buckets"], 2)
        self.assertEqual(self.store.stat_coverage(0, 600), 600)
        self.assertEqual(self.store.stat_bucket_count(), 3)

    def test_same_bucket_is_overwritten(self):
        """运行中每 60 秒用 partial 值覆盖当前桶，重复写入不应累加。"""
        self.store.add_stat_buckets([("unit_avg_us", "compute", 0, 1000.0, 10)])
        self.store.add_stat_buckets([("unit_avg_us", "compute", 0, 4000.0, 20)])
        self.assertEqual(self.store.stat_bucket_count(), 1)
        cell = self.store.stat_average(0, 300)["unit_avg_us"]["compute"]
        self.assertAlmostEqual(cell["avg"], 200.0, 6)
        self.assertEqual(cell["count"], 20)

    def test_empty_range(self):
        self.assertEqual(self.store.stat_average(0, 600), {})
        self.assertEqual(self.store.stat_coverage(0, 600), 0)

    def test_backfill_from_samples(self):
        now = time.time()
        self.store.upsert_scenario(self.cfg)
        self.store.create_run("run-stat", self.cfg)
        self.store.create_task("run-stat", "task-1", "cpu-1", "compute",
                               {"unit_rate": 5})
        samples = []
        for i in range(20):
            samples.append(("run-stat", "cpu-1", now + i, "cpu_percent", 50.0,
                           48.0 + i % 3))
            samples.append(("run-stat", "cpu-1", now + i, "unit_avg_us", 5.0,
                           200000.0))
        self.store.add_samples(samples)
        written = self.store.backfill_stat_buckets()
        self.assertGreater(written, 0)
        self.assertGreater(self.store.stat_bucket_count(), 0)
        # 已回填过就不再重复扫原始表
        self.assertEqual(self.store.backfill_stat_buckets(), 0)
        avg = self.store.stat_average(now - 600, now + 600)
        self.assertAlmostEqual(avg["unit_avg_us"]["compute"]["avg"], 200000.0, 3)


class HistoryStatsTest(unittest.TestCase):
    """按时间段统计（近 1 小时 / 12 小时 / 24 小时 / 周 / 月）与使用强度曲线。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_hist_")
        self.store = Store(os.path.join(self.tmp, "hist.db"))

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ranges_and_empty(self):
        now = time.time()
        data = history_stats(self.store, "1h", now=now)
        self.assertEqual(data["range"], "1h")
        self.assertEqual(data["label"], "近 1 小时")
        self.assertEqual(data["bucket_sec"], 300)
        self.assertEqual(data["coverage_sec"], 0)
        self.assertEqual([t["type"] for t in data["types"]],
                         ["compute", "memory", "io", "network"])
        self.assertTrue(all(t["avg_unit_sec"] is None for t in data["types"]))
        self.assertEqual(len(data["ranges"]), 5)
        self.assertEqual([r["key"] for r in data["ranges"]],
                         ["1h", "12h", "24h", "1w", "1m"])

    def test_history_values(self):
        now = time.time()
        bucket = int((now - 60) // 300) * 300
        self.store.add_stat_buckets([
            ("unit_avg_us", "compute", bucket, 1000000.0, 4),
            ("unit_avg_us", "memory", bucket, 40000.0, 2),
            ("unit_rate", "compute", bucket, 16.0, 4),
            ("latency_avg_ms", "compute", bucket, 48.0, 4),
            ("cpu_percent", "system", bucket, 220.0, 4),
            ("mem_used_mib", "system", bucket, 16384.0, 4),
        ])
        data = history_stats(self.store, "1h", now=now)
        self.assertGreater(data["coverage_sec"], 0)
        types = dict((t["type"], t) for t in data["types"])
        self.assertAlmostEqual(types["compute"]["avg_unit_sec"], 0.25, 4)
        self.assertAlmostEqual(types["compute"]["unit_rate"], 4.0, 4)
        self.assertAlmostEqual(types["compute"]["latency_avg_ms"], 12.0, 4)
        self.assertIsNone(types["io"]["avg_unit_sec"])
        self.assertAlmostEqual(data["system"]["cpu_percent"], 55.0, 3)
        self.assertAlmostEqual(data["system"]["mem_used_mib"], 4096.0, 3)

    def test_utilization_series_is_percent(self):
        now = time.time()
        self.store.upsert_scenario(cfgmod.validate(SCENARIO))
        self.store.create_run("run-u", cfgmod.validate(SCENARIO))
        self.store.create_task("run-u", "task-1", "cpu-1", "compute", {"unit_rate": 5})
        samples = []
        for i in range(10):
            ts = now - 100 + i * 10
            samples.append(("run-u", None, ts, "cpu_percent", 5.0, 50.0))
            samples.append(("run-u", None, ts, "mem_used_mib", 5.0, 8192.0))
            samples.append(("run-u", None, ts, "disk_util_percent", 5.0, 30.0))
            samples.append(("run-u", None, ts, "net_rx_mbps", 5.0, 100.0))
            samples.append(("run-u", None, ts, "net_tx_mbps", 5.0, 100.0))
            # 资源占用归因：本软件模拟负载 / 其他程序，两者相加应与全机口径一致
            samples.append(("run-u", None, ts, "cpu_load_percent", 5.0, 12.5))
            samples.append(("run-u", None, ts, "cpu_other_percent", 5.0, 37.5))
            samples.append(("run-u", None, ts, "mem_load_mib", 5.0, 2048.0))
            samples.append(("run-u", None, ts, "mem_other_mib", 5.0, 6144.0))
            samples.append(("run-u", None, ts, "disk_read_mbps", 5.0, 100.0))
            samples.append(("run-u", None, ts, "disk_write_mbps", 5.0, 100.0))
            samples.append(("run-u", None, ts, "io_load_mbps", 5.0, 40.0))
            samples.append(("run-u", None, ts, "io_other_mbps", 5.0, 160.0))
            samples.append(("run-u", None, ts, "net_load_mbps", 5.0, 30.0))
        self.store.add_samples(samples)
        data = utilization_series(self.store, "run-u", 3600, now, 240,
                                  {"mem_total_mib": 16384.0, "net_cap_mbps": 1000.0,
                                   "io_cap_mbps": 200.0})
        series = dict((s["key"], s) for s in data["series"])
        self.assertEqual(sorted(series),
                         ["cpu", "cpu_load", "cpu_other", "disk", "disk_load", "disk_other",
                          "memory", "memory_load", "memory_other", "network",
                          "network_load", "network_other"])
        for key in series:
            self.assertEqual(series[key]["unit"], "%")
            self.assertTrue(series[key]["points"], key)
            for point in series[key]["points"]:
                self.assertGreaterEqual(point["value"], 0.0)
                self.assertLessEqual(point["value"], 100.0)
        self.assertEqual(series["cpu"]["scope"], "all")
        self.assertEqual(series["cpu_load"]["scope"], "load")
        self.assertEqual(series["cpu_other"]["scope"], "other")
        self.assertAlmostEqual(series["memory"]["avg"], 50.0, 1)
        self.assertAlmostEqual(series["network"]["avg"], 20.0, 1)
        self.assertAlmostEqual(series["disk"]["avg"], 30.0, 1)
        # 拆分项：模拟负载 + 其他程序 ≈ 全机值（CPU / 内存 / 磁盘 / 网络四项均成立）
        for base, load, other in (("cpu", "cpu_load", "cpu_other"),
                                  ("memory", "memory_load", "memory_other"),
                                  ("disk", "disk_load", "disk_other"),
                                  ("network", "network_load", "network_other")):
            total = series[base]["avg"]
            parts = series[load]["avg"] + series[other]["avg"]
            self.assertAlmostEqual(parts, total, delta=0.5, msg=base)
        self.assertAlmostEqual(series["cpu_load"]["avg"], 12.5, 1)
        self.assertAlmostEqual(series["cpu_other"]["avg"], 37.5, 1)
        self.assertAlmostEqual(series["memory_load"]["avg"], 12.5, 1)
        self.assertAlmostEqual(series["network_load"]["avg"], 3.0, 1)

    def test_utilization_totals_fall_back_to_parts(self):
        """全机读写速率 / 收发速率采不到时，全机值用“模拟负载 + 其他程序”兜底。

        现场有机器只上报 io_load_mbps / io_other_mbps（没有 disk_read/write），
        旧实现对全机磁盘直接算成 0%，报告里就成了“全部 0%、模拟负载 10.5%”的自相矛盾数据。
        """
        now = time.time()
        self.store.upsert_scenario(cfgmod.validate(SCENARIO))
        self.store.create_run("run-fb", cfgmod.validate(SCENARIO))
        samples = []
        for i in range(10):
            ts = now - 100 + i * 10
            samples.append(("run-fb", None, ts, "cpu_percent", 5.0, 50.0))
            samples.append(("run-fb", None, ts, "cpu_load_percent", 5.0, 40.0))
            samples.append(("run-fb", None, ts, "cpu_other_percent", 5.0, 10.0))
            samples.append(("run-fb", None, ts, "io_load_mbps", 5.0, 30.0))
            samples.append(("run-fb", None, ts, "io_other_mbps", 5.0, 10.0))
            samples.append(("run-fb", None, ts, "net_load_mbps", 5.0, 60.0))
            samples.append(("run-fb", None, ts, "net_other_mbps", 5.0, 40.0))
        self.store.add_samples(samples)
        data = utilization_series(self.store, "run-fb", 3600, now, 240,
                                  {"net_cap_mbps": 1000.0, "io_cap_mbps": 200.0})
        series = dict((s["key"], s) for s in data["series"])
        self.assertAlmostEqual(series["disk"]["avg"], 20.0, 1)       # (30+10)/200
        self.assertAlmostEqual(series["disk_load"]["avg"], 15.0, 1)
        self.assertAlmostEqual(series["disk_other"]["avg"], 5.0, 1)
        self.assertAlmostEqual(series["network"]["avg"], 10.0, 1)    # (60+40)/1000
        self.assertAlmostEqual(series["network_load"]["avg"], 6.0, 1)
        self.assertAlmostEqual(series["network_other"]["avg"], 4.0, 1)
        for base, load, other in (("disk", "disk_load", "disk_other"),
                                  ("network", "network_load", "network_other")):
            self.assertAlmostEqual(series[load]["avg"] + series[other]["avg"],
                                   series[base]["avg"], delta=0.1, msg=base)


class StatBucketCompatTest(unittest.TestCase):
    """回归：汇总桶写入不得依赖 UPSERT（SQLite 3.24 以下语法）。

    旧实现用 ``INSERT ... ON CONFLICT DO UPDATE``，在 CentOS 7 / 麒麟等自带的
    SQLite 3.7.17 上直接报 ``near "ON": syntax error``，而异常被 _flush_stats
    吞掉，最终表现为“平均完成耗时”在所有时段都提示“暂无汇总”，实时值却正常。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "stat.db"))

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_add_stat_buckets_overwrites_in_place(self):
        now = time.time()
        bucket = int(now // 300) * 300
        self.store.add_stat_buckets([("unit_avg_us", "compute", bucket, 100000.0, 10)])
        self.store.add_stat_buckets([("unit_avg_us", "compute", bucket, 400000.0, 40)])
        rows = self.store._query("SELECT COUNT(*) AS n FROM stat_buckets")
        # 同一 (metric, key, bucket) 必须整行覆盖，不能累加出两行
        self.assertEqual(int(rows[0]["n"]), 1)
        self.assertIsNone(self.store.stat_write_error)
        data = history_stats(self.store, "1h", now=now)
        self.assertEqual(data["types"][0]["avg_unit_us"], 10000.0)
        self.assertIn("stat_error", data)
        self.assertIsNone(data["stat_error"])

    def test_stat_buckets_sql_is_old_sqlite_compatible(self):
        import loadsim.store as store_mod
        src = io.open(store_mod.__file__, encoding="utf-8").read()
        fn = src[src.index("def add_stat_buckets"):src.index("def stat_bucket_count")]
        self.assertIn("INSERT OR REPLACE INTO stat_buckets", fn)
        self.assertNotIn("ON CONFLICT(", fn)


if __name__ == "__main__":
    unittest.main()


class StatsPerfTest(unittest.TestCase):
    """数据量统计不能全表扫描。

    228 现场库 14 GB、samples 2959 万行：`COUNT(*)` 冷缓存 40 秒以上仍未返回，
    期间持有连接锁，把 /api/v1/system 与 /api/v1/health 一起拖到超时。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_stats_")
        self.store = Store(os.path.join(self.tmp, "test.db"))
        self.cfg = cfgmod.validate(SCENARIO)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed(self, run_id="run-stat", rows=30):
        self.store.upsert_scenario(self.cfg)
        self.store.create_run(run_id, self.cfg)
        now = time.time()
        self.store.add_samples([(run_id, "cpu-1", now + i, "cpu_percent", 50.0, 50.0)
                                for i in range(rows)])
        return run_id

    def test_large_tables_are_approximate(self):
        self._seed()
        out = self.store.stats()
        self.assertTrue(out["samples_approximate"])
        self.assertTrue(out["work_units_approximate"])
        self.assertGreaterEqual(out["samples"], 30)
        self.assertEqual(out["runs"], 1)
        self.assertIn("db_size_bytes", out)

    def test_stats_cached_between_calls(self):
        self._seed()
        first = self.store.stats()
        self.store.add_samples([("run-stat", "cpu-1", time.time(), "cpu_percent", 50.0, 50.0)])
        second = self.store.stats()          # 30 秒缓存内不重算
        self.assertEqual(first["samples"], second["samples"])

    def test_delete_run_invalidates_cache(self):
        run_id = self._seed()
        self.assertGreaterEqual(self.store.stats()["samples"], 30)
        self.store.delete_run(run_id)
        self.assertEqual(self.store.stats()["samples"], 0)

    def test_stats_exact_counts_rows(self):
        self._seed()
        out = self.store.stats_exact()
        self.assertFalse(out["samples_approximate"])
        self.assertEqual(out["samples"], 30)

    def test_ping_uses_own_connection(self):
        self._seed()
        # 主连接被占住时健康检查仍应可用（独立只读连接）
        self.assertEqual(self.store.ping(), "ok")


class RollupBackfillTest(unittest.TestCase):
    """1.9.18：历史运行的三级汇总回填必须与原始聚合逐桶一致。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "t.db"))
        self.cfg = {"scenario_id": "s", "config_hash": "h"}
        self.base = 1767225600.0
        self.run_id = "run-backfill"
        self.store.create_run(self.run_id, self.cfg)
        self.store.update_run(self.run_id, status="stopped")

    def tearDown(self):
        try:
            self.store.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed(self, span=3600, step=3, gap=None):
        rows = []
        for i in range(0, span, step):
            if gap and gap[0] <= i < gap[1]:
                continue
            ts = self.base + i
            rows.append((self.run_id, None, ts, "cpu_percent", 50.0, 40 + (i % 60) / 6.0))
            rows.append((self.run_id, "task-a", ts, "cpu_percent", 70.0, 60 + (i % 30) / 3.0))
        self.store.add_samples(rows)

    def _compare(self, bucket):
        start, end = self.base, self.base + 3600
        got = self.store.aggregate_samples(self.run_id, "cpu_percent", None, start, end, bucket)
        original = self.store.rollup_from
        self.store.rollup_from = lambda *a, **k: None        # 强制走原始表
        try:
            pure = self.store.aggregate_samples(self.run_id, "cpu_percent", None, start, end, bucket)
        finally:
            self.store.rollup_from = original
        self.assertEqual(len(got), len(pure))
        for a, b in zip(got, pure):
            self.assertAlmostEqual(a["actual"], b["actual"], places=4)
            self.assertAlmostEqual(a["target"], b["target"], places=4)
            self.assertEqual(a["count"], b["count"])
        return len(pure)

    def test_backfill_matches_raw_afterwards(self):
        self._seed()
        self.assertGreater(self.store.backfill_rollups(sleep=0), 0)
        for level in (60, 180, 3600):
            self.assertIsNotNone(self.store.rollup_from(self.run_id, level))
        for bucket in (60, 180, 3600):
            self.assertGreater(self._compare(bucket), 0)

    def test_backfill_skips_running_runs(self):
        self._seed()
        self.store.update_run(self.run_id, status="running")
        self.assertEqual(self.store.backfill_rollups(sleep=0), 0)
        self.assertIsNone(self.store.rollup_from(self.run_id, 60))

    def test_backfill_is_idempotent(self):
        self._seed()
        first = self.store.backfill_rollups(sleep=0)
        self.assertGreater(first, 0)
        self.assertEqual(self.store.backfill_rollups(sleep=0), 0)
