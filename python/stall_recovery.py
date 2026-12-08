"""Confirm sustained 60-second overcurrent or hardware servo fault for automatic torque release."""
import math

from rl_core import MOUTH_INDEX
from wire import (NO_SERVO_ERRORS, PROTECTION_OVERCURRENT,
                  PROTECTION_OVERHEAT, PROTECTION_VOLTAGE, elapsed_us)


class StallRecovery:
    OVERCURRENT_UNLOAD_US = 60_000_000
    CONFIRM_US = OVERCURRENT_UNLOAD_US
    MAX_GAP_US = 80_000
    MIN_ERROR_DEG = 12.
    STILL_DEG = 1.5
    # 1 servo speed LSB is 4.39 deg/s (2 LSB = 8.79 deg/s); use filtered velocity
    # so 1-2 frame quantization jitter cannot reset stall confirmation.
    STILL_SPEED = 9.
    HARD_FAULT_US = 800_000
    HARD_FAULT_MASK = PROTECTION_OVERHEAT | PROTECTION_VOLTAGE
    MAX_THERMAL_US = 65_000_000
    SETTLE_US = 200_000
    POSE_TOLERANCE_DEG = 5.
    SETTLE_SPEED_DEG_S = 12.
    BODY_SETTLE_RAD_S = math.radians(25.)
    # Mouth gripping an object must never unload the legs and collapse the duck.
    IGNORED_INDICES = (MOUTH_INDEX,)

    # Per-activity (stall_confirm_us, thermal_limit_us):
    # - stall_confirm_us: locked-rotor overcurrent threshold (None = do not trip on pure 0x08 stall).
    # - thermal_limit_us: cumulative overcurrent leaky-bucket fallback regardless of angle error
    #                     (None = accumulate heat without interrupting short bounded actions).
    ACTIVITY_PROFILES = {
        'walk': (OVERCURRENT_UNLOAD_US, OVERCURRENT_UNLOAD_US),
        'sit': (OVERCURRENT_UNLOAD_US, OVERCURRENT_UNLOAD_US),
        'pick': (OVERCURRENT_UNLOAD_US, OVERCURRENT_UNLOAD_US),
        'getup': (OVERCURRENT_UNLOAD_US, OVERCURRENT_UNLOAD_US),
        'dynamic': (None, None),
        'roller': (None, OVERCURRENT_UNLOAD_US),
    }

    def __init__(self):
        self.reset()

    def reset(self):
        self.phase = 'idle'
        self.clear_candidates()
        self.indices = ()
        self.started = None
        self.invalid = False
        self.home = ()
        self.persistent_alarms = {}

    def clear_candidates(self):
        self.candidates = {}
        self.stall_heat = {}
        self.thermal_heat = {}
        self.hard_fault_us = {}
        self.qualified = ()
        self.trigger_reason = None
        self.last_sample = None

    def observe(self, fb, filtered, *, activity='walk', overcurrent_warning_only=False):
        """Use MCU samples so repeated control ticks cannot confirm a stall early."""
        if overcurrent_warning_only and activity == 'walk':
            activity = 'roller'
        stamp = fb.sample_us
        prev = self.last_sample
        dt_us = 0 if prev is None else elapsed_us(stamp, prev)
        gap = prev is not None and dt_us > self.MAX_GAP_US
        self.last_sample = stamp
        if gap:
            self.candidates.clear()
            self.stall_heat.clear()
            dt_us = 0
        errors = fb.servo_errors
        if errors is None:
            self.candidates.clear()
            self.stall_heat.clear()
            self.qualified = ()
            self.trigger_reason = None
            return

        stall_limit_us, thermal_limit_us = self.ACTIVITY_PROFILES.get(activity, self.ACTIVITY_PROFILES['walk'])
        vels = filtered['vels_deg'] if filtered and 'vels_deg' in filtered else fb.velocities
        cool_us = dt_us // 2

        stall_hits = []
        thermal_hits = []
        fault_hits = []
        for i, code in enumerate(errors):
            if i in self.IGNORED_INDICES:
                continue
            online = bool(fb.mask & (1 << i))
            has_oc = bool(code & PROTECTION_OVERCURRENT)
            extra_fault = bool(code & ~PROTECTION_OVERCURRENT)
            hard_fault = bool(code & self.HARD_FAULT_MASK)

            # Channel C: hardware hard faults (overheat 0x04 / voltage 0x01), even on error-only packets.
            if hard_fault:
                if i not in self.hard_fault_us:
                    self.hard_fault_us[i] = 0
                else:
                    self.hard_fault_us[i] += dt_us
                if self.hard_fault_us[i] >= self.HARD_FAULT_US:
                    fault_hits.append(i)
            elif i in self.hard_fault_us:
                remaining = self.hard_fault_us[i] - cool_us
                if remaining <= 0:
                    self.hard_fault_us.pop(i)
                else:
                    self.hard_fault_us[i] = remaining

            # Channel B: cumulative overcurrent thermal leaky bucket (also catches < 12 deg static overload).
            if has_oc:
                if i not in self.thermal_heat:
                    self.thermal_heat[i] = 0
                else:
                    self.thermal_heat[i] = min(self.MAX_THERMAL_US, self.thermal_heat[i] + dt_us)
                if thermal_limit_us is not None and self.thermal_heat[i] >= thermal_limit_us:
                    thermal_hits.append(i)
            elif i in self.thermal_heat:
                remaining = self.thermal_heat[i] - cool_us
                if remaining <= 0:
                    self.thermal_heat.pop(i)
                else:
                    self.thermal_heat[i] = remaining

            # Channel A: locked-rotor stall confirmation with glitch/jitter tolerance.
            effective_stall_limit = self.HARD_FAULT_US if (stall_limit_us is None and extra_fault) else stall_limit_us
            if not online:
                if i in self.stall_heat:
                    remaining = self.stall_heat[i] - cool_us
                    if remaining <= 0:
                        self.stall_heat.pop(i)
                        self.candidates.pop(i, None)
                    else:
                        self.stall_heat[i] = remaining
                continue

            angle = fb.angles[i]
            error = fb.targets[i] - angle
            moved = False
            if i in self.candidates:
                low, high, direction = self.candidates[i]
                low, high = min(low, angle), max(high, angle)
                if high - low > self.STILL_DEG or direction * error <= 0:
                    moved = True
                else:
                    self.candidates[i] = (low, high, direction)

            if moved or abs(error) < self.MIN_ERROR_DEG:
                self.candidates.pop(i, None)
                self.stall_heat.pop(i, None)
                continue

            stalled_sample = (has_oc and effective_stall_limit is not None
                              and abs(vels[i]) <= self.STILL_SPEED)
            if stalled_sample:
                if i not in self.candidates:
                    self.candidates[i] = (angle, angle, error)
                    self.stall_heat[i] = 0
                else:
                    self.stall_heat[i] = self.stall_heat.get(i, 0) + dt_us
                if self.stall_heat[i] >= effective_stall_limit:
                    stall_hits.append(i)
            elif i in self.stall_heat:
                remaining = self.stall_heat[i] - cool_us
                if remaining <= 0:
                    self.stall_heat.pop(i)
                    self.candidates.pop(i, None)
                else:
                    self.stall_heat[i] = remaining

        if fault_hits:
            self.qualified = tuple(fault_hits)
            self.trigger_reason = 'persistent hardware servo fault'
        elif stall_hits:
            self.qualified = tuple(stall_hits)
            self.trigger_reason = 'sustained overcurrent without motion'
        elif thermal_hits:
            self.qualified = tuple(thermal_hits)
            self.trigger_reason = 'sustained overcurrent thermal load'
        else:
            self.qualified = ()
            self.trigger_reason = None

