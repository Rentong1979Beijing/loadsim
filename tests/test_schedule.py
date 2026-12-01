"""调度状态机测试：always / absolute / weekly（含跨午夜）。"""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.schedule import Schedule, resolve_tz

UTC = datetime.timezone.utc


def ts(text):
    return datetime.datetime.fromisoformat(text).timestamp()


class ScheduleTest(unittest.TestCase):
    def test_always(self):
        s = Schedule({"mode": "always"})
        self.assertTrue(s.state_at(ts("2026-03-02T03:00:00+00:00")).active)

    def test_absolute_inside(self):
        s = Schedule({
            "mode": "absolute",
            "start_datetime": "2026-03-02T08:00:00+08:00",
            "end_datetime": "2026-03-02T12:00:00+08:00",
        })
        self.assertTrue(s.state_at(ts("2026-03-02T02:00:00+00:00")).active)   # 10:00 CST
        self.assertFalse(s.state_at(ts("2026-03-01T23:30:00+00:00")).active)  # 07:30 CST 未到开始时间
        self.assertFalse(s.state_at(ts("2026-03-02T05:00:00+00:00")).active)  # 13:00 CST 已结束

    def test_absolute_boundaries(self):
        s = Schedule({
            "mode": "absolute",
            "start_datetime": "2026-03-02T08:00:00+08:00",
            "end_datetime": "2026-03-02T12:00:00+08:00",
        })
        start = ts("2026-03-02T08:00:00+08:00")
        end = ts("2026-03-02T12:00:00+08:00")
        self.assertTrue(s.state_at(start).active)
        self.assertTrue(s.state_at(start + 1).active)
        self.assertFalse(s.state_at(end).active)

    def test_weekly_inside(self):
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "mode": "recurring_weekly",
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
            "start_time": "09:00", "end_time": "18:00",
        })
        # 2026-03-02 是周一
        self.assertTrue(s.state_at(ts("2026-03-02T09:30:00+08:00")).active)
        self.assertFalse(s.state_at(ts("2026-03-02T08:30:00+08:00")).active)
        self.assertFalse(s.state_at(ts("2026-03-02T18:00:00+08:00")).active)
        # 周六
        self.assertFalse(s.state_at(ts("2026-03-07T10:00:00+08:00")).active)

    def test_weekly_cross_midnight(self):
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "mode": "recurring_weekly",
            "days": ["Mon"],
            "start_time": "22:00", "end_time": "06:00",
            "cross_midnight": True,
        })
        # 周一 23:00 与周二 03:00 都应处于窗口内
        self.assertTrue(s.state_at(ts("2026-03-02T23:00:00+08:00")).active)
        self.assertTrue(s.state_at(ts("2026-03-03T03:00:00+08:00")).active)
        self.assertFalse(s.state_at(ts("2026-03-03T06:30:00+08:00")).active)
        # 周二晚上不属于窗口（仅周一）
        self.assertFalse(s.state_at(ts("2026-03-03T23:00:00+08:00")).active)

    def test_weekly_next_boundary(self):
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "mode": "recurring_weekly",
            "days": ["Mon"],
            "start_time": "09:00", "end_time": "18:00",
        })
        st = s.state_at(ts("2026-03-02T08:00:00+08:00"))
        self.assertFalse(st.active)
        self.assertIsNotNone(st.next_change_ts)
        self.assertAlmostEqual(st.next_change_ts, ts("2026-03-02T09:00:00+08:00"), delta=1)

    def test_timezone_fallback(self):
        tz, name, fallback = resolve_tz("Asia/Shanghai")
        self.assertFalse(fallback)
        offset = datetime.datetime(2026, 3, 2, 12, 0, tzinfo=tz).utcoffset()
        self.assertEqual(offset.total_seconds(), 8 * 3600)

    def test_describe(self):
        s = Schedule({"mode": "recurring_weekly", "days": ["Mon"], "start_time": "09:00",
                      "end_time": "18:00", "start_time_hms": (9, 0, 0), "end_time_hms": (18, 0, 0)})
        text = s.describe()
        self.assertIn("每周循环", text)

    def test_multi_window_or(self):
        # 两个绝对窗口，当前时间落在第二个窗口内
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "windows": [
                {"mode": "absolute",
                 "start_datetime": "2026-03-02T08:00:00+08:00",
                 "end_datetime": "2026-03-02T09:00:00+08:00"},
                {"mode": "absolute",
                 "start_datetime": "2026-03-02T10:00:00+08:00",
                 "end_datetime": "2026-03-02T11:00:00+08:00"},
            ],
        })
        # 10:30 CST 处于第二个窗口
        self.assertTrue(s.state_at(ts("2026-03-02T10:30:00+08:00")).active)
        # 09:30 CST 不在任何窗口
        st = s.state_at(ts("2026-03-02T09:30:00+08:00"))
        self.assertFalse(st.active)
        self.assertIsNotNone(st.next_change_ts)
        # 整体未过期（第二个窗口尚未到来但将来会）
        self.assertFalse(st.exhausted)

    def test_multi_window_exhausted(self):
        # 两个绝对窗口都已结束
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "windows": [
                {"mode": "absolute",
                 "start_datetime": "2026-03-02T08:00:00+08:00",
                 "end_datetime": "2026-03-02T09:00:00+08:00"},
                {"mode": "absolute",
                 "start_datetime": "2026-03-02T10:00:00+08:00",
                 "end_datetime": "2026-03-02T11:00:00+08:00"},
            ],
        })
        st = s.state_at(ts("2026-03-02T12:00:00+08:00"))
        self.assertFalse(st.active)
        self.assertTrue(st.exhausted)  # 所有窗口均越过结束时间
        self.assertIsNone(st.next_change_ts)

    def test_multi_window_mixed_not_exhausted(self):
        # 绝对窗口已结束，但每周循环窗口永不过期 → 整体不应过期
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "windows": [
                {"mode": "absolute",
                 "start_datetime": "2026-03-02T08:00:00+08:00",
                 "end_datetime": "2026-03-02T09:00:00+08:00"},
                {"mode": "recurring_weekly", "days": ["Mon"],
                 "start_time": "09:00", "end_time": "18:00"},
            ],
        })
        st = s.state_at(ts("2026-03-03T12:00:00+08:00"))  # 周二：每周窗口(Mon)不生效，绝对窗口已结束
        self.assertFalse(st.active)
        self.assertFalse(st.exhausted)  # 还有每周循环窗口在等待

    def test_multi_window_describe(self):
        s = Schedule({
            "timezone": "Asia/Shanghai",
            "windows": [
                {"mode": "absolute",
                 "start_datetime": "2026-03-02T08:00:00+08:00",
                 "end_datetime": "2026-03-02T09:00:00+08:00"},
                {"mode": "recurring_weekly", "days": ["Mon", "Wed"],
                 "start_time": "09:00", "end_time": "18:00"},
            ],
        })
        text = s.describe()
        self.assertIn("绝对时间段", text)
        self.assertIn("每周循环", text)

    def test_windows_container_backward_compat(self):
        # 旧版单窗口（无 windows 键）仍被兼容为单窗口
        s = Schedule({"mode": "always"})
        self.assertEqual(len(s.windows), 1)
        self.assertTrue(s.state_at(ts("2026-03-02T03:00:00+00:00")).active)

    def test_window_utilization_and_transition(self):
        s = Schedule({"windows": [{"mode": "always", "utilization": 65, "transition_sec": 45}]})
        st = s.state_at(ts("2026-03-02T03:00:00+00:00"))
        self.assertTrue(st.active)
        self.assertEqual(st.utilization, 65.0)
        self.assertEqual(st.transition_sec, 45)
        self.assertEqual(st.to_dict()["utilization"], 65.0)

    def test_window_utilization_absent(self):
        s = Schedule({"mode": "always"})
        st = s.state_at(ts("2026-03-02T03:00:00+00:00"))
        self.assertIsNone(st.utilization)

    def test_absolute_naive_datetime_uses_scenario_timezone(self):
        """datetime-local 提交的本地时间（无偏移量）应按场景时区解释，而不是 UTC。"""
        s = Schedule({"windows": [{
            "mode": "absolute",
            "start_datetime": "2026-03-02T09:00",      # 本机（东八区）09:00，无偏移量
            "end_datetime": "2026-03-02T10:00",
        }]}, "Asia/Shanghai")
        # 2026-03-02T01:30Z = 东八区 09:30，应处于窗口内
        self.assertTrue(s.state_at(ts("2026-03-02T01:30:00+00:00")).active)
        # 若被误当成 UTC，01:30Z 会早于 09:00Z（窗口内却判为未生效）
        self.assertFalse(s.state_at(ts("2026-03-02T08:30:00+00:00")).active)

    def test_absolute_naive_datetime_describe_uses_local(self):
        s = Schedule({"windows": [{
            "mode": "absolute",
            "start_datetime": "2026-03-02T09:00",
            "end_datetime": "2026-03-02T10:00",
        }]}, "Asia/Shanghai")
        text = s.describe()
        self.assertIn("2026-03-02 09:00", text)
        self.assertIn("2026-03-02 10:00", text)


if __name__ == "__main__":
    unittest.main()
