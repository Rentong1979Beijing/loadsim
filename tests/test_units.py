"""业务单元固定量值（loadsim.units）与服务器基本配置信息（hostinfo.hardware）测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim import units
from loadsim.engines.base import BusinessUnit
from loadsim.hostinfo import hardware


class _Emitter(object):
    def __init__(self):
        self.items = []
        self.progress_rows = []

    def add(self, start_unix, end_unix, duration_us, success=True, bytes_=0, ops=0, error_code=None):
        self.items.append({
            "duration_us": duration_us, "success": success,
            "bytes": bytes_, "ops": ops, "error_code": error_code,
        })

    def progress(self, bytes_=0, ops=0, dur_us=0.0):
        self.progress_rows.append((bytes_, ops, dur_us))

    def tick(self):
        pass


class UnitDefinitionTest(unittest.TestCase):
    """四类业务单元的固定量值必须与需求一致。"""

    def test_compute_unit_is_1_million_modmul(self):
        """一次计算 = 100 万次模乘累加（整数 + 浮点混合，带防优化写回）。"""
        self.assertEqual(units.COMPUTE_UNIT_OPS, 1000000)
        text = units.describe("compute")
        self.assertIn("100 万次", text)
        self.assertIn("模乘累加", text)
        self.assertIn("写回", text)

    def test_memory_unit_is_100mib_8_passes(self):
        """一次访存 = 对 100 MiB 连续内存块执行 8 次完整顺序读写遍历（工作集仍 100 MiB）。"""
        self.assertEqual(units.MEMORY_UNIT_BLOCK_BYTES, 100 * 1024 * 1024)
        self.assertEqual(units.MEMORY_UNIT_PASSES, 8)
        self.assertEqual(units.MEMORY_UNIT_BYTES, 1600 * 1024 * 1024)
        text = units.describe("memory")
        self.assertIn("100 MiB", text)
        self.assertIn("8 次", text)
        self.assertIn("顺序读写", text)

    def test_io_unit_is_40000_4k_random_writes(self):
        self.assertEqual(units.IO_UNIT_OPS, 40000)
        self.assertEqual(units.IO_UNIT_BLOCK_BYTES, 4096)
        text = units.describe("io", {}, {"block_kib": 4})
        self.assertIn("4 万次", text)
        self.assertIn("4 KiB", text)
        self.assertIn("随机写", text)

    def test_network_unit_is_2000_http_gets(self):
        """一次收发 = 完成 2000 次完整 HTTP GET（每次 8 KiB 请求、32 KiB 响应）。"""
        self.assertEqual(units.NET_UNIT_REQS, 2000)
        self.assertEqual(units.NET_REQUEST_BYTES, 8192)
        self.assertEqual(units.NET_RESPONSE_BYTES, 32768)
        self.assertEqual(units.NET_UNIT_BYTES, 40 * 1024)
        self.assertEqual(units.NET_UNIT_TOTAL_BYTES, 2000 * 40 * 1024)
        text = units.describe("network", {}, {"role": "client"})
        self.assertIn("HTTP GET", text)
        self.assertIn("8 KiB", text)
        self.assertIn("32 KiB", text)
        self.assertIn("Keep-Alive", text)
        self.assertIn("2000 次", text)

    def test_network_unit_text_for_server(self):
        server = units.describe("network", {}, {"role": "server"})
        self.assertIn("服务端", server)
        self.assertIn("应答", server)

    def test_rate_label_per_type(self):
        """负载量的调节口径统一为"每秒多少个业务单元"。"""
        self.assertEqual(units.RATE_UNIT, "个/秒")
        self.assertIn("计算单元", units.RATE_LABEL["compute"])
        self.assertIn("遍历", units.RATE_LABEL["memory"])
        self.assertIn("IO", units.RATE_LABEL["io"])
        self.assertIn("HTTP", units.RATE_LABEL["network"])

    def test_quota_can_be_overridden(self):
        self.assertEqual(units.quota("compute", {"unit_ops": 5000}), (5000, 0))
        self.assertEqual(units.quota("memory", {"unit_bytes": 4096}), (0, 4096))
        self.assertEqual(units.quota("io", {"unit_ops": 12}), (12, 0))
        self.assertEqual(units.quota("network", {"unit_reqs": 3}), (3, 0))

    def test_plan_carries_text_and_targets(self):
        plan = units.plan("compute", {}, {})
        self.assertEqual(plan["target_ops"], 1000000)
        self.assertEqual(plan["word"], "一次计算")
        self.assertEqual(plan["rate_unit"], "个/秒")
        self.assertTrue(plan["rate_label"])
        self.assertTrue(plan["text"])

    def test_humanizers(self):
        self.assertEqual(units.human_count(100000000), "1 亿（10000 万）")
        self.assertEqual(units.human_count(200000), "20 万")
        self.assertEqual(units.human_bytes(1024 ** 3), "1 GiB")
        self.assertEqual(units.human_bytes(100 * 1024 ** 3), "100 GiB")


class BusinessUnitQuotaTest(unittest.TestCase):
    """业务单元按固定配额落成，未达配额不提交。"""

    def test_submit_only_when_quota_reached(self):
        em = _Emitter()
        ub = BusinessUnit(em, target_ops=1000)
        for _ in range(9):
            ub.add(ops=100, dur_us=1000)
            self.assertFalse(ub.close(), "未达配额不应提交业务单元")
        self.assertEqual(len(em.items), 0)
        ub.add(ops=100, dur_us=1000)
        self.assertTrue(ub.close(), "达到配额应提交业务单元")
        self.assertEqual(len(em.items), 1)
        self.assertEqual(em.items[0]["ops"], 1000)
        self.assertTrue(em.items[0]["success"])

    def test_bytes_quota(self):
        em = _Emitter()
        ub = BusinessUnit(em, target_bytes=8192)
        ub.add(bytes_=4096, ops=64, dur_us=500)
        self.assertFalse(ub.close())
        ub.add(bytes_=4096, ops=64, dur_us=500)
        self.assertTrue(ub.close())
        self.assertEqual(em.items[0]["bytes"], 8192)

    def test_force_close_submits_partial_unit(self):
        em = _Emitter()
        ub = BusinessUnit(em, target_ops=1000000)
        ub.add(ops=100, dur_us=1000)
        self.assertFalse(ub.close())
        self.assertTrue(ub.close(force=True))
        self.assertEqual(em.items[0]["ops"], 100)

    def test_progress_ratio(self):
        em = _Emitter()
        ub = BusinessUnit(em, target_ops=1000)
        self.assertEqual(ub.progress(), 0.0)
        ub.add(ops=250, dur_us=100)
        self.assertAlmostEqual(ub.progress(), 0.25, places=6)

    def test_failed_slice_marks_unit_failed(self):
        em = _Emitter()
        ub = BusinessUnit(em, target_ops=10)
        ub.add(ops=10, dur_us=100, ok=False, err="IO_ERROR")
        self.assertTrue(ub.close())
        self.assertFalse(em.items[0]["success"])
        self.assertEqual(em.items[0]["error_code"], "IO_ERROR")


class HardwareInfoTest(unittest.TestCase):
    """概览页服务器基本配置：处理器 / 内存 / 存储 / 网络 / 操作系统。"""

    def test_hardware_fields(self):
        tmp = os.path.dirname(os.path.abspath(__file__))
        hw = hardware([tmp], refresh=True)
        for key in ("os", "cpu", "memory", "storage", "network"):
            self.assertIn(key, hw)
        self.assertTrue(hw["os"].get("name"))
        self.assertGreater(hw["cpu"].get("logical_cores") or 0, 0)
        self.assertGreater(hw["memory"].get("total_mib") or 0, 0)
        self.assertTrue(hw["storage"].get("volumes"), "应给出数据目录所在卷的容量")
        self.assertGreater(hw["storage"]["volumes"][0]["total_bytes"], 0)
        self.assertIn("nics", hw["network"])


if __name__ == "__main__":
    unittest.main()
