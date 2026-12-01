"""闭环控制（FR-07 / FR-06）：比例-积分-微分 + 抗饱和 + 稳定判定。"""

import time

from .util import clamp


class PID(object):
    """带抗积分饱和与输出限幅的 PID 控制器。

    控制器输出为占空比 / 速率系数（0~1），由负载引擎解释。
    """

    def __init__(self, kp=0.5, ki=0.08, kd=0.02, out_min=0.0, out_max=1.0, deadband=0.0):
        self.kp = float(kp)
        self.ki = float(ki)
        self.kd = float(kd)
        self.out_min = float(out_min)
        self.out_max = float(out_max)
        self.deadband = float(deadband)
        self.integral = 0.0
        self.last_error = None
        self.output = clamp(0.5, self.out_min, self.out_max)

    def reset(self, output=None):
        self.integral = 0.0
        self.last_error = None
        if output is not None:
            self.output = clamp(output, self.out_min, self.out_max)

    def update(self, error, dt):
        """error = (target - actual)，单位与目标一致；dt 秒。"""
        dt = max(1e-3, float(dt))
        if abs(error) < self.deadband:
            error = 0.0
        derivative = 0.0
        if self.last_error is not None:
            derivative = (error - self.last_error) / dt
        self.last_error = error

        candidate_integral = self.integral + error * dt
        p_term = self.kp * error
        d_term = self.kd * derivative
        raw = p_term + self.ki * candidate_integral + d_term

        new_output = clamp(self.output + clamp(raw * 0.25, -0.3, 0.3), self.out_min, self.out_max)

        # 抗饱和：输出已饱和且误差方向继续推动饱和时，不回积
        saturated_high = new_output >= self.out_max and error > 0
        saturated_low = new_output <= self.out_min and error < 0
        if not (saturated_high or saturated_low):
            self.integral = clamp(candidate_integral, -1e6, 1e6)

        self.output = new_output
        return self.output


class HybridController(object):
    """速率型负载的自适应限幅 + PID 精调控制器。

    误差较大时按 ``effort *= (target/actual)^exponent`` 做几何逼近（一次可跨越
    数量级差异，满足 30 秒内进入新稳态的要求），进入精调带后切换为 PID，
    抑制稳态抖动。适用于 IOPS / 带宽 / PPS 等可按比例调节执行量的场景。
    """

    def __init__(self, pid, out_min=0.002, out_max=1.0, exponent=0.6, fine_band=0.3):
        self.pid = pid
        self.out_min = float(out_min)
        self.out_max = float(out_max)
        self.exponent = float(exponent)
        self.fine_band = float(fine_band)
        self.output = 1.0
        self.mode = "coarse"
        self._first = True

    def reset(self, output=1.0):
        self.output = clamp(output, self.out_min, self.out_max)
        self.pid.reset(self.output)
        self.mode = "coarse"
        self._first = True

    def update(self, target, actual, dt):
        if target is None or target <= 0:
            return self.output
        if actual is None or actual <= 0:
            # 无输出（对端未就绪 / 尚未产生业务单元）：小幅提升执行量试探
            self.output = clamp(self.output * 1.5 if self.output > 0 else 0.5,
                                self.out_min, self.out_max)
            self.pid.reset(self.output)
            self.mode = "probe"
            return self.output
        ratio = float(target) / float(actual)
        if abs(ratio - 1.0) <= self.fine_band:
            self.mode = "fine"
            self.pid.output = self.output          # 与粗调结果同步，避免输出跳变
            self.output = clamp(self.pid.update(clamp(ratio - 1.0, -1.0, 1.0), dt),
                                self.out_min, self.out_max)
        else:
            self.mode = "coarse"
            suggested = self.output * (ratio ** self.exponent)
            if self._first:
                # 首次粗调直接按比例折算，避免大偏差下需要多轮 5 秒周期才能收敛
                self.output = suggested
                self._first = False
            else:
                self.output = 0.5 * self.output + 0.5 * suggested
            self.output = clamp(self.output, self.out_min, self.out_max)
            self.pid.reset(self.output)
        return self.output


class StabilityTracker(object):
    """连续 settle_sec 秒处于容差内即判定稳定（FR-07）。"""

    def __init__(self, settle_sec=60.0):
        self.settle_sec = float(settle_sec)
        self.since = None
        self.stable = False
        self.ok_since_start = 0.0

    def update(self, in_tolerance, now=None):
        now = now if now is not None else time.monotonic()
        if in_tolerance:
            if self.since is None:
                self.since = now
            if not self.stable and (now - self.since) >= self.settle_sec:
                self.stable = True
            self.ok_since_start = now - self.since
        else:
            self.since = None
            self.stable = False
            self.ok_since_start = 0.0
        return self.stable

    def markup(self, now=None):
        now = now if now is not None else time.monotonic()
        return {
            "stable": self.stable,
            "stable_for_sec": round((now - self.since), 1) if self.since else 0.0,
            "required_sec": self.settle_sec,
        }


def tolerance_for(load_type, control, target):
    """容差描述（开环模型下统一按"业务单元速率"的相对百分比判定）。"""
    tol = float(control.get("tolerance", 5.0))
    return {"kind": "rel_percent", "value": tol, "unit": "%",
            "text": "±%.0f%%（业务单元速率，个/秒）" % tol}


def within_tolerance(load_type, control, target_value, actual_value):
    """实际下发/完成速率是否落在目标速率容差内。"""
    if actual_value is None or target_value is None:
        return False
    tol = float(control.get("tolerance", 5.0))
    if target_value <= 0:
        return abs(actual_value) <= tol
    return abs(actual_value - target_value) / float(target_value) * 100.0 <= tol


def classify_shortfall(load_type, target, actual, actuator, reason_hint=None):
    """未达标原因归类（开环模型）：本机调度能力 / 目标不可达 / 统计窗口。"""
    if reason_hint:
        return reason_hint
    if actual is None:
        return "指标不可用（当前平台无法采集该指标）"
    if actual <= 0:
        return "未产生业务单元：目标不可达、服务端未监听或工作进程未启动"
    if target and actual < target:
        return ("测试机调度能力不足：已按目标速率下发，但执行侧跟不上"
                "（可增加执行线程/工作进程，或降低目标速率）")
    return "统计窗口内的正常波动"
