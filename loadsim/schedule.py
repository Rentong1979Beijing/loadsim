"""生效模式与调度状态机（FR-08）。

三类模式：always / absolute（绝对时间段）/ recurring_weekly（每周循环，支持跨午夜）。
所有判断以 UTC 时间戳为输入，按场景时区换算到本地时间。
"""

import datetime

from .util import DAYS, UTC, days_cn, from_iso, from_iso_local

try:  # Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

_FIXED_OFFSETS = {
    "asia/shanghai": 8,
    "asia/chongqing": 8,
    "asia/hong_kong": 8,
    "asia/taipei": 8,
    "asia/tokyo": 9,
    "asia/seoul": 9,
    "asia/singapore": 8,
    "asia/kolkata": 5.5,
    "asia/dubai": 4,
    "europe/london": 0,
    "europe/paris": 1,
    "europe/berlin": 1,
    "europe/moscow": 3,
    "america/new_york": -5,
    "america/chicago": -6,
    "america/denver": -7,
    "america/los_angeles": -8,
    "utc": 0,
    "etc/utc": 0,
    "gmt": 0,
}


class ScheduleError(ValueError):
    pass


def _norm_rates(raw):
    """归一化生效时间段的 unit_rates（{load_type: 个/秒}）；无有效值时返回 None。"""
    if not isinstance(raw, dict):
        return None
    out = {}
    for key, value in raw.items():
        name = str(key or "").strip().lower()
        if name not in ("compute", "memory", "io", "network"):
            continue
        try:
            rate = float(value)
        except (TypeError, ValueError):
            continue
        if rate > 0:
            out[name] = round(rate, 4)
    return out or None


def system_tz():
    return datetime.datetime.now().astimezone().tzinfo


def _hms(text, default):
    if not text:
        return default
    try:
        parts = str(text).strip().split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        s = int(float(parts[2])) if len(parts) > 2 else 0
        if 0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59:
            return (h, m, s)
    except (ValueError, IndexError):
        pass
    return default


def resolve_tz(name):
    """解析 IANA 时区名；不可用时退回系统时区。返回 (tzinfo, resolved_name, fallback)。"""
    if not name:
        tz = system_tz()
        return tz, getattr(tz, "key", None) or str(tz), False
    key = str(name).strip()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(key), key, False
        except Exception:
            pass
    offset = _FIXED_OFFSETS.get(key.lower())
    if offset is not None:
        return datetime.timezone(datetime.timedelta(hours=offset), key), key, False
    tz = system_tz()
    return tz, "%s(未识别，回退系统时区 %s)" % (key, tz), True


class WindowState(object):
    __slots__ = ("active", "window_key", "reason", "next_change_ts", "window_start_ts",
                 "window_end_ts", "exhausted", "windows", "utilization", "transition_sec",
                 "unit_rates")

    def __init__(self, active, window_key=None, reason="", next_change_ts=None,
                 window_start_ts=None, window_end_ts=None, exhausted=False, windows=None,
                 utilization=None, transition_sec=None, unit_rates=None):
        self.active = active
        self.window_key = window_key
        self.reason = reason
        self.next_change_ts = next_change_ts
        self.window_start_ts = window_start_ts
        self.window_end_ts = window_end_ts
        self.exhausted = exhausted
        self.windows = windows
        #: 该生效时间段对应的设备平均利用率（百分比）；None 表示沿用场景级利用率
        self.utilization = utilization
        #: 切换到该时间段时的平滑过渡时长（秒），0 表示立即切换
        self.transition_sec = transition_sec
        #: 该生效时间段直接指定的业务单元加载速度（{load_type: 个/秒}），None 表示沿用场景级速率
        self.unit_rates = dict(unit_rates) if unit_rates else None

    def to_dict(self):
        return {
            "active": self.active,
            "window_key": self.window_key,
            "reason": self.reason,
            "next_change_ts": self.next_change_ts,
            "window_start_ts": self.window_start_ts,
            "window_end_ts": self.window_end_ts,
            "exhausted": self.exhausted,
            "windows": self.windows,
            "utilization": self.utilization,
            "transition_sec": self.transition_sec,
            "unit_rates": self.unit_rates,
        }

    def __repr__(self):
        return "<WindowState active=%s key=%s reason=%s>" % (self.active, self.window_key, self.reason)


