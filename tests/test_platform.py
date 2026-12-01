# -*- coding: utf-8 -*-
"""平台适配层测试：架构识别、鲲鹏 920 画像、NUMA 绑核、页对齐与配置归一化。

测试通过注入 /proc/cpuinfo 文本模拟目标机型，无需依赖真实 ARM64 硬件。
"""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from loadsim import config as cfgmod
from loadsim import hostinfo

KUNPENG_CPUINFO = """processor\t: 0
BogoMIPS\t: 200.00
Features\t: fp asimd evtstrm aes pmull sha1 sha2 crc32 atomics fphp asimdhp cpuid asimdrdm jscvt fcma dcpop asimddp asimdfhm
CPU implementer\t: 0x48
CPU architecture: 8
CPU variant\t: 0x1
CPU part\t: 0xd01
CPU revision\t: 0

processor\t: 1
BogoMIPS\t: 200.00
Features\t: fp asimd evtstrm aes pmull sha1 sha2 crc32 atomics
CPU implementer\t: 0x48
CPU architecture: 8
CPU variant\t: 0x1
CPU part\t: 0xd01
CPU revision\t: 0

processor\t: 2
CPU implementer\t: 0x48
CPU part\t: 0xd01

processor\t: 3
CPU implementer\t: 0x48
CPU part\t: 0xd01
"""

KUNPENG_MODEL_CPUINFO = """processor\t: 0
model name\t: HUAWEI Kunpeng 920 5250
CPU implementer\t: 0x48
CPU part\t: 0xd01
"""

INTEL_CPUINFO = """processor\t: 0
model name\t: Intel(R) Xeon(R) Gold 6248 CPU @ 2.50GHz
vendor_id\t: GenuineIntel
flags\t\t: fpu vme de pse tsc msr sse sse2 avx2

processor\t: 1
model name\t: Intel(R) Xeon(R) Gold 6248 CPU @ 2.50GHz
vendor_id\t: GenuineIntel
"""


class ArchTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(hostinfo.normalize_arch("aarch64"), "aarch64")
        self.assertEqual(hostinfo.normalize_arch("arm64"), "aarch64")
        self.assertEqual(hostinfo.normalize_arch("AMD64"), "x86_64")
        self.assertEqual(hostinfo.normalize_arch("loongarch64"), "loongarch64")
        self.assertEqual(hostinfo.normalize_arch(""), "unknown")

    def test_parse_cpuinfo(self):
        info = hostinfo.parse_cpuinfo(KUNPENG_CPUINFO)
        self.assertEqual(info["processors"], 4)
        self.assertEqual(info["implementer"], "0x48")
        self.assertEqual(info["part"], "0xd01")
        self.assertIn("asimd", info["features"])

    def test_align_bytes(self):
        align = hostinfo.align_bytes()
        self.assertGreaterEqual(align, 4096)
        self.assertEqual(align % hostinfo.page_size(), 0)


class DetectTest(unittest.TestCase):
    def test_kunpeng_by_implementer(self):
        info = hostinfo.detect(machine="aarch64", cpuinfo=KUNPENG_CPUINFO)
        self.assertEqual(info["arch"], "aarch64")
        self.assertEqual(info["arch_family"], "arm64")
        self.assertEqual(info["vendor"], "HiSilicon")
        self.assertEqual(info["model"], "Kunpeng 920")
        self.assertEqual(info["profile"], "kunpeng920")
        self.assertTrue(info["supported"])
        self.assertIn("Kunpeng 920", info["layout"])

    def test_kunpeng_by_model_name(self):
        info = hostinfo.detect(machine="arm64", cpuinfo=KUNPENG_MODEL_CPUINFO)
        self.assertEqual(info["profile"], "kunpeng920")
        self.assertIn("Kunpeng", info["model"])

    def test_intel_profile(self):
        info = hostinfo.detect(machine="x86_64", cpuinfo=INTEL_CPUINFO)
        self.assertEqual(info["profile"], "generic_x86_64")
        self.assertEqual(info["vendor"], "Intel")
        self.assertTrue(info["supported"])

    def test_unsupported_arch(self):
        info = hostinfo.detect(machine="loongarch64", cpuinfo="")
        self.assertFalse(info["supported"])
        self.assertEqual(info["arch"], "loongarch64")

    def test_profile_defaults(self):
        defaults = hostinfo.profile_defaults("kunpeng920")
        self.assertEqual(defaults["numa_policy"], "auto")
        self.assertEqual(defaults["compute_workers_cap"], 64)
        generic = hostinfo.profile_defaults("generic_x86_64")
        self.assertEqual(generic["numa_policy"], "off")
        self.assertIn("compute_unit_ms", generic)


