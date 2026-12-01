"""闭环控制与达标判定测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.control import (PID, StabilityTracker, classify_shortfall,
                             tolerance_for, within_tolerance)


class PIDTest(unittest.TestCase):
    def test_rises_when_below_target(self):
        pid = PID(kp=0.6, ki=0.1, kd=0.02, out_min=0.0, out_max=1.0)
        pid.reset(0.3)
        before = pid.output
        for _ in range(5):
            pid.update(0.3, 5.0)  # 目标大于实际 -> 正误差
        self.assertGreater(pid.output, before)

    def test_falls_when_above_target(self):
        pid = PID(kp=0.6, ki=0.1, kd=0.02, out_min=0.0, out_max=1.0)
        pid.reset(0.9)
        for _ in range(5):
            pid.update(-0.4, 5.0)
        self.assertLess(pid.output, 0.9)

    def test_output_clamped(self):
        pid = PID(kp=5, ki=1, kd=0, out_min=0.02, out_max=1.0)
        pid.reset(0.5)
        for _ in range(200):
            pid.update(1.0, 1.0)
        self.assertLessEqual(pid.output, 1.0)
        for _ in range(400):
            pid.update(-1.0, 1.0)
        self.assertGreaterEqual(pid.output, 0.02)

    def test_converges(self):
        """静态被控对象 y = 100*u，目标 50，验证 PID 收敛到设定值。"""
        pid = PID(kp=0.8, ki=0.0, kd=0.0, out_min=0.0, out_max=1.0)
        pid.reset(0.2)
        y = 20.0
        for _ in range(80):
            u = pid.update((50.0 - y) / 100.0, 5.0)
            y = 100.0 * u
        self.assertAlmostEqual(y, 50.0, delta=1.0)

    def test_deadband(self):
        pid = PID(kp=1, ki=1, kd=0, deadband=0.5)
        pid.reset(0.5)
        out = pid.update(0.2, 5.0)
        self.assertAlmostEqual(out, 0.5, places=6)


class StabilityTest(unittest.TestCase):
    def test_stable_after_settle(self):
        st = StabilityTracker(settle_sec=60)
        self.assertFalse(st.update(True, 0.0))
        self.assertFalse(st.update(True, 30.0))
        self.assertTrue(st.update(True, 61.0))
        self.assertTrue(st.stable)

    def test_reset_on_violation(self):
        st = StabilityTracker(settle_sec=60)
        st.update(True, 0.0)
        self.assertTrue(st.update(True, 61.0))
        self.assertFalse(st.update(False, 62.0))
        self.assertFalse(st.stable)
        self.assertFalse(st.update(True, 63.0))
        self.assertTrue(st.update(True, 130.0))


class ToleranceTest(unittest.TestCase):
    """开环模型下容差统一按“业务单元速率”的相对百分比判定。"""

    def test_compute_rate_relative(self):
        ctrl = {"tolerance": 5}
        self.assertTrue(within_tolerance("compute", ctrl, 70, 72.9))
        self.assertFalse(within_tolerance("compute", ctrl, 70, 74.9))

    def test_memory_rate_relative(self):
        ctrl = {"tolerance": 5}
        self.assertTrue(within_tolerance("memory", ctrl, 100, 104))
        self.assertFalse(within_tolerance("memory", ctrl, 100, 106))

    def test_io_rate_relative(self):
        ctrl = {"tolerance": 10}
        self.assertTrue(within_tolerance("io", ctrl, 20000, 21800))
        self.assertFalse(within_tolerance("io", ctrl, 20000, 22500))

    def test_zero_target(self):
        ctrl = {"tolerance": 5}
        self.assertTrue(within_tolerance("network", ctrl, 0, 3))
        self.assertFalse(within_tolerance("network", ctrl, 0, 8))

    def test_tolerance_text(self):
        self.assertIn("±5", tolerance_for("compute", {"tolerance": 5}, {})["text"])
        self.assertIn("个/秒", tolerance_for("memory", {"tolerance": 5}, {})["text"])

    def test_shortfall_reason(self):
        self.assertIn("调度能力不足", classify_shortfall("compute", 90, 40, 1.0))
        self.assertIn("未产生业务单元", classify_shortfall("network", 100, 0, 1.0))
        self.assertIn("正常波动", classify_shortfall("compute", 90, 95, 1.0))


if __name__ == "__main__":
    unittest.main()


class HybridControllerTest(unittest.TestCase):
    def _ctl(self):
        from loadsim.control import HybridController
        pid = PID(kp=0.5, ki=0.12, kd=0.02, out_min=0.002, out_max=1.0)
        return HybridController(pid)

    def test_large_overshoot_reduced_in_one_step(self):
        c = self._ctl()
        c.reset(1.0)
        out = c.update(800, 80000, 5.0)     # 实际是目标的 100 倍
        self.assertLess(out, 0.1)

    def test_undershoot_increases(self):
        c = self._ctl()
        c.reset(0.01)
        out = c.update(1000, 100, 5.0)
        self.assertGreater(out, 0.01)

    def test_fine_band_keeps_near_target(self):
        c = self._ctl()
        c.reset(0.02)
        out = c.update(1000, 980, 5.0)
        self.assertAlmostEqual(out, 0.02, delta=0.01)

    def test_bounds(self):
        c = self._ctl()
        c.reset(1.0)
        for _ in range(50):
            out = c.update(1000, 1000000, 5.0)
        self.assertGreaterEqual(out, 0.002)
        for _ in range(200):
            out = c.update(1000, 1, 5.0)
        self.assertLessEqual(out, 1.0)

    def test_zero_actual_probes_up(self):
        c = self._ctl()
        c.reset(0.01)
        self.assertGreater(c.update(100, 0, 5.0), 0.01)
