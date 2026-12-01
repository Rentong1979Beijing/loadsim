"""CPU 主频探测的单元测试（用仿真目录树，不依赖真实硬件）。

覆盖三件事：
* 解析：``/proc/cpuinfo`` 的逐核 cpu MHz 与型号名里的基准主频；
* 选源：MSR 实测优先于 cpufreq、cpufreq 优先于 cpuinfo，都没有就返回空；
* 恒定值判定：数据源连续上报同一个数时标记 frozen，让页面能说"这不是实时值"。
"""

import os
import shutil
import struct
import sys
import tempfile
import unittest
import unittest.mock as mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.cpufreq import (SOURCE_APERF, SOURCE_CPUINFO, SOURCE_CPUFREQ, SOURCE_NONE,
                             CpuFreqReader, parse_cpuinfo_mhz, parse_model_base_mhz)

CPUINFO_FIXTURE = """processor\t: 0
model name\t: Intel(R) Xeon(R) Gold 6230R CPU @ 2.10GHz
cpu MHz\t\t: 2400.000
processor\t: 1
model name\t: Intel(R) Xeon(R) Gold 6230R CPU @ 2.10GHz
cpu MHz\t\t: 2400.000
"""


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class ParseTest(unittest.TestCase):
    def test_per_core_mhz(self):
        self.assertEqual(parse_cpuinfo_mhz(CPUINFO_FIXTURE), [2400.0, 2400.0])

    def test_base_from_model_name_ghz(self):
        self.assertEqual(parse_model_base_mhz(CPUINFO_FIXTURE), 2100.0)

    def test_base_from_model_name_mhz(self):
        text = "model name\t: Some CPU @ 800MHz\n"
        self.assertEqual(parse_model_base_mhz(text), 800.0)

    def test_missing_returns_none(self):
        self.assertEqual(parse_cpuinfo_mhz(""), [])
        self.assertIsNone(parse_model_base_mhz("model name\t: AMD EPYC 7742 64-Core Processor"))


class SourceSelectTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="freq_")
        self.addCleanup(shutil.rmtree, self.root, True)
        _write(os.path.join(self.root, "proc", "cpuinfo"), CPUINFO_FIXTURE)

    def _cpufreq(self, mhz, core=0, governor="powersave"):
        base = os.path.join(self.root, "sys", "devices", "system", "cpu", "cpu%d" % core, "cpufreq")
        _write(os.path.join(base, "scaling_cur_freq"), "%d\n" % int(mhz * 1000))
        _write(os.path.join(base, "cpuinfo_max_freq"), "4000000\n")
        _write(os.path.join(base, "base_frequency"), "2100000\n")
        _write(os.path.join(base, "scaling_governor"), governor + "\n")

    def test_no_driver_falls_back_to_cpuinfo(self):
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        self.assertEqual(rd.source, SOURCE_CPUINFO)
        info = rd.read()
        self.assertEqual(info["cores"], [2400.0, 2400.0])
        self.assertEqual(info["base"], 2100.0)

    def test_cpufreq_beats_cpuinfo(self):
        self._cpufreq(3100.0, 0)
        self._cpufreq(3200.0, 1)
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        self.assertEqual(rd.source, SOURCE_CPUFREQ)
        self.assertEqual(rd.read()["cores"], [3100.0, 3200.0])
        self.assertEqual(rd.nominal, 4000.0)

    def test_nothing_readable_gives_empty(self):
        os.remove(os.path.join(self.root, "proc", "cpuinfo"))
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        self.assertEqual(rd.source, SOURCE_NONE)
        self.assertEqual(rd.read()["cores"], [])