class Window(object):
    """单个生效时间窗口：always / absolute / recurring_weekly。"""

    def __init__(self, cfg, default_tz=""):
        self.raw = cfg or {}
        self.mode = self.raw.get("mode", "always")
        self.tz_name = self.raw.get("timezone") or default_tz or ""
        self.tz, self.tz_resolved, self.tz_fallback = resolve_tz(self.tz_name)
        self.days = list(self.raw.get("days") or [])
        self.start_hms = self.raw.get("start_time_hms") or _hms(self.raw.get("start_time"), (0, 0, 0))
        self.end_hms = self.raw.get("end_time_hms") or _hms(self.raw.get("end_time"), (23, 59, 59))
        self.cross_midnight = bool(self.raw.get("cross_midnight", False))
        # 绝对时间段：无时区信息时按窗口/场景时区解释（datetime-local 输入为设备本地时间），
        # 否则会被当成 UTC，造成东八区 8 小时的偏差、到点不触发。
        self.start_ts = (from_iso_local(self.raw["start_datetime"], self.tz)
                         if self.raw.get("start_datetime") else None)
        self.end_ts = (from_iso_local(self.raw["end_datetime"], self.tz)
                       if self.raw.get("end_datetime") else None)
        # 每个生效时间段可单独指定设备平均利用率与平滑过渡时长
        util = self.raw.get("utilization")
        try:
            self.utilization = float(util) if util is not None else None
        except (TypeError, ValueError):
            self.utilization = None
        try:
            self.transition_sec = int(self.raw.get("transition_sec") or 0)
        except (TypeError, ValueError):
            self.transition_sec = 0
        # 每个生效时间段可直接指定各类型业务单元的加载速度（个/秒）
        self.unit_rates = _norm_rates(self.raw.get("unit_rates"))

    # ------------------------------------------------------------------ public
    def state_at(self, ts=None):
        ts = ts if ts is not None else datetime.datetime.now(UTC).timestamp()
        if self.mode == "always":
            return WindowState(True, window_key="always", reason="一直有效",
                               utilization=self.utilization, transition_sec=self.transition_sec,
                               unit_rates=self.unit_rates)
        if self.mode == "absolute":
            return self._absolute(ts)
        return self._weekly(ts)

    def exhausted(self, ts=None):
        """该窗口是否再也不可能生效。always / recurring_weekly 永不过期；"
        absolute 仅当已越过结束时间才过期。"""
        ts = ts if ts is not None else datetime.datetime.now(UTC).timestamp()
        if self.mode == "absolute":
            return self.end_ts is not None and ts >= self.end_ts
        return False

    def next_change(self, ts=None):
        st = self.state_at(ts)
        return st.next_change_ts

    def describe(self):
        if self.mode == "always":
            return "一直有效（Until stopped）"
        if self.mode == "absolute":
            return "绝对时间段 %s ~ %s (%s)" % (
                self._fmt_min(self.start_ts) if self.start_ts else self.raw.get("start_datetime"),
                self._fmt_min(self.end_ts) if self.end_ts else self.raw.get("end_datetime"),
                self.tz_resolved)
        text = "每周循环 %s %s-%s%s (%s)" % (
            days_cn(self.days), self.raw.get("start_time"), self.raw.get("end_time"),
            "，跨午夜" if self.cross_midnight else "", self.tz_resolved)
        return text

    # ----------------------------------------------------------------- internal
    def _absolute(self, ts):
        if self.start_ts is None or self.end_ts is None:
            return WindowState(False, reason="绝对时间段配置缺失")
        key = "abs:%d" % int(self.start_ts)
        if ts < self.start_ts:
            return WindowState(False, key, "未到开始时间", self.start_ts, self.start_ts, self.end_ts,
                               utilization=self.utilization, transition_sec=self.transition_sec,
                               unit_rates=self.unit_rates)
        if ts >= self.end_ts:
            return WindowState(False, key, "已过结束时间", None, self.start_ts, self.end_ts,
                               utilization=self.utilization, transition_sec=self.transition_sec,
                               unit_rates=self.unit_rates)
        return WindowState(True, key, "处于绝对时间段内", self.end_ts, self.start_ts, self.end_ts,
                           utilization=self.utilization, transition_sec=self.transition_sec,
                           unit_rates=self.unit_rates)

    def _local(self, ts):
        return datetime.datetime.fromtimestamp(ts, self.tz)

    def _day_window(self, day):
        """给定本地日期，返回该日调度窗口 (start, end)，不适用时返回 None。"""
        if self.days and DAYS[day.weekday()] not in self.days:
            return None
        start = datetime.datetime.combine(day, datetime.time(*self.start_hms), tzinfo=self.tz)
        end = datetime.datetime.combine(day, datetime.time(*self.end_hms), tzinfo=self.tz)
        if self.cross_midnight or end <= start:
            end = end + datetime.timedelta(days=1)
        return start, end

    def _weekly(self, ts):
        local = self._local(ts)
        today = local.date()
        for delta in (-1, 0):
            day = today + datetime.timedelta(days=delta)
            win = self._day_window(day)
            if win:
                s_ts, e_ts = win[0].timestamp(), win[1].timestamp()
                if s_ts <= ts < e_ts:
                    return WindowState(True, "wk:%d" % int(s_ts), "处于每周生效窗口内",
                                      e_ts, s_ts, e_ts, utilization=self.utilization,
                                      transition_sec=self.transition_sec,
                                      unit_rates=self.unit_rates)
        next_start = None
        for delta in range(0, 9):
            day = today + datetime.timedelta(days=delta)
            win = self._day_window(day)
            if not win:
                continue
            s_ts = win[0].timestamp()
            if s_ts > ts:
                next_start = s_ts
                break
        if next_start is None:
            return WindowState(False, None, "不在每周生效窗口内")
        return WindowState(False, None, "不在每周生效窗口内，%s 进入窗口" % self._fmt(next_start), next_start)

    def _fmt(self, ts):
        return datetime.datetime.fromtimestamp(ts, self.tz).strftime("%Y-%m-%d %H:%M:%S %Z")

    def _fmt_min(self, ts):
        return datetime.datetime.fromtimestamp(ts, self.tz).strftime("%Y-%m-%d %H:%M")