class AffinityPlanTest(unittest.TestCase):
    CPUS = list(range(16))
    NODES = [
        {"node": 0, "cpus": list(range(0, 8)), "mem_total_mib": 32768},
        {"node": 1, "cpus": list(range(8, 16)), "mem_total_mib": 32768},
    ]

    def test_spread_across_nodes(self):
        plan = hostinfo.affinity_plan(4, "auto", cpus=self.CPUS, nodes=self.NODES)
        self.assertEqual(len(plan), 4)
        self.assertEqual([p[0] for p in plan], [0, 8, 1, 9])
        self.assertTrue(all(len(p) == 1 for p in plan))

    def test_auto_single_node_returns_empty(self):
        nodes = [{"node": 0, "cpus": self.CPUS, "mem_total_mib": 1}]
        self.assertEqual(hostinfo.affinity_plan(4, "auto", cpus=self.CPUS, nodes=nodes), [])

    def test_off_returns_empty(self):
        self.assertEqual(hostinfo.affinity_plan(4, "off", cpus=self.CPUS, nodes=self.NODES), [])

    def test_full_occupancy_not_pinned(self):
        self.assertEqual(hostinfo.affinity_plan(16, "auto", cpus=self.CPUS, nodes=self.NODES), [])

    def test_on_forces_pinning(self):
        plan = hostinfo.affinity_plan(16, "on", cpus=self.CPUS, nodes=self.NODES)
        self.assertEqual(len(plan), 16)

    def test_more_workers_than_cpus(self):
        self.assertEqual(hostinfo.affinity_plan(20, "on", cpus=self.CPUS, nodes=self.NODES), [])


class PlatformConfigTest(unittest.TestCase):
    def _scenario(self, extra=None):
        cfg = {
            "scenario_id": "kunpeng-case",
            "tasks": [
                {
                    "task_id": "cpu-1",
                    "type": "compute",
                    "target": {"unit_rate": 20, "workers": 16},
                    "work_unit": {"unit_ops": 1000000},
                }
            ],
        }
        if extra:
            cfg.update(extra)
        return cfg

    def test_platform_defaults(self):
        out = cfgmod.validate(self._scenario())
        plat = out["platform"]
        self.assertEqual(plat["profile"], "auto")
        self.assertTrue(plat["resolved_profile"])
        self.assertEqual(plat["numa_policy"], "auto")
        self.assertTrue(plat["auto_calibration"])
        task = out["tasks"][0]
        self.assertEqual(task["target"]["numa_aware"], "auto")
        # 业务单元量值固定（100 万次模乘累加），不再自动标定迭代次数
        self.assertEqual(task["work_unit"]["unit_ops"], 1000000)
        self.assertEqual(task["target"]["unit_rate"], 20.0)
        self.assertEqual(task["target"]["ramp_sec"], 300.0)

    def test_platform_override(self):
        out = cfgmod.validate(self._scenario({
            "platform": {"profile": "kunpeng920", "numa_policy": "off", "auto_calibration": False},
        }))
        self.assertEqual(out["platform"]["resolved_profile"], "kunpeng920")
        self.assertEqual(out["platform"]["numa_policy"], "off")
        self.assertFalse(out["platform"]["auto_calibration"])

    def test_invalid_platform_values(self):
        from loadsim.errors import LoadsimError

        with self.assertRaises(LoadsimError) as ctx:
            cfgmod.validate(self._scenario({"platform": {"numa_policy": "sometimes"}}))
        self.assertIn("platform.numa_policy", str(ctx.exception))

    def test_explicit_unit_ops_respected(self):
        """work_unit.unit_ops 可覆盖固定量值（仅用于专项验证/自动化测试）。"""
        cfg = self._scenario()
        cfg["tasks"][0]["work_unit"] = {"unit_ops": 50000}
        out = cfgmod.validate(cfg)
        self.assertEqual(out["tasks"][0]["work_unit"]["unit_ops"], 50000)


