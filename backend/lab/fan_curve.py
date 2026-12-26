"""Measured RPM interpolation for the broker's per-GPU Custom mode."""
import json
import re
import stat


FLOOR_PWM = 65
MAX_PWM = 255
IDLE_C = 37
LOAD_C = 67
FULL_C = 72


def interpolate(value, lower_x, lower_y, upper_x, upper_y):
    return lower_y + (upper_y - lower_y) * (value - lower_x) / (upper_x - lower_x)


class FanCurve:
    def __init__(self, points, idle_pwm, load_rpm):
        if not points or points[0][0] != FLOOR_PWM or points[-1][0] != MAX_PWM:
            raise ValueError("RPM measurements must span 65–255 PWM")
        if any(type(pwm) is not int or type(rpm) is not int or rpm <= 0 for pwm, rpm in points):
            raise ValueError("RPM measurements must be positive integers")
        pairs = list(zip(points, points[1:]))
        if any(a[0] >= b[0] or a[1] > b[1] for a, b in pairs) or points[0][1] >= points[-1][1]:
            raise ValueError("RPM measurements must be monotonic as PWM increases")
        if type(idle_pwm) is not int or not FLOOR_PWM <= idle_pwm < MAX_PWM:
            raise ValueError("Invalid idle PWM")
        self.points = points
        self.idle_pwm = idle_pwm
        self.idle_rpm = round(self.rpm_at(idle_pwm))
        self.full_rpm = points[-1][1]
        if type(load_rpm) is not int or not self.idle_rpm <= load_rpm <= self.full_rpm:
            raise ValueError("Invalid 67 C target RPM")
        self.load_rpm = load_rpm

    def rpm_at(self, pwm):
        for (first_pwm, first_rpm), (last_pwm, last_rpm) in zip(self.points, self.points[1:]):
            if pwm <= last_pwm:
                return interpolate(pwm, first_pwm, first_rpm, last_pwm, last_rpm)
        return self.points[-1][1]

    def duty(self, temp):
        if temp >= FULL_C:
            return MAX_PWM
        if temp <= IDLE_C:
            return self.idle_pwm
        if temp <= LOAD_C:
            rpm = interpolate(temp, IDLE_C, self.idle_rpm, LOAD_C, self.load_rpm)
        else:
            rpm = interpolate(temp, LOAD_C, self.load_rpm, FULL_C, self.full_rpm)
        if rpm <= self.idle_rpm:
            return self.idle_pwm
        for (first_pwm, first_rpm), (last_pwm, last_rpm) in zip(self.points, self.points[1:]):
            if rpm <= last_rpm:
                pwm = round(interpolate(rpm, first_rpm, first_pwm, last_rpm, last_pwm))
                return min(MAX_PWM, max(self.idle_pwm, pwm))
        return MAX_PWM


def load_curves(path, channels):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("Expected a root-owned curve configuration")
    if info.st_size > 16384:
        raise ValueError("Curve configuration too large")
    entries = json.loads(path.read_text())
    if set(entries) != set(channels):
        raise ValueError("Expected both fan curves")
    identities, curves = {}, {}
    for channel in channels:
        entry = entries[channel].copy()
        identity = entry.pop("gpu_uuid")
        if not re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", identity):
            raise ValueError("Invalid GPU UUID")
        identities[channel] = identity
        curves[channel] = FanCurve(**entry)
    if len(set(identities.values())) != len(channels):
        raise ValueError("Each curve needs a separate GPU")
    return identities, curves