class Schedule(object):
    """解析后的调度器，支持多个生效时间窗口（always / absolute / recurring_weekly 任意组合）。

    整体生效 = 任意窗口生效；整体过期 = 所有窗口均再不可能生效
    （仅当全部为 absolute 且均已结束才过期，否则将持续等待后续窗口）。
    """

    def __init__(self, cfg, scenario_tz=""):
        if isinstance(cfg, dict):
            self.tz_name = cfg.get("timezone") or scenario_tz or ""
            wins = cfg.get("windows")
            if wins is None:
                wins = [cfg]          # 兼容旧版单窗口配置
        elif isinstance(cfg, list):
            self.tz_name = scenario_tz or ""
            wins = cfg
        else:
            wins = []
            self.tz_name = scenario_tz or ""
        if not isinstance(wins, list):
            wins = [wins] if wins else []
        self.windows = [Window(w, self.tz_name) for w in wins]
        # 没有任何窗口时，默认一直有效（与旧版默认 mode=always 一致）
        if not self.windows:
            self.windows = [Window({"mode": "always"}, self.tz_name)]

    # ------------------------------------------------------------------ public
    def state_at(self, ts=None):
        ts = ts if ts is not None else datetime.datetime.now(UTC).timestamp()
        active = []
        for w in self.windows:
            st = w.state_at(ts)
            if st.active:
                active.append(w)
        if active:
            win = active[0]
            st = win.state_at(ts)
            st.windows = [w.describe() for w in self.windows]
            return st
        # 未生效：计算下一次变更与整体是否过期
        nexts = [w.next_change(ts) for w in self.windows if w.next_change(ts)]
        next_change = min(nexts) if nexts else None
        exhausted = bool(self.windows) and all(w.exhausted(ts) for w in self.windows)
        return WindowState(False, reason="不在任何生效窗口内", next_change_ts=next_change,
                           exhausted=exhausted, windows=[w.describe() for w in self.windows])

    def is_active(self, ts=None):
        return self.state_at(ts).active

    def describe(self):
        if not self.windows or (len(self.windows) == 1 and self.windows[0].mode == "always"):
            return "一直有效（Until stopped）"
        return "；".join(w.describe() for w in self.windows)

    def next_boundary(self, ts=None):
        return self.state_at(ts).next_change_ts