class ComputeCalibrationTest(unittest.TestCase):
    def test_calibration_tracks_target(self):
        from loadsim.engines import compute

        iterations = compute.calibrate_iterations("mixed", 0.02)
        self.assertGreaterEqual(iterations, 500)
        seconds = compute.unit_seconds(iterations, "mixed")
        # 单次测量存在调度抖动，允许 3 倍偏差
        self.assertLess(seconds, 0.06)
        self.assertGreater(seconds, 0.005)

    def test_rate_cached_per_mode(self):
        from loadsim.engines import compute

        first = compute.measure_rate("integer")
        second = compute.measure_rate("integer")
        self.assertEqual(first, second)


class SelfcheckArchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_plat_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _caps(self, **overrides):
        caps = {
            "platform": "Linux", "kernel": "5.10.0", "machine": "aarch64",
            "arch": "aarch64", "arch_family": "arm64", "arch_supported": True,
            "vendor": "HiSilicon", "host_model": "Kunpeng 920",
            "profile": "kunpeng920",
            "layout": "aarch64 / HiSilicon / Kunpeng 920（64 核 / 4 NUMA / 64 KiB 页）",
            "numa_nodes": 2,
            "numa": [
                {"node": 0, "cpus": list(range(0, 8)), "mem_total_mib": 32768},
                {"node": 1, "cpus": list(range(8, 16)), "mem_total_mib": 32768},
            ],
            "page_size": 65536, "align_bytes": 65536,
            "transparent_hugepage": "always", "governor": "performance",
            "hugepages": {"total": 0, "free": 0, "size_kib": 2048},
            "os": "Kylin V10 SP3", "cores": 16, "mem_total_mib": 65536.0,
            "proc_stat": True, "proc_diskstats": True, "proc_netdev": True,
            "cpu_affinity": True, "o_direct": True, "python": "3.9.9",
        }
        caps.update(overrides)
        return caps

    def test_arch_reported_ok(self):
        from loadsim import selfcheck

        base = {"data_dir": os.path.join(self.tmp, "data"),
                "log_dir": os.path.join(self.tmp, "log"),
                "export_dir": os.path.join(self.tmp, "exports")}
        with mock.patch.object(selfcheck, "capability_probe", return_value=self._caps()):
            checks = selfcheck.run_checks(base)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["CPU 架构"]["status"], "ok")
        self.assertIn("Kunpeng 920", by_name["CPU 架构"]["detail"])
        self.assertIn("2 个节点", by_name["NUMA 拓扑"]["detail"])
        self.assertIn("0-7", by_name["NUMA 拓扑"]["detail"])
        self.assertIn("64 KiB", by_name["系统页大小"]["detail"])
        self.assertEqual(by_name["CPU 调频策略"]["status"], "ok")

    def test_unsupported_arch_warns(self):
        from loadsim import selfcheck

        base = {"data_dir": os.path.join(self.tmp, "data"),
                "log_dir": os.path.join(self.tmp, "log"),
                "export_dir": os.path.join(self.tmp, "exports")}
        caps = self._caps(arch="loongarch64", arch_supported=False, machine="loongarch64",
                          layout="loongarch64（16 核）")
        with mock.patch.object(selfcheck, "capability_probe", return_value=caps):
            checks = selfcheck.run_checks(base)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["CPU 架构"]["status"], "warn")
        self.assertIn("aarch64", by_name["CPU 架构"]["hint"])

    def test_governor_warning(self):
        from loadsim import selfcheck

        base = {"data_dir": os.path.join(self.tmp, "data"),
                "log_dir": os.path.join(self.tmp, "log"),
                "export_dir": os.path.join(self.tmp, "exports")}
        with mock.patch.object(selfcheck, "capability_probe",
                               return_value=self._caps(governor="ondemand")):
            checks = selfcheck.run_checks(base)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["CPU 调频策略"]["status"], "warn")
        self.assertIn("performance", by_name["CPU 调频策略"]["hint"])


if __name__ == "__main__":
    unittest.main()
