"""负载画像构建器测试（FR-19 ~ FR-22）。"""

import unittest

from loadsim.profile import (
    build_scenario,
    build_schedule,
    reference_rates,
    validate_profile,
    net_capacity_mbps,
)


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.caps = {"cores": 8, "mem_total_mib": 16000.0, "mem_available_mib": 12000.0}

    @staticmethod
    def _intensity(detail):
        """从计算说明中取出“设备负载强度 X%”（各类资源实际利用率）。"""
        import re

        m = re.search(r"设备负载强度 ([0-9.]+)%", detail or "")
        return float(m.group(1)) if m else None

    def test_single_compute(self):
        r = build_scenario({"utilization": 50, "mix": {"compute": 100},
                            "schedule": {"mode": "always"}}, self.caps)
        self.assertFalse(r["errors"])
        tasks = r["scenario"]["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["type"], "compute")
        # 开环速率口径：目标为“每秒投放的计算单元数”
        self.assertGreater(tasks[0]["target"]["unit_rate"], 0)
        self.assertEqual(tasks[0]["work_unit"]["unit_ops"], 1000000)
        self.assertIn("100 万次", r["computation"][0]["detail"])
        self.assertAlmostEqual(self._intensity(r["computation"][0]["detail"]), 50.0, 1)

    def test_mixed_utilization_is_weighted_average(self):
        """设备平均利用率是各类资源的加权平均：等权时各类型都达到设定值，而不是各类型相加。"""
        r = build_scenario(
            {"utilization": 50, "mix": {"compute": 50, "memory": 50},
             "schedule": {"mode": "always"}}, self.caps)
        self.assertFalse(r["errors"])
        tasks = {t["type"]: t for t in r["scenario"]["tasks"]}
        self.assertGreater(tasks["compute"]["target"]["unit_rate"], 0)
        self.assertGreater(tasks["memory"]["target"]["unit_rate"], 0)
        for item in r["computation"]:
            self.assertAlmostEqual(self._intensity(item["detail"]), 50.0, 1)
        self.assertEqual(r["scenario"]["utilization"], 50.0)

    def test_mixed_utilization_keeps_weighted_average(self):
        """权重不等时按权重分配强度，但加权平均仍等于设定值。"""
        r = build_scenario(
            {"utilization": 50, "mix": {"compute": 60, "memory": 40},
             "schedule": {"mode": "always"}}, self.caps)
        self.assertFalse(r["errors"])
        items = {i["load_type"]: i for i in r["computation"]}
        cpu = self._intensity(items["compute"]["detail"])
        mem = self._intensity(items["memory"]["detail"])
        self.assertAlmostEqual(0.6 * cpu + 0.4 * mem, 50.0, 1)
        self.assertGreater(cpu, mem)

    def test_utilization_clamped_to_80(self):
        r = build_scenario({"utilization": 95, "mix": {"compute": 100},
                           "schedule": {"mode": "always"}}, self.caps)
        tasks = r["scenario"]["tasks"]
        self.assertEqual(r["scenario"]["utilization"], 80.0)
        self.assertAlmostEqual(self._intensity(r["computation"][0]["detail"]), 80.0, 1)
        self.assertTrue(any("收敛" in w for w in r["warnings"]))

    def test_utilization_below_min(self):
        r = build_scenario({"utilization": 2, "mix": {"compute": 100},
                           "schedule": {"mode": "always"}}, self.caps)
        self.assertTrue(any("低于下限" in e for e in r["errors"]))

    def test_no_load_type_selected(self):
        r = build_scenario({"utilization": 50, "mix": {"compute": 0},
                           "schedule": {"mode": "always"}}, self.caps)
        self.assertTrue(any("至少需要选择" in e for e in r["errors"]))
        self.assertIsNone(r["scenario"])

    def test_memory_capped_by_available(self):
        r = build_scenario(
            {"utilization": 80, "mix": {"memory": 100},
             "schedule": {"mode": "always"}},
            {"cores": 8, "mem_total_mib": 2000.0, "mem_available_mib": 1000.0})
        mem = [t for t in r["scenario"]["tasks"] if t["type"] == "memory"][0]
        # 可用内存 1000 MiB 不足以支撑默认并发：工作区线程数被收敛并给出告警
        self.assertGreaterEqual(mem["target"]["concurrency"], 1)
        self.assertLessEqual(mem["target"]["concurrency"] * 100, 1000)
        self.assertTrue(any("内存" in w for w in r["warnings"]), r["warnings"])

    def test_network_loopback_creates_server_and_client(self):
        r = build_scenario({"utilization": 80, "mix": {"network": 100},
                           "schedule": {"mode": "always"}}, self.caps)
        roles = [t["target"]["role"] for t in r["scenario"]["tasks"]]
        self.assertIn("server", roles)
        self.assertIn("client", roles)

    def test_network_server_and_client_use_same_unit_quota(self):
        """服务端与客户端必须同口径：每 2000 次完整应答/请求记为一个业务单元。"""
        from loadsim import units

        r = build_scenario({"utilization": 80, "mix": {"network": 100},
                           "schedule": {"mode": "always"}}, self.caps)
        for task in r["scenario"]["tasks"]:
            self.assertEqual(task["work_unit"]["unit_reqs"], units.NET_UNIT_REQS,
                             "%s 的业务单元量值应为 %d 次请求" % (task["task_id"], units.NET_UNIT_REQS))

    def test_schedule_absolute_requires_end_after_start(self):
        sched, errors = build_schedule(
            {"mode": "absolute", "start_datetime": "2026-01-01T10:00:00",
             "end_datetime": "2026-01-01T09:00:00"})
        self.assertTrue(any("结束时间必须晚于" in e for e in errors))

    def test_schedule_weekly_requires_days(self):
        sched, errors = build_schedule(
            {"mode": "recurring", "cycle": "weekly", "start_time": "09:00", "end_time": "18:00"})
        self.assertTrue(any("必须指定 days" in e for e in errors))

    def test_schedule_daily_ok(self):
        sched, errors = build_schedule(
            {"mode": "recurring", "cycle": "daily", "start_time": "09:00", "end_time": "18:00"})
        self.assertFalse(errors)
        self.assertEqual(sched["mode"], "recurring")

    def test_validate_profile_reports_errors(self):
        ok, errors = validate_profile({"utilization": 200, "mix": {}})
        self.assertFalse(ok)
        self.assertTrue(errors)

    def test_net_capacity_returns_positive(self):
        self.assertGreater(net_capacity_mbps(), 0)

    def test_recurring_daily_maps_to_weekly_all_days(self):
        r = build_scenario(
            {"utilization": 50, "mix": {"compute": 100},
             "schedule": {"mode": "recurring", "cycle": "daily",
                          "start_time": "09:00", "end_time": "18:00"}}, self.caps)
        sch = r["scenario"]["schedule"]
        self.assertEqual(sch["windows"][0]["mode"], "recurring_weekly")
        self.assertEqual(len(sch["windows"][0]["days"]), 7)

    def test_recurring_weekly_keeps_days(self):
        r = build_scenario(
            {"utilization": 50, "mix": {"compute": 100},
             "schedule": {"mode": "recurring", "cycle": "weekly",
                          "days": ["Mon", "Wed"], "start_time": "09:00", "end_time": "18:00"}}, self.caps)
        sch = r["scenario"]["schedule"]
        self.assertEqual(sch["windows"][0]["mode"], "recurring_weekly")
        self.assertEqual(sch["windows"][0]["days"], ["Mon", "Wed"])

    def test_built_scenario_passes_config_validate(self):
        from loadsim.config import validate as validate_cfg

        r = build_scenario(
            {"utilization": 50, "mix": {"compute": 60, "memory": 40},
             "schedule": {"mode": "absolute",
                          "start_datetime": "2026-01-01T10:00:00",
                          "end_datetime": "2026-01-01T12:00:00"}}, self.caps)
        cfg = validate_cfg(r["scenario"])  # 不应抛异常
        self.assertEqual(cfg["schedule"]["windows"][0]["mode"], "absolute")

    def test_io_distributes_across_discovered_disks(self):
        caps = dict(self.caps, disk_mounts=[
            {"disk": "sda", "mount": "/data1"},
            {"disk": "sdb", "mount": "/data2"},
            {"disk": "nvme0n1", "mount": "/data3"},
        ])
        r = build_scenario({"utilization": 60, "mix": {"io": 100},
                           "schedule": {"mode": "always"}}, caps)
        self.assertFalse(r["errors"])
        io = [t for t in r["scenario"]["tasks"] if t["type"] == "io"][0]
        self.assertEqual(io["target"]["directories"], ["/data1", "/data2", "/data3"])
        self.assertIn("平均分散", "".join(r["warnings"]))

    def test_network_distributes_across_discovered_nics(self):
        caps = dict(self.caps, nics=[
            {"name": "eth0", "speed_mbps": 1000, "address": "192.168.1.10"},
            {"name": "eth1", "speed_mbps": 1000, "address": "192.168.2.10"},
        ])
        r = build_scenario({"utilization": 60, "mix": {"network": 100},
                           "schedule": {"mode": "always"}}, caps)
        self.assertFalse(r["errors"])
        tasks = {t["target"]["role"]: t for t in r["scenario"]["tasks"]}
        # 服务端统一监听 0.0.0.0（覆盖回环与全部网卡）：若按单网卡地址绑定，
        # 客户端连 127.0.0.1 会被内核拒绝，网络单元一个也完不成。
        self.assertEqual(tasks["server"]["target"]["bind_host"], "0.0.0.0")
        self.assertNotIn("bind_interfaces", tasks["server"]["target"])
        # 回环自测：目的地址固定 127.0.0.1，不绑定网卡源地址（网卡地址访问回环会被拒绝）
        self.assertEqual(tasks["client"]["target"]["remote_host"], "127.0.0.1")
        self.assertNotIn("bind_interfaces", tasks["client"]["target"])
        self.assertIn("网卡", "".join(r["warnings"]))

    def test_no_discovered_resources_keeps_default(self):
        # caps 不含磁盘挂载点/网卡时，仍回退到单一目录与默认回环网卡
        r = build_scenario({"utilization": 60, "mix": {"io": 100},
                           "schedule": {"mode": "always"}}, self.caps)
        io = [t for t in r["scenario"]["tasks"] if t["type"] == "io"][0]
        self.assertEqual(len(io["target"]["directories"]), 1)
        net = [t for t in r["scenario"]["tasks"] if t["type"] == "network"]
        for t in net:
            self.assertEqual(t["target"].get("bind_interfaces", []), [])

    def test_window_utilization_carried_through(self):
        r = build_scenario({
            "utilization": 50, "mix": {"compute": 100},
            "schedule": {"windows": [
                {"mode": "always", "utilization": 40, "transition_sec": 60},
                {"mode": "recurring", "cycle": "daily", "start_time": "09:00",
                 "end_time": "18:00", "utilization": 70, "transition_sec": 20},
            ]},
        }, self.caps)
        self.assertFalse(r["errors"], r["errors"])
        self.assertEqual(r["scenario"]["utilization"], 50.0)
        wins = r["scenario"]["schedule"]["windows"]
        self.assertEqual(wins[0]["utilization"], 40.0)
        self.assertEqual(wins[0]["transition_sec"], 60)
        self.assertEqual(wins[1]["utilization"], 70.0)
        self.assertEqual(wins[1]["transition_sec"], 20)

    def test_window_without_utilization_keeps_global(self):
        r = build_scenario({"utilization": 55, "mix": {"compute": 100},
                            "schedule": {"mode": "always"}}, self.caps)
        self.assertNotIn("utilization", r["scenario"]["schedule"]["windows"][0])

    def test_weighted_utilization_and_window_details(self):
        r = build_scenario({
            "mix": {"compute": 100},
            "schedule": {"windows": [
                {"mode": "absolute", "start_datetime": "2026-03-02T09:00:00+08:00",
                 "end_datetime": "2026-03-02T12:00:00+08:00", "utilization": 30, "transition_sec": 10},
                {"mode": "absolute", "start_datetime": "2026-03-02T12:00:00+08:00",
                 "end_datetime": "2026-03-02T18:00:00+08:00", "utilization": 60, "transition_sec": 20},
            ]},
        }, self.caps)
        self.assertFalse(r["errors"], r["errors"])
        # (30% * 3h + 60% * 6h) / 9h = 50%
        self.assertAlmostEqual(r["weighted_utilization"], 50.0, places=1)
        wins = r["schedule_windows"]
        self.assertEqual(len(wins), 2)
        self.assertEqual(wins[0]["utilization"], 30.0)
        self.assertEqual(wins[0]["transition_sec"], 10)
        self.assertEqual(wins[1]["utilization"], 60.0)
        compute = [t for t in wins[0]["tasks"] if t["type"] == "compute"][0]
        # 时段利用率 30% 相对于加权平均 50% 折算：速率 × 0.6
        base_rate = r["scenario"]["tasks"][0]["target"]["unit_rate"]
        self.assertAlmostEqual(compute["value"], round(base_rate * 0.6, 2), places=2)
        self.assertEqual(compute["unit"], "个/秒")
        self.assertEqual(compute["field"], "unit_rate")

    def test_always_window_utilization_weighted_directly(self):
        r = build_scenario({
            "mix": {"compute": 100},
            "schedule": {"windows": [{"mode": "always", "utilization": 65}]},
        }, self.caps)
        self.assertFalse(r["errors"], r["errors"])
        self.assertEqual(r["weighted_utilization"], 65.0)
        self.assertEqual(r["scenario"]["utilization"], 65.0)


class ReferenceRatesTest(unittest.TestCase):
    """加载速度建议参考值（低 / 中 / 高三档 + 混合加载时对计算型的 CPU 扣减）。"""

    CAPS = {"cores": 8, "safety": {"max_io_mbps": 800, "max_network_mbps": 1000}}

    def setUp(self):
        self.caps = {"cores": 8, "mem_total_mib": 16000.0, "mem_available_mib": 12000.0}

    def test_tiers_and_ranges(self):
        ref = reference_rates({"compute": 1}, self.CAPS, {"compute": 0.25})
        self.assertEqual([t["key"] for t in ref["tiers"]], ["low", "medium", "high"])
        self.assertEqual([t["range"] for t in ref["tiers"]], ["10%~20%", "20%~50%", "50%~80%"])
        self.assertEqual(ref["cores"], 8)
        # 单类型：一条“计算型速率 ↔ CPU 占用”说明 + 一条档位折算说明
        self.assertEqual(len(ref["notes"]), 2)
        self.assertAlmostEqual(ref["unit_seconds"]["compute"], 0.25, 3)
        self.assertEqual(ref["rate_unit"], "个/秒")
        self.assertTrue(ref["rate_integer"])
        # 单类型（计算）时各档位速率为整数个/秒
        for tier in ref["tiers"]:
            for value in tier["rates"].values():
                self.assertEqual(value, int(value))

    def test_compute_only_has_no_deduction(self):
        ref = reference_rates({"compute": 1}, self.CAPS, {"compute": 0.25})
        mid = ref["tiers"][1]
        self.assertAlmostEqual(mid["cpu_from_others"], 0.0, 6)
        cap = ref["capacity"]["compute"]
        # 单类型时计算型速率为 容量 × 档位强度（35%），界面按整数取整
        self.assertAlmostEqual(mid["rates"]["compute"], round(cap * 0.35), delta=0.51)
        self.assertAlmostEqual(mid["cpu_load"]["compute"], 0.35, delta=0.01)
        self.assertNotIn("memory", mid["rates"])
        self.assertFalse(any("混合加载" in n for n in ref["notes"]))

    def test_mixed_loading_deducts_compute_cpu(self):
        only = reference_rates({"compute": 1}, self.CAPS, {"compute": 0.25})
        mixed = reference_rates({"compute": 6, "memory": 2, "io": 1, "network": 1},
                                self.CAPS, {"compute": 0.25})
        mid_only = only["tiers"][1]
        mid_mixed = mixed["tiers"][1]
        # 其它业务会占用 CPU，计算型建议值必须下调
        self.assertGreater(mid_mixed["cpu_from_others"], 0.0)
        self.assertLess(mid_mixed["rates"]["compute"], mid_only["rates"]["compute"])
        self.assertTrue(any("混合加载" in n for n in mixed["notes"]))
        # 各类型 CPU 占用之和 ≈ 该档位强度（真实负载强度与预期一致）
        self.assertAlmostEqual(sum(mid_mixed["cpu_load"].values()),
                               mid_mixed["strength"], delta=0.02)
        # 四类业务统一按整数个/秒取整（网络 1 个/秒 = 2000 次请求，粒度本身较粗）
        for lt in ("memory", "io", "network"):
            if lt not in mid_mixed["rates"]:
                continue
            self.assertAlmostEqual(mid_mixed["rates"][lt],
                                   max(1, round(mixed["capacity"][lt] * 0.35)), delta=0.51)

    def test_network_rate_uses_integer_units(self):
        """网络加载速度与其它类型同口径：整数个/秒，1 个/秒 = 2000 次请求。"""
        from loadsim import units

        self.assertEqual(units.RATE_MIN["network"], 1)
        self.assertEqual(units.RATE_STEP["network"], 1)
        self.assertEqual(units.RATE_SCALE["network"], 1)
        self.assertEqual(units.RATE_INPUT_UNIT["network"], "个/秒")
        ref = reference_rates({"network": 1}, self.CAPS)
        self.assertEqual(ref["rate_min"]["network"], 1)
        self.assertEqual(ref["rate_step"]["network"], 1)
        for tier in ref["tiers"]:
            self.assertEqual(tier["rates"]["network"], int(tier["rates"]["network"]))
            self.assertGreaterEqual(tier["rates"]["network"], 1)

    def test_rates_increase_with_tier(self):
        ref = reference_rates({"compute": 1, "memory": 1}, self.CAPS, {"compute": 0.25})
        for lt in ("compute", "memory"):
            values = [t["rates"][lt] for t in ref["tiers"]]
            # 速率取整数，单元较大时低 / 中档可能落到同一个整数上，但整体必须单调不减
            self.assertLessEqual(values[0], values[1])
            self.assertLessEqual(values[1], values[2])
            self.assertLess(values[0], values[2])
            mid = ref["tiers"][1]
            self.assertLessEqual(mid["min_rates"][lt], mid["rates"][lt])
            self.assertGreaterEqual(mid["max_rates"][lt], mid["rates"][lt])

    def test_window_unit_rates_override_utilization(self):
        """生效时间段直接给出加载速度时，任务目标速率取该值，不再由利用率换算。"""
        r = build_scenario({
            "utilization": 50,
            "mix": {"compute": 100},
            "schedule": {"windows": [{"mode": "always",
                                      "unit_rates": {"compute": 12.5}}]},
        }, self.caps)
        self.assertFalse(r["errors"], r["errors"])
        task = r["scenario"]["tasks"][0]
        self.assertAlmostEqual(task["target"]["unit_rate"], 12.5, 3)
        self.assertEqual(r["schedule_windows"][0]["unit_rates"], {"compute": 12.5})
        view = r["schedule_windows"][0]["tasks"][0]
        self.assertEqual(view["field"], "unit_rate")
        self.assertAlmostEqual(view["value"], 12.5, 2)

    def test_missing_rate_falls_back_to_medium_tier(self):
        """速率口径下未填速度的类型按中负载建议值兜底，并给出告警。"""
        r = build_scenario({
            "rate_mode": "unit_rate",
            "mix": {"compute": 100},
            "schedule": {"windows": [{"mode": "always"}]},
        }, self.caps)
        self.assertFalse(r["errors"], r["errors"])
        self.assertTrue(any("未指定加载速度" in w for w in r["warnings"]), r["warnings"])
        self.assertGreater(r["scenario"]["tasks"][0]["target"]["unit_rate"], 0.1)
        self.assertNotIn("utilization", r["scenario"])


class RateCalibrationTest(unittest.TestCase):
    """实测单元耗时校准 + 速率口径取消启动爬坡。"""

    CAPS = {"cores": 8, "safety": {"max_io_mbps": 800, "max_network_mbps": 1000}}

    def test_measured_slows_capacity_and_lowers_rates(self):
        nominal = reference_rates({"compute": 1}, self.CAPS)
        # 本机实测单元耗时是估算值的 3 倍：建议值必须按实测收敛，否则一按建议值 CPU 就满
        measured = reference_rates({"compute": 1}, self.CAPS,
                                  measured={"compute": nominal["unit_seconds"]["compute"] * 3})
        self.assertTrue(measured["calibrated"]["compute"])
        self.assertLess(measured["capacity"]["compute"], nominal["capacity"]["compute"] / 2.5)
        self.assertLess(measured["tiers"][1]["rates"]["compute"],
                        nominal["tiers"][1]["rates"]["compute"])
        self.assertTrue(any("实测" in n for n in measured["notes"]))

    def test_extreme_measured_is_capped(self):
        """过载排队会把实测完成耗时放大到几十秒，校正时必须按估算值的 3 倍封顶。"""
        nominal = reference_rates({"compute": 1}, self.CAPS)
        capped = reference_rates({"compute": 1}, self.CAPS, measured={"compute": 120.0})
        self.assertAlmostEqual(capped["unit_seconds"]["compute"],
                               nominal["unit_seconds"]["compute"] * 3.0, places=4)
        self.assertGreater(capped["capacity"]["compute"], 1.0)
        self.assertTrue(any("封顶" in n for n in capped["notes"]), capped["notes"])

    def test_measured_never_speeds_up_capacity(self):
        nominal = reference_rates({"compute": 1}, self.CAPS)
        fast = reference_rates({"compute": 1}, self.CAPS, measured={"compute": 0.001})
        self.assertFalse(fast["calibrated"]["compute"])
        self.assertAlmostEqual(fast["capacity"]["compute"], nominal["capacity"]["compute"], 3)

    def test_rate_mode_has_no_startup_ramp(self):
        r = build_scenario({
            "rate_mode": "unit_rate",
            "mix": {"compute": 100},
            "schedule": {"windows": [{"mode": "always", "unit_rates": {"compute": 5}}]},
        }, {"cores": 8, "mem_total_mib": 16000.0, "mem_available_mib": 12000.0})
        self.assertFalse(r["errors"], r["errors"])
        self.assertEqual(r["scenario"]["tasks"][0]["target"]["ramp_sec"], 0.0)

    def test_predicted_cpu_reported_and_warned(self):
        caps = {"cores": 4, "mem_total_mib": 16000.0, "mem_available_mib": 12000.0}
        r = build_scenario({
            "rate_mode": "unit_rate",
            "mix": {"compute": 100},
            "schedule": {"windows": [{"mode": "always", "unit_rates": {"compute": 400}}]},
        }, caps)
        self.assertFalse(r["errors"], r["errors"])
        details = " ".join(c["detail"] for c in r["computation"])
        self.assertIn("预计占用 CPU", details)
        self.assertTrue(any("预计占用 CPU" in w for w in r["warnings"]), r["warnings"])


if __name__ == "__main__":
    unittest.main()
