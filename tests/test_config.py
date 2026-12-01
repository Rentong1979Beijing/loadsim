"""配置校验与 YAML/JSON 加载测试。"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import config as cfgmod
from loadsim.errors import ErrorCode, LoadsimError

BASE = {
    "scenario_id": "unit-test-001",
    "name": "单元测试场景",
    "timezone": "Asia/Shanghai",
    "tasks": [
        {"task_id": "cpu-1", "type": "compute", "target": {"cpu_util_percent": 50, "workers": 2},
         "work_unit": {"iterations": 100000}},
    ],
}


def make(**overrides):
    data = json.loads(json.dumps(BASE))
    data.update(overrides)
    return data


def win(cfg, i=0):
    """取校验后调度配置中的第 i 个生效窗口（新形态：schedule.windows 列表）。"""
    return cfg["schedule"]["windows"][i]


class ConfigTest(unittest.TestCase):
    def test_minimal_valid(self):
        cfg = cfgmod.validate(make())
        self.assertEqual(cfg["scenario_id"], "unit-test-001")
        self.assertEqual(cfg["sample_interval_sec"], 3)   # 1.9.18 起默认 3 秒一条
        self.assertEqual(cfg["control_interval_sec"], 5)
        self.assertEqual(cfg["schedule"]["windows"][0]["mode"], "always")
        self.assertEqual(len(cfg["tasks"]), 1)
        self.assertEqual(cfg["tasks"][0]["control"]["tolerance"], 5.0)
        self.assertTrue(cfg["config_hash"])

    def test_missing_scenario_id(self):
        data = make()
        data.pop("scenario_id")
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertEqual(ctx.exception.code, ErrorCode.CFG_VALIDATION_FAILED)
        self.assertIn("scenario_id", str(ctx.exception))

    def test_bad_task_field_path(self):
        data = make()
        data["tasks"][0]["target"]["unit_rate"] = -5
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("tasks[0].target.unit_rate", str(ctx.exception))

    def test_compute_without_target(self):
        """开环模型下必须给出"每秒业务单元数"。"""
        data = make()
        data["tasks"][0]["target"] = {}
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("unit_rate", str(ctx.exception))

    def test_compute_legacy_utilization_is_converted(self):
        """旧配置的 cpu_util_percent 仍可加载，但只用于折算速率。"""
        cfg = cfgmod.validate(make())
        target = cfg["tasks"][0]["target"]
        self.assertGreater(target["unit_rate"], 0)
        self.assertEqual(target["ramp_sec"], 300)
        self.assertGreaterEqual(target["max_in_flight"], 1)

    def test_duplicate_task_id(self):
        data = make()
        data["tasks"].append(dict(data["tasks"][0]))
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("重复", str(ctx.exception))

    def test_memory_requires_rate(self):
        data = make(tasks=[{"task_id": "m", "type": "memory", "target": {}}])
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("unit_rate", str(ctx.exception))

    def test_memory_unit_defaults(self):
        data = make(tasks=[{"task_id": "m", "type": "memory",
                            "target": {"unit_rate": 4}}])
        cfg = cfgmod.validate(data)
        task = cfg["tasks"][0]
        self.assertEqual(task["work_unit"]["unit_bytes"], 1600 * 1024 * 1024)
        self.assertEqual(task["target"]["concurrency"], 2)

    def test_io_requires_directory(self):
        data = make(tasks=[{"task_id": "i", "type": "io",
                            "target": {"target_iops": 1000}}])
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("directory", str(ctx.exception))

    def test_io_rejects_system_dir(self):
        data = make(tasks=[{"task_id": "i", "type": "io",
                            "target": {"target_iops": 1000, "directory": "/etc"}}])
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("系统关键目录", str(ctx.exception))

    def test_network_remote_requires_confirm(self):
        data = make(tasks=[{"task_id": "n", "type": "network",
                            "target": {"protocol": "tcp", "role": "client",
                                       "remote_host": "10.0.0.9", "remote_port": 9000,
                                       "target_mbps": 100}}])
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("显式确认", str(ctx.exception))

    def test_network_remote_allowed(self):
        data = make(safety={"allow_remote_network": True},
                    tasks=[{"task_id": "n", "type": "network",
                            "target": {"protocol": "tcp", "role": "client",
                                       "remote_host": "10.0.0.9", "remote_port": 9000,
                                       "target_mbps": 100}}])
        cfg = cfgmod.validate(data)
        self.assertEqual(cfg["tasks"][0]["target"]["remote_port"], 9000)

    def test_absolute_schedule(self):
        data = make(schedule={"mode": "absolute",
                              "start_datetime": "2026-01-01T09:00:00+08:00",
                              "end_datetime": "2026-01-01T11:00:00+08:00"})
        cfg = cfgmod.validate(data)
        self.assertEqual(cfg["schedule"]["windows"][0]["mode"], "absolute")

    def test_absolute_schedule_order(self):
        data = make(schedule={"mode": "absolute",
                              "start_datetime": "2026-01-01T11:00:00+08:00",
                              "end_datetime": "2026-01-01T09:00:00+08:00"})
        with self.assertRaises(LoadsimError):
            cfgmod.validate(data)

    def test_weekly_cross_midnight(self):
        data = make(schedule={"mode": "recurring_weekly", "days": ["Mon"],
                              "start_time": "22:00", "end_time": "06:00"})
        cfg = cfgmod.validate(data)
        self.assertTrue(cfg["schedule"]["windows"][0]["cross_midnight"])

    def test_yaml_equals_json(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        yaml_path = os.path.join(here, "examples", "scenario_mixed.yaml")
        cfg = cfgmod.load_file(yaml_path)
        self.assertEqual(len(cfg["tasks"]), 3)
        self.assertEqual(cfg["tasks"][2]["target"]["unit_rate"], 10.0)
        self.assertEqual(cfg["schedule"]["windows"][0]["days"], ["Mon", "Tue", "Wed", "Thu", "Fri"])
        self.assertEqual(cfg["export"]["formats"], ["csv", "xlsx", "docx"])

    def test_json_example(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = cfgmod.load_file(os.path.join(here, "examples", "scenario_absolute.json"))
        self.assertEqual(cfg["schedule"]["windows"][0]["mode"], "absolute")
        self.assertEqual(cfg["tasks"][0]["target"]["affinity"], [0, 1])

    def test_hot_patch(self):
        cfg = cfgmod.validate(make())
        new = cfgmod.apply_patch(cfg, {"tasks": [{"task_id": "cpu-1",
                                                  "target": {"unit_rate": 12}}]})
        self.assertEqual(new["tasks"][0]["target"]["unit_rate"], 12)

    def test_hot_patch_rejects_unknown(self):
        cfg = cfgmod.validate(make())
        with self.assertRaises(LoadsimError):
            cfgmod.apply_patch(cfg, {"scenario_id": "x"})

    def test_load_nonexistent(self):
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.load_file("/nonexistent/scenario.yaml")
        self.assertEqual(ctx.exception.code, ErrorCode.CFG_NOT_FOUND)

    def test_window_utilization_and_transition_validated(self):
        cfg = cfgmod.validate(make(utilization=50, schedule={"windows": [
            {"mode": "absolute", "start_datetime": "2026-03-02T08:00:00+08:00",
             "end_datetime": "2026-03-02T12:00:00+08:00",
             "utilization": 70, "transition_sec": 120},
        ]}))
        self.assertEqual(cfg["utilization"], 50.0)
        w = win(cfg)
        self.assertEqual(w["utilization"], 70.0)
        self.assertEqual(w["transition_sec"], 120)

    def test_window_utilization_out_of_range(self):
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(make(schedule={"windows": [
                {"mode": "always", "utilization": 150}]}))
        self.assertIn("utilization", str(ctx.exception))

    def test_absolute_naive_datetime_normalized_with_offset(self):
        """无时区的起止时间在配置校验阶段补上场景时区偏移量。"""
        cfg = cfgmod.validate(make(schedule={"windows": [{
            "mode": "absolute",
            "start_datetime": "2026-03-02T09:00",
            "end_datetime": "2026-03-02T11:00",
        }]}))
        w = win(cfg)
        self.assertTrue(w["start_datetime"].endswith(("+08:00", "+00:00")), w["start_datetime"])
        self.assertNotEqual(w["start_datetime"], "2026-03-02T09:00")


    def test_window_unit_rates(self):
        """生效时间段可直接指定各类型业务单元加载速度（个/秒）。"""
        cfg = cfgmod.validate(make(schedule={"windows": [{
            "mode": "always", "unit_rates": {"compute": 2.5, "memory": 1},
        }]}))
        w = win(cfg)
        self.assertAlmostEqual(w["unit_rates"]["compute"], 2.5, 4)
        self.assertAlmostEqual(w["unit_rates"]["memory"], 1.0, 4)
        # 未给出的类型不写入，运行时按中负载建议值兜底
        self.assertNotIn("io", w["unit_rates"])

    def test_window_unit_rates_all_zero_rejected(self):
        data = make(schedule={"windows": [{"mode": "always",
                                           "unit_rates": {"compute": 0}}]})
        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(data)
        self.assertIn("加载速度", str(ctx.exception))

    def test_window_rates_and_utilization_coexist(self):
        """rate 与旧的 utilization 可同时存在：过渡时长不必依赖利用率。"""
        cfg = cfgmod.validate(make(schedule={"windows": [{
            "mode": "always", "unit_rates": {"compute": 3}, "transition_sec": 45,
        }]}))
        w = win(cfg)
        self.assertAlmostEqual(w["unit_rates"]["compute"], 3.0, 4)
        self.assertEqual(w["transition_sec"], 45)


if __name__ == "__main__":
    unittest.main()
