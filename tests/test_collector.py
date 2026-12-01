"""采集层单元测试：进程树、归属补读与主频探测。

只测不依赖真实 /proc 的部分（可在任意平台运行）：
- ``proc_tree`` 必须把子孙进程全部纳入（工作进程常常是孙进程）；
- ``_fill_tree_extras`` 只补指定 pid，读不到时保持原值、不抛异常；
- ``cpu_nominal_mhz`` 在无 cpufreq 的环境下返回 None 而不是报错。
"""

import os
import sys
import unittest
import unittest.mock as mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import collector as col
from loadsim.collector import _fill_tree_extras, cpu_nominal_mhz, proc_tree


def _table(spec):
    return dict((pid, {"ppid": ppid, "ticks": 0, "rss_mib": 1.0, "io_bytes": 0})
                for pid, ppid in spec.items())


class ProcTreeTest(unittest.TestCase):
    def test_includes_grandchildren(self):
        table = _table({100: 1, 200: 100, 300: 100, 400: 300, 500: 1})
        self.assertEqual(proc_tree(100, table), {100, 200, 300, 400})

    def test_missing_root_returns_empty(self):
        self.assertEqual(proc_tree(999, _table({100: 1})), set())

    def test_cycle_does_not_loop(self):
        # 进程退出后 pid 可能被复用，父子关系出现环时也不能死循环
        table = _table({100: 200, 200: 100})
        self.assertEqual(proc_tree(100, table), {100, 200})


class FillTreeExtrasTest(unittest.TestCase):
    def test_keeps_values_when_unreadable(self):
        table = _table({100: 1})
        _fill_tree_extras(table, {100})
        self.assertEqual(table[100]["rss_mib"], 1.0)
        self.assertEqual(table[100]["io_bytes"], 0)

    def test_ignores_unknown_pid(self):
        table = _table({100: 1})
        _fill_tree_extras(table, {100, 123456})
        self.assertEqual(set(table), {100})


class NominalMhzTest(unittest.TestCase):
    def test_returns_none_or_positive(self):
        value = cpu_nominal_mhz()
        self.assertTrue(value is None or value > 0)


def _no_freq():
    """模拟"本机采不到主频"（Windows / 无 cpufreq 环境）。"""
    return {"cores": [], "source": "none", "source_label": "不可用",
            "nominal": None, "base": None, "frozen": False, "note": ""}


def _stat(total, idle):
    return {"total": total, "idle": idle, "per_cpu": {}}


def _row(ppid, ticks, rss_mib):
    return {"ppid": ppid, "ticks": ticks, "rss_mib": rss_mib, "io_bytes": 0}


class AttributionTest(unittest.TestCase):
    """资源占用归因：本软件进程树 + 其他程序 = 全机（同一分母）。"""

    def test_split_by_process_tree_ticks(self):
        pid = os.getpid()
        stats = [_stat(8000, 4000), _stat(8000, 4000), _stat(8800, 4400)]
        tables = [{pid: _row(1, 1000, 10.0)}, {pid: _row(1, 1320, 20.0)}]
        with mock.patch.object(col, "_read_proc_stat", side_effect=stats), \
                mock.patch.object(col, "_read_diskstats", return_value={}), \
                mock.patch.object(col, "_read_netdev", return_value={}), \
                mock.patch.object(col, "cpu_freq_read", side_effect=_no_freq), \
                mock.patch.object(col, "_proc_stat_table", side_effect=tables), \
                mock.patch.object(col, "_fill_tree_extras",
                                  side_effect=lambda table, pids: table):
            sampled = col.SystemCollector()
            sampled.sample()          # 第一次只建立基线，不出百分比
            out = sampled.sample()    # 全机增量 800 tick、本软件 320 tick

        self.assertAlmostEqual(out["cpu_percent"], 50.0, 1)
        self.assertAlmostEqual(out["cpu_load_percent"], 40.0, 1)
        self.assertAlmostEqual(out["cpu_other_percent"], 10.0, 1)
        self.assertAlmostEqual(out["mem_load_mib"], 20.0, 1)
        self.assertEqual(out["load_pids"], 1)
        # 两项之和恒等于全机值，绝不会出现“其他程序为负”
        self.assertAlmostEqual(out["cpu_load_percent"] + out["cpu_other_percent"],
                               out["cpu_percent"], 2)

    def test_no_proc_means_no_split(self):
        """读不到 /proc（Windows 等）时：拆分项保持 None，不报错、不给出误导性 0。"""
        with mock.patch.object(col, "_read_proc_stat", return_value=None), \
                mock.patch.object(col, "_read_diskstats", return_value={}), \
                mock.patch.object(col, "_read_netdev", return_value={}), \
                mock.patch.object(col, "cpu_freq_read", side_effect=_no_freq), \
                mock.patch.object(col, "_proc_stat_table", return_value={}):
            sampled = col.SystemCollector()
            out = sampled.sample()
        self.assertIsNone(out["cpu_load_percent"])
        self.assertIsNone(out["cpu_other_percent"])


if __name__ == "__main__":
    unittest.main()
