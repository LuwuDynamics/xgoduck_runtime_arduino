"""Tests for controlled auto-recovery after transient IMU faults during policy mode."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from controller import (
    Controller,
    IMU_DISARM_REASON,
    IMU_RECOVERY_BREAKER_REASON,
    IMU_RECOVERY_STABLE_S,
    IMU_RECOVERY_WINDOW_S,
)
from servo_feedback_log import ServoFeedbackLog
import wire


class ImuAutoRecoveryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'servo-feedback.log'
        self.bridge = Mock()
        self.controller = Controller(self.bridge, imu_calibration_path=Path(directory.name) / 'imu.json')
        self.log = self.controller.servo_feedback_log = ServoFeedbackLog(self.path)
        self.now = 100.0
        self.seq = 0
        self.clock = patch('controller.time.monotonic', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def frame(
        self,
        *,
        enabled=True,
        imu_ok=True,
        missing=0,
        acc=(0, 0, -4096),
        gyro=(0, 0, 0),
        imu_age_us=0,
        errors=None,
    ):
        self.seq += 1
        sample_us = int(round(self.now * 1_000_000)) & 0xFFFFFFFF
        imu_us = (sample_us - int(imu_age_us)) & 0xFFFFFFFF
        mask = wire.ALL_MASK ^ missing
        detail = b''
        if errors is not None:
            detail = wire.STATE_REPLY_DETAIL.pack(0, 0, bytes(errors))
            if mask == wire.ALL_MASK:
                # DQS2 v3 carries reply detail only when a servo is missing or explicitly attached;
                # clear one mask bit only if caller passed missing, otherwise pack detail with v2/v3 rule.
                # Note: wire.decode_state accepts detail whenever len == STATE + STATE_REPLY_DETAIL.
                pass
        pkt = wire.STATE.pack(
            b'DQS2', 3,
            int(imu_ok) | (2 if enabled else 0),
            mask,
            self.seq,
            sample_us,
            imu_us,
            0, 0, 10000, 500, 0, 0, 0,
            acc[0], acc[1], acc[2],
            gyro[0], gyro[1], gyro[2],
            *([0.0] * 15 + [0.0] * 15 + [0.0] * 15),
        )
        # wire.decode_state allows detail only when mask != ALL_MASK; mimic MCU reply detail rule
        # or pass errors via STATE_REPLY_DETAIL by setting detail when mask != ALL_MASK.
        if errors is not None:
            if mask == wire.ALL_MASK:
                pkt = wire.STATE.pack(
                    b'DQS2', 3,
                    int(imu_ok) | (2 if enabled else 0),
                    mask ^ 1,
                    self.seq,
                    sample_us,
                    imu_us,
                    0, 0, 10000, 500, 0, 0, 0,
                    acc[0], acc[1], acc[2],
                    gyro[0], gyro[1], gyro[2],
                    *([0.0] * 15 + [0.0] * 15 + [0.0] * 15),
                ) + detail
            else:
                pkt += detail
        self.controller.receive(pkt)

    def advance(self, dt=0.02, **frame_kwargs):
        self.now += dt
        self.frame(**frame_kwargs)
        self.controller.step()

    def last_sent_mode(self):
        calls = [c for c in self.bridge.notify.call_args_list if c.args and c.args[0] == 'duck_command']
        self.assertTrue(calls, 'expected duck_command bridge notifications')
        payload = calls[-1].args[1]
        return wire.COMMAND.unpack(payload)[4]

    def rows(self):
        self.log.close()
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def enter_policy(self):
        self.frame(enabled=True, imu_ok=True)
        self.controller.set_mode('policy')
        self.advance(enabled=True, imu_ok=True)
        self.assertEqual(self.controller.mode, 'policy')

    def test_transient_imu_invalid_in_policy_disarms_then_auto_recovers_when_still(self):
        self.enter_policy()
        # Simulate impact: IMU drops while lying on back (acc_x = +1g once recovered).
        self.advance(enabled=False, imu_ok=False)
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertEqual(self.last_sent_mode(), wire.DISARM)
        st = self.controller.status()
        self.assertTrue(st['imu_recovery']['active'])
        self.assertEqual(st['last_error'], IMU_DISARM_REASON)

        # Stay down for 1.4 s while MCU re-initializes QMI8658.
        for _ in range(70):
            self.advance(enabled=False, imu_ok=False)
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertTrue(self.controller.status()['imu_recovery']['active'])

        # IMU recovers cleanly while robot is lying still on its back (+1 g on X axis).
        # Must NOT re-arm before IMU_RECOVERY_STABLE_S has elapsed.
        for _ in range(15):  # 0.30 s < 0.35 s
            self.advance(enabled=False, imu_ok=True, acc=(4096, 0, 0))
            self.assertEqual(self.controller.mode, 'shadow')
            self.assertEqual(self.last_sent_mode(), wire.DISARM)

        # Cross the 0.35 s continuous stability threshold -> auto re-arm into policy!
        for _ in range(5):
            self.advance(enabled=False, imu_ok=True, acc=(4096, 0, 0))
            if self.controller.mode == 'policy':
                break

        self.assertEqual(self.controller.mode, 'policy')
        self.assertEqual(self.last_sent_mode(), wire.ARM)
        st = self.controller.status()
        self.assertFalse(st['imu_recovery']['active'])
        self.assertEqual(st['imu_recovery']['count'], 1)
        self.assertEqual(st['imu_recovery']['last_outcome'], 'recovered')
        self.assertEqual(st['last_error'], '')

        # Because the robot is lying on its back (+1g on X), recovery transitions to getup!
        for _ in range(10):  # 0.20 s > 0.15 s fall confirmation
            self.advance(enabled=True, imu_ok=True, acc=(4096, 0, 0))
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        self.assertEqual(self.controller.status()['active_model'], 'xgoduck_getup.onnx')

        events = [r['event'] for r in self.rows()]
        self.assertIn('imu_feedback_disarm', events)
        self.assertIn('imu_auto_recovered', events)

    def test_human_pickup_or_motion_blocks_recovery_until_timeout(self):
        self.enter_policy()
        self.advance(enabled=False, imu_ok=False)
        self.assertTrue(self.controller.status()['imu_recovery']['active'])

        # IMU returns, but human is picking up / rotating the duck (gyro = 60 deg/s = 1920 LSB).
        steps = int((IMU_RECOVERY_WINDOW_S + 0.2) / 0.02)
        for _ in range(steps):
            self.advance(enabled=False, imu_ok=True, gyro=(1920, 0, 0))
            self.assertEqual(self.controller.mode, 'shadow')

        st = self.controller.status()
        self.assertFalse(st['imu_recovery']['active'])
        self.assertEqual(st['imu_recovery']['count'], 0)
        self.assertEqual(st['imu_recovery']['last_outcome'], 'timeout')

        events = [(r['event'], r.get('reason')) for r in self.rows()]
        self.assertIn(('imu_recovery_aborted', 'timeout'), events)

    def test_manual_shadow_or_off_cancels_pending_auto_recovery(self):
        self.enter_policy()
        self.advance(enabled=False, imu_ok=False)
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertTrue(self.controller.status()['imu_recovery']['active'])

        # User explicitly clicks shadow/disarm even though mode is already 'shadow'.
        self.controller.set_mode('shadow')
        st = self.controller.status()
        self.assertFalse(st['imu_recovery']['active'])
        self.assertEqual(st['imu_recovery']['last_outcome'], 'manual')

        # Even after IMU becomes healthy and still for > 1 s, must stay disarmed.
        for _ in range(60):
            self.advance(enabled=False, imu_ok=True)
            self.assertEqual(self.controller.mode, 'shadow')

    def test_hold_mode_never_auto_recovers(self):
        self.frame(enabled=True, imu_ok=True)
        self.controller.set_mode('hold')
        self.advance(enabled=True, imu_ok=True)
        self.advance(enabled=False, imu_ok=False)
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertFalse(self.controller.status()['imu_recovery']['active'])

        for _ in range(40):
            self.advance(enabled=False, imu_ok=True)
            self.assertEqual(self.controller.mode, 'shadow')

    def test_servo_alarm_aborts_auto_recovery(self):
        self.enter_policy()
        self.advance(enabled=False, imu_ok=False)
        self.assertTrue(self.controller.status()['imu_recovery']['active'])

        # Overcurrent alarm (0x08) on servo 10 arrives while waiting.
        errs = [0] * 15
        errs[0] = wire.PROTECTION_OVERCURRENT
        self.advance(enabled=False, imu_ok=True, errors=errs)
        st = self.controller.status()
        self.assertFalse(st['imu_recovery']['active'])
        self.assertEqual(st['imu_recovery']['last_outcome'], 'fault')

        for _ in range(40):
            self.advance(enabled=False, imu_ok=True)
            self.assertEqual(self.controller.mode, 'shadow')

    def test_circuit_breaker_cooldown_locks_on_quick_recurrence(self):
        self.enter_policy()
        # 1st transient fault -> recovers after ~0.4 s.
        self.advance(enabled=False, imu_ok=False)
        for _ in range(25):
            self.advance(enabled=False, imu_ok=True)
            if self.controller.mode == 'policy':
                break
        self.assertEqual(self.controller.mode, 'policy')
        self.assertEqual(self.controller.status()['imu_recovery']['count'], 1)

        # 2nd fault occurs only 2 s later (< 10 s cooldown) -> circuit breaker locks!
        for _ in range(100):
            self.advance(enabled=True, imu_ok=True)
        self.advance(enabled=False, imu_ok=False)
        st = self.controller.status()
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertFalse(st['imu_recovery']['active'])
        self.assertEqual(st['imu_recovery']['last_outcome'], 'breaker')
        self.assertEqual(st['last_error'], IMU_RECOVERY_BREAKER_REASON)

        # Stays permanently disarmed and preserves breaker error message even after IMU returns.
        for _ in range(40):
            self.advance(enabled=False, imu_ok=True)
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertEqual(self.controller.status()['last_error'], IMU_RECOVERY_BREAKER_REASON)

    def test_circuit_breaker_rate_limit_allows_two_per_60s_then_locks_third(self):
        self.enter_policy()
        for expected_count in (1, 2):
            self.advance(enabled=False, imu_ok=False)
            for _ in range(25):
                self.advance(enabled=False, imu_ok=True)
                if self.controller.mode == 'policy':
                    break
            self.assertEqual(self.controller.mode, 'policy')
            self.assertEqual(self.controller.status()['imu_recovery']['count'], expected_count)
            # Run healthy past the 10 s cooldown, still inside the 60 s window.
            self.now += 15.0
            self.frame(enabled=True, imu_ok=True)
            self.controller.step()

        # 3rd fault within 60 s must trip the rate-limit breaker.
        self.advance(enabled=False, imu_ok=False)
        st = self.controller.status()
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertFalse(st['imu_recovery']['active'])
        self.assertEqual(st['imu_recovery']['last_outcome'], 'breaker')
        self.assertEqual(st['last_error'], IMU_RECOVERY_BREAKER_REASON)

        events = [(r['event'], r.get('reason')) for r in self.rows()]
        self.assertIn(('imu_recovery_blocked', 'rate_limit'), events)

    def test_imu_invalid_followed_by_bridge_recovery_extends_window_and_recovers(self):
        self.enter_policy()
        # 1. Transient imu_invalid fires first (starts 3.0 s window).
        self.advance(enabled=False, imu_ok=False)
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertTrue(self.controller.status()['imu_recovery']['active'])

        # 2. Immediately followed by a 4.5 s STM32 Motion Bridge recovery (longer than 3.0 s!).
        self.controller.bridge_recovery = dict(source='feedback', started=self.now)
        for _ in range(225):  # 4.5 s
            self.now += 0.02
            self.controller.step()
            self.assertEqual(self.controller.mode, 'shadow')
            self.assertTrue(self.controller.status()['imu_recovery']['active'])

        # 3. Motion Bridge recovers while robot lies still on its back (+1 g on X); waits 0.35 s then resumes!
        self.controller.bridge_recovery = None
        for _ in range(25):
            self.advance(enabled=False, imu_ok=True, acc=(4096, 0, 0))
            if self.controller.mode == 'policy':
                break
        self.assertEqual(self.controller.mode, 'policy')
        self.assertEqual(self.last_sent_mode(), wire.ARM)
        self.assertEqual(self.controller.status()['imu_recovery']['count'], 1)


if __name__ == '__main__':
    unittest.main()
