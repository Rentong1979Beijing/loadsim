"""单位时间完成单元数量、单元计数缓存与对比性能（1.9.17）。

覆盖现场暴露的两个问题：
* 3000 万行时“近 1 周完成多少个单元”直接 COUNT 要十几秒 → 改成 5 分钟预聚合缓存；
* 大区间取 P95 要全量排序，导致“开始对比”被前端 30 秒超时打断 → 改分层抽样。
"""

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import config as cfgmod
from loadsim.analysis import ensure_unit_bins, segment_stats, unit_count_table
from loadsim.store import Store

SCENARIO = {
    "scenario_id": "unit-count-001",
    "name": "单元计数测试",
    "timezone": "Asia/Shanghai",
    "tasks": [{"task_id": "cpu-1", "type": "compute",
               "target": {"cpu_util_percent": 50, "workers": 1},
               "work_unit": {"iterations": 1000}}],
}

BASE = 1750000000.0          # 固定起点，避免跨 5 分钟格边界时结果随机


class UnitBinsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_bins_")
        self.store = Store(os.path.join(self.tmp, "test.db"))
        self.cfg = cfgmod.validate(SCENARIO)
        self.store.upsert_scenario(self.cfg)
        self.store.create_run("run-1", self.cfg)
        # 两类任务：计算 120 个 + 网络 60 个，跨 3 个 5 分钟格
        self.store.create_task("run-1", "t-cpu", "cpu-1", "compute", {"unit_rate": 2})
        self.store.create_task("run-1", "t-net", "net-1", "network", {"unit_rate": 1})
        rows = []
        for i in range(120):
            rows.append(("run-1", "cpu-1", i + 1, BASE + i * 10, BASE + i * 10 + 0.5,
                         300000 + i, 1, 0, 0, None, "h1", "cfg"))
        for i in range(60):
            rows.append(("run-1", "net-1", i + 1, BASE + i * 20, BASE + i * 20 + 0.9,
                         700000 + i, 1 if i % 10 else 0, 0, 0, None, "h1", "cfg"))
        self.store.add_work_units(rows)
        self.end = BASE + 1200.0

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bins_build_is_exact(self):
        self.assertIsNone(self.store.unit_bins_covered("run-1"))
        self.store.unit_bins_build("run-1", end_ts=self.end)
        covered = self.store.unit_bins_covered("run-1")
        self.assertIsNotNone(covered)
        # 水位线 = 最后一个业务单元的开始时刻（没有单元的空档不写格子，也不会让
        # 水位线停在中途）
        self.assertAlmostEqual(covered, self.store.unit_last_ts("run-1"), places=3)
        self.assertGreaterEqual(covered, BASE + 1190.0)

        # 缓存求和必须与直接查原始表一致（含不足一格的两端）
        for start, end in ((BASE, self.end), (BASE + 37, BASE + 601),
                           (BASE + 299, BASE + 301), (BASE + 1200, self.end)):
            agg = self.store.unit_stats_range("run-1", start, end)
            raw = self.store._raw_unit_sum("run-1", None, start, end)   # noqa: SLF001
            self.assertTrue(agg["bins"])
            self.assertEqual(agg["n"], raw["n"], (start, end))
            self.assertEqual(agg["dur_sum_us"], raw["dur_sum_us"], (start, end))
            self.assertEqual(agg["ok_n"], raw["ok_n"], (start, end))

    def test_bins_incremental(self):
        self.store.unit_bins_build("run-1", end_ts=BASE + 600)
        first = self.store.unit_stats_range("run-1", BASE, BASE + 600)["n"]
        self.assertGreater(first, 0)
        self.store.unit_bins_build("run-1", end_ts=self.end)
        second = self.store.unit_stats_range("run-1", BASE, self.end)["n"]
        raw = self.store._raw_unit_sum("run-1", None, BASE, self.end)    # noqa: SLF001
        self.assertEqual(second, raw["n"])

    def test_unit_count_table_windows(self):
        table = unit_count_table(self.store, "run-1", end_ts=self.end)
        self.assertTrue(table["complete"])
        keys = [w["key"] for w in table["windows"]]
        self.assertEqual(keys, ["5m", "1h", "12h", "24h", "1w"])
        # 已停止的任务以“最后一个业务单元时刻”为右端（右端加 1 微秒，右开区间）
        end = table["end_ts"]
        self.assertGreaterEqual(end, BASE + 1190.0)
        # 5 分钟窗口 = 最后 300 秒的数据
        w5 = [w for w in table["windows"] if w["key"] == "5m"][0]
        raw5 = self.store._raw_unit_sum("run-1", None, end - 300, end)["n"]  # noqa: SLF001
        self.assertEqual(w5["total"], raw5)
        # 1 周窗口覆盖整段数据：120 + 60
        w1w = [w for w in table["windows"] if w["key"] == "1w"][0]
        self.assertEqual(w1w["total"], 180)
        by_type = {r["type"]: r for r in w1w["rows"]}
        self.assertEqual(by_type["compute"]["count"], 120)
        self.assertEqual(by_type["network"]["count"], 60)

    def test_partial_coverage_bins_plus_raw(self):
        """只汇总到中间某时刻时，前半段走缓存、尾巴走原始表，结果仍与全量一致。"""
        self.store.unit_bins_build("run-1", end_ts=BASE + 300)
        covered = self.store.unit_bins_covered("run-1")
        self.assertLess(covered, self.end)
        agg = self.store.unit_stats_range("run-1", BASE, self.end)
        raw = self.store._raw_unit_sum("run-1", None, BASE, self.end)   # noqa: SLF001
        self.assertTrue(agg["bins"])
        self.assertEqual(agg["n"], raw["n"])
        self.assertEqual(agg["dur_sum_us"], raw["dur_sum_us"])
        # 尾巴独自统计也要对（运行中的任务就是这种形状）
        tail = self.store.unit_stats_range("run-1", covered, self.end)
        raw_tail = self.store._raw_unit_sum("run-1", None, covered, self.end)  # noqa: SLF001
        self.assertEqual(tail["n"], raw_tail["n"])

    def test_empty_tail_counts_as_complete(self):
        """末尾几分钟没有单元时不应反复重建缓存（曾经因此每次都退回全量统计）。"""
        self.store.unit_bins_build("run-1", end_ts=self.end + 3600)
        self.assertTrue(ensure_unit_bins(self.store, "run-1", end_ts=self.end + 3600))

    def test_running_run_keeps_recent_tail_out_of_cache(self):
        """运行中的任务留 2 个格（10 分钟）的尾巴，避免刚汇总完又落进新单元。"""
        self.store.update_run("run-1", status="running")
        ensure_unit_bins(self.store, "run-1", end_ts=self.end)
        covered = self.store.unit_bins_covered("run-1")
        last = self.store.unit_last_ts("run-1")
        self.assertAlmostEqual(covered, last - 2 * self.store.UNIT_BIN_SEC, places=3)
        # 尾巴部分仍然算得出来（走原始表）
        agg = self.store.unit_stats_range("run-1", BASE, last + 1)
        raw = self.store._raw_unit_sum("run-1", None, BASE, last + 1)   # noqa: SLF001
        self.assertEqual(agg["n"], raw["n"])

    def test_unit_count_custom_range(self):
        table = unit_count_table(self.store, "run-1", end_ts=self.end,
                                 custom={"start": BASE, "end": BASE + 300})
        self.assertIsNotNone(table["custom"])
        self.assertEqual(table["custom"]["total"],
                         self.store._raw_unit_sum("run-1", None, BASE, BASE + 300)["n"])  # noqa: SLF001

    def test_segment_stats_uses_cache_and_sampling(self):
        self.store.unit_bins_build("run-1", end_ts=self.end)
        stats = segment_stats(self.store, "run-1", None, BASE, self.end, with_resources=False)
        self.assertTrue(stats["from_cache"])
        self.assertEqual(stats["count"], 180)
        raw = self.store._raw_unit_sum("run-1", None, BASE, self.end)   # noqa: SLF001
        self.assertLessEqual(abs(stats["avg_us"] - raw["dur_sum_us"] / float(raw["n"])), 1.0)
        self.assertFalse(stats["sampled"])
        self.assertIsNotNone(stats["p95_us"])

    def test_segment_stats_small_range_keeps_exact_percentile(self):
        stats = segment_stats(self.store, "run-1", "cpu-1", BASE, BASE + 100, with_resources=False)
        self.assertEqual(stats["count"], 10)
        self.assertFalse(stats["sampled"])
        # duration_us 从 300000 递增，P50 应落在中间几个
        self.assertGreaterEqual(stats["p50_us"], 300000)


class IterWorkUnitsTest(unittest.TestCase):
    """键集遍历：必须按主键顺序吐出全部行，不能漏、不能重。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_iter_")
        self.store = Store(os.path.join(self.tmp, "test.db"))
        self.cfg = cfgmod.validate(SCENARIO)
        self.store.upsert_scenario(self.cfg)
        self.store.create_run("run-i", self.cfg)
        rows = [("run-i", "cpu-1", i, BASE + i, BASE + i + 1, 1000 * i, 1, 0, 0, None, "h", "c")
                for i in range(25)]
        self.store.add_work_units(rows)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_keyset_pagination_no_dup_no_gap(self):
        seen = []
        for unit in self.store.iter_work_units("run-i", batch=4):
            seen.append(unit["unit_id"])
        self.assertEqual(seen, list(range(25)))

    def test_progress_and_stop(self):
        marks = []
        units = list(self.store.iter_work_units("run-i", batch=5, max_rows=12,
                                                progress=marks.append))
        self.assertEqual(len(units), 12)
        self.assertTrue(marks)
        self.assertLessEqual(marks[-1], 12 + 5)


if __name__ == "__main__":
    unittest.main()