class AperfTest(unittest.TestCase):
    """APERF/MPERF 增量比换算：ratio × 基准主频。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="freq_")
        self.addCleanup(shutil.rmtree, self.root, True)
        _write(os.path.join(self.root, "proc", "cpuinfo"), CPUINFO_FIXTURE)
        for core in (0, 1):
            base = os.path.join(self.root, "sys", "devices", "system", "cpu", "cpu%d" % core, "cpufreq")
            _write(os.path.join(base, "base_frequency"), "2100000\n")
            _write(os.path.join(base, "cpuinfo_max_freq"), "4000000\n")
            _write(os.path.join(base, "scaling_cur_freq"), "2100000\n")
            # /dev/cpu/<n>/msr 用普通文件仿真：偏移 0xE7 / 0xE8 各 8 字节
            path = os.path.join(self.root, "dev", "cpu", str(core), "msr")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(b"\x00" * (0xE8 + 8))

    def test_ratio_scaled_by_base(self):
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        self.addCleanup(rd.close)
        self.assertEqual(rd.source, SOURCE_APERF)
        # 第一次 read() 会读 2 轮（建立基线 + 20 ms 自测窗口），共 4 次；
        # 第二次 read() 读 1 轮，与基线相减得比值 2.1
        pairs = [(0, 0), (0, 0), (0, 0), (0, 0),
                 (2_100_000, 1_000_000), (2_100_000, 1_000_000)]
        with mock.patch.object(rd, "_read_msr_pair", side_effect=pairs):
            rd.read()                      # 建立基线（自测窗口比值为 0，本帧无值）
            info = rd.read()               # 比值 2.1 → 2100 × 2.1 = 4410 MHz
        self.assertEqual(info["cores"], [4410.0, 4410.0])

    def test_zero_mperf_delta_is_skipped(self):
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        # MPERF 一个计数都没涨（计数器不推进 / 被清零），不能拿 0 做除数
        pairs = [(0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0)]
        with mock.patch.object(rd, "_read_msr_pair", side_effect=pairs):
            rd.read()
            info = rd.read()               # mperf 未增长 → 不能拿 0 做除数
        self.assertEqual(info["cores"], [None, None])


class FrozenTest(unittest.TestCase):
    """无驱动时 cpuinfo 常年恒定，必须能被识别出来。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="freq_")
        self.addCleanup(shutil.rmtree, self.root, True)
        _write(os.path.join(self.root, "proc", "cpuinfo"), CPUINFO_FIXTURE)

    def test_static_source_marked_frozen(self):
        rd = CpuFreqReader(root=self.root, msr_autoload=False, static_samples=3)
        flags = [rd.read()["frozen"] for _ in range(4)]
        # static_samples=3：连续 3 次读到同一个恒定值才判定（即第 3 次开始报警）
        self.assertEqual(flags, [False, False, True, True])
        self.assertIn("恒定值", rd.read()["note"])

    def test_varying_source_never_frozen(self):
        self.root2 = tempfile.mkdtemp(prefix="freq_")
        self.addCleanup(shutil.rmtree, self.root2, True)
        rd = CpuFreqReader(root=self.root2, msr_autoload=False, static_samples=2)
        for value in (2400.0, 3000.0, 2400.0):
            with mock.patch.object(rd, "_read_cpuinfo", return_value=[value, value]):
                self.assertFalse(rd.read()["frozen"])
        self.assertEqual(rd.source, SOURCE_NONE)   # 仿真树里没有任何可读来源


class DiagnosticsTest(unittest.TestCase):
    def test_shape(self):
        root = tempfile.mkdtemp(prefix="freq_")
        self.addCleanup(shutil.rmtree, root, True)
        _write(os.path.join(root, "proc", "cpuinfo"), CPUINFO_FIXTURE)
        info = CpuFreqReader(root=root, msr_autoload=False).diagnostics()
        for key in ("cores", "source", "source_label", "nominal", "base",
                    "driver", "governor", "frozen", "note", "core_count"):
            self.assertIn(key, info)
        self.assertEqual(info["core_count"], 2)


if __name__ == "__main__":
    unittest.main()


class MsrPermissionTest(unittest.TestCase):
    """MSR 打不开时必须说清楚原因。

    现场（某台 aarch64 服务器）真实踩过：服务以 loadsim 账号运行，读 /dev/cpu/N/msr 报 EPERM
    （缺 CAP_SYS_RAWIO），主频静默降级为 cpufreq 上报值，曲线还是直线且看不出为什么。
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="freq_")
        self.addCleanup(shutil.rmtree, self.root, True)
        _write(os.path.join(self.root, "proc", "cpuinfo"), CPUINFO_FIXTURE)
        base = os.path.join(self.root, "sys", "devices", "system", "cpu", "cpu0", "cpufreq")
        _write(os.path.join(base, "scaling_cur_freq"), "2100000\n")
        _write(os.path.join(base, "cpuinfo_max_freq"), "4000000\n")

    def test_missing_node_explains_modprobe(self):
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        info = rd.diagnostics()
        self.assertEqual(info["source"], SOURCE_CPUFREQ)
        self.assertIn("modprobe msr", info["msr_error"])
        self.assertIn("未能实测", info["note"])
        self.assertIsNotNone(info["fix_hint"])

    def test_eperm_and_eacces_text(self):
        import errno

        from loadsim.cpufreq import _msr_error_text

        self.assertIn("CAP_SYS_RAWIO",
                      _msr_error_text(PermissionError(errno.EPERM, "Operation not permitted"),
                                      "/dev/cpu/0/msr"))
        self.assertIn("msr 组",
                      _msr_error_text(PermissionError(errno.EACCES, "Permission denied"),
                                      "/dev/cpu/0/msr"))

    def test_readable_msr_has_no_error(self):
        path = os.path.join(self.root, "dev", "cpu", "0", "msr")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"\x00" * (0xE8 + 8))
        rd = CpuFreqReader(root=self.root, msr_autoload=False)
        self.addCleanup(rd.close)
        self.assertEqual(rd.source, SOURCE_APERF)
        self.assertIsNone(rd.diagnostics()["msr_error"])
