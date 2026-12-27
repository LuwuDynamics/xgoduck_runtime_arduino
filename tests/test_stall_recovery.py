import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from controller import Controller
from motion_access import MotionAccess
from rl_core import MOTOR_IDS
import wire


class MotionFeedbackCase(unittest.TestCase):
    def setUp(self):
        self.c = Controller(Mock())
        self.now = 20.
        clock = patch('controller.time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        original_update = self.c.filter.update
        def filtered(*args, **kwargs):
            return dict(original_update(*args, **kwargs), grav=self.gravity, gyro_rad=self.gyro, imu_fusion_ready=True)
        self.c.filter.update = filtered
        self.gyro = (0., 0., 0.)
        self.seq = 0
        self.c.mode = 'policy'
        self.c.servo_feedback_log = Mock()
        self.angles = [0.] * 15
        self.targets = [0.] * 15
        # Measured positions and commanded targets from the .219 stall.
        self.joints = [MOTOR_IDS.index(sid) for sid in (12, 21)]
        for i, actual, target in zip(self.joints, (-50.02, 31.03), (65.90, 96.83)):
            self.angles[i], self.targets[i] = actual, target

    def frame(self, alarms=(12, 21), *, enabled=True, mask=wire.ALL_MASK, gravity=(0, 0, -1), speed=0., echo=True, code=8):
        self.seq += 1
        self.now += .02
        us = self.seq * 20000
        self.gravity = gravity
        targets = self.targets
        status = wire.STATE.pack(b'DQS2', 2, 1 + 2 * enabled, mask,
            self.seq, us, us, self.c.seq, 0, 10000, 500, 0, 0, 0, 0, 0, -16384, 0, 0, 0,
            *self.angles, *([speed] * 15), *targets)
        codes = bytes(code if sid in alarms else 0 for sid in MOTOR_IDS)
        if alarms or mask != wire.ALL_MASK:
            status += wire.STATE_REPLY_DETAIL.pack(0, 0, codes)
        self.c.receive(status)
        self.c.step()
        packet = self.c.bridge.notify.call_args.args[1]
        cmd = wire.COMMAND.unpack(packet)
        return cmd[4], cmd[-15:]


class RollerStopTest(MotionFeedbackCase):
    def setUp(self):
        super().setUp()
        self.c.set_roller_mode(True)
        self.home = self.c.policy.default_deg
        self.angles = self.home[:]
        self.angles[1] += 24.
        self.angles[6] -= 18.
        action = [.25] * 14
        self.c.policy.infer = Mock(return_value=action)
        self.driving = self.c.policy.action_to_deg(action)

    def move(self, vx=.25, yaw=0.):
        self.c.command(twist=[vx, 0., yaw])
        self.frame(())

    def release(self):
        return self.c.command(twist=[0., 0., 0.], roller_release=True)['roller_gliding']

    def phase(self):
        return self.c.status()['roller']['stop_phase']

    def test_decelerates_in_closed_loop_policy_without_open_loop_override_and_confirms_stance(self):
        self.move()
        self.assertTrue(self.release())
        for _ in range(25):  # 0.50 s of closed-loop deceleration while splayed.
            self.frame(())
            self.assertTrue(self.release())
        self.assertEqual(self.phase(), 'gliding')
        self.assertEqual(self.c.policy.infer.call_args.args[4], [0., 0., 0.])
        # Policy outputs are NEVER clamped or overwritten open-loop.
        self.assertEqual(self.c.last_action[:10], self.driving[:10])
        self.angles = self.home[:]
        self.angles[4] += 5.2  # Slight ankle load error (<= 8°) is allowed.
        self.c.command(mouth=12.)
        for _ in range(15):
            self.release()
            _, target = self.frame((), speed=20.)
            self.assertEqual(list(target[:10]), self.driving[:10])
            self.assertEqual(target[-1], 12.)
        self.assertEqual(self.phase(), 'gliding')  # Still moving too fast.
        for _ in range(12):
            self.release()
            self.frame(())
        self.assertEqual(self.phase(), 'idle')
        self.assertEqual(self.c.status()['roller']['glide_result'], 'stance_confirmed')
        # Policy remains live in closed-loop balance after confirmation.
        self.assertEqual(list(self.frame(())[1][:10]), self.driving[:10])
        self.move(-.1)
        self.assertEqual(self.phase(), 'idle')
        self.assertEqual(self.c.twist, [-.1, 0., 0.])

    def test_manual_repush_immediately_takes_over_and_glide_times_out_cleanly(self):
        # Repush during gliding takes over immediately (never locked out).
        self.move(-.36, .42)
        self.assertTrue(self.release())
        for _ in range(10):
            self.release()
            self.frame((11, 21), speed=15.)
        self.assertEqual(self.phase(), 'gliding')
        self.c.command(twist=[.2, 0., -.3])
        self.assertEqual(self.phase(), 'idle')
        self.assertEqual(self.c.status()['roller']['glide_result'], 'manual_input')
        self.assertEqual(self.c.twist, [.2, 0., -.3])

        # Splayed legs time out cleanly after GLIDE_TIMEOUT_S instead of stalling forever.
        self.move(.3)
        self.assertTrue(self.release())
        for _ in range(110):
            self.release()
            self.frame(())
            if self.phase() == 'idle':
                break
        self.assertEqual(self.phase(), 'idle')
        self.assertEqual(self.c.status()['roller']['glide_result'], 'glide_timeout')
        self.assertEqual(self.c.twist, [0., 0., 0.])

    def test_idle_web_heartbeat_during_roller_release(self):
        access = MotionAccess(self.c, clock=lambda: self.now)
        neutral = {'twist': [0., 0., 0.]}
        self.angles[1], self.angles[6] = 9.85, -10.37
        self.move(-.39)
        self.frame((11, 21))
        self.assertTrue(access.web_command(**neutral, roller_release=True)['roller_gliding'])
        self.now += .009
        self.assertTrue(access.web_command(**neutral, idle_heartbeat=True)['roller_gliding'])
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.frame((11, 21))
        self.angles = self.targets = self.home[:]
        for _ in range(36):
            access.web_command(**neutral, roller_release=True)
            access.web_command(**neutral, idle_heartbeat=True)
            self.frame(())
        self.assertEqual(self.phase(), 'idle')
        self.assertEqual(self.c.status()['roller']['glide_result'], 'stance_confirmed')

        self.angles[1] += 15.
        self.move()
        self.assertTrue(self.release())
        access.web_command(**neutral)
        self.assertEqual(self.c.status()['roller']['glide_result'], 'stopped')
        self.assertEqual(self.c.twist, [0., 0., 0.])

    def test_idle_web_panel_cannot_start_or_renew_a_glide(self):
        access = MotionAccess(self.c, clock=lambda: self.now)
        neutral = {'twist': [0., 0., 0.], 'idle_heartbeat': True}
        self.move()
        access.web_command(**neutral)
        self.assertEqual(self.phase(), 'idle')
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.move()
        self.assertTrue(self.release())
        for _ in range(55):
            access.web_command(**neutral)
            self.frame(())
        self.assertEqual(self.c.status()['roller']['glide_result'], 'input_timeout')
        self.assertEqual(self.c.twist, [0., 0., 0.])

    def test_only_a_deliberate_fresh_longitudinal_release_starts_travel(self):
        self.frame(())
        self.c.command(twist=[.2, 0., 0.])
        self.assertFalse(self.release())  # Released before the first skating frame.
        self.move(.2)
        self.c.command(twist=[0., 0., 0.])
        self.assertFalse(self.release())
        self.move(0., .3)
        self.assertFalse(self.release())
        self.move()
        self.now += .25
        self.assertFalse(self.release())
        self.move()
        self.c.set_roller_mode(False)
        self.move(.1)
        self.assertFalse(self.release())
        self.assertEqual(self.c.twist, [0., 0., 0.])

    def test_disconnect_missing_feedback_other_faults_fall_and_disarm_still_stop_travel(self):
        self.move()
        self.assertTrue(self.release())
        for _ in range(52):
            self.frame(())
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.assertEqual(self.c.status()['roller']['glide_result'], 'input_timeout')
        for kwargs in (dict(alarms=(21,), code=9), dict(mask=wire.ALL_MASK ^ 2), dict(gravity=(0., 1., 0.))):
            self.move()
            self.assertTrue(self.release())
            self.frame(**dict({'alarms': ()}, **kwargs))
            self.assertEqual(self.c.twist, [0., 0., 0.])
            self.assertEqual(self.c.status()['roller']['glide_result'], 'protection')
        self.move()
        self.assertTrue(self.release())
        self.c.set_mode('off')
        self.assertEqual(self.frame((), enabled=False)[0], wire.DISARM)

    def test_sustained_overcurrent_is_warning_only_during_roller_drive_and_release(self):
        self.move()
        self.targets = self.home[:]
        for _ in range(250):  # Five seconds of overcurrent, encoder error and zero speed.
            self.c.command(twist=[.25, 0., 0.])
            mode, target = self.frame((11, 21))
            self.assertEqual(mode, wire.POLICY)
            self.assertEqual(list(target), self.driving)
        self.assertEqual(self.phase(), 'idle')
        for _ in range(50):  # 1.0 s of release under overcurrent stays active without disarming.
            self.assertTrue(self.release())
            self.assertEqual(self.frame((11, 21))[0], wire.POLICY)
        self.assertEqual(self.c.stall.phase, 'idle')
        self.assertEqual(self.phase(), 'gliding')
        alarms = self.c.status()['servo_alarms']
        for sid in ('11', '21'):
            self.assertEqual(alarms[sid], dict(code=wire.PROTECTION_OVERCURRENT, active=True))
        self.assertTrue(self.c.servo_feedback_log.observe.called)

    def test_switching_walking_modes_discards_pending_overcurrent_evidence(self):
        self.c.set_roller_mode(False)
        self.targets = self.home[:]
        self.frame(())
        with patch.object(self.c, 'step'):
            for _ in range(3002):
                self.frame((11, 21))
        self.assertTrue(self.c.stall.qualified)
        self.c.set_roller_mode(True)
        self.c.step()
        self.assertEqual(self.c.stall.phase, 'idle')
        for _ in range(40):
            self.assertEqual(self.frame((11, 21))[0], wire.POLICY)
        self.c.set_roller_mode(False)
        for _ in range(3000):
            self.assertEqual(self.frame((11, 21))[0], wire.POLICY)
        self.assertEqual(self.frame((11, 21))[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.last_error, '')

    def test_roller_stall_with_an_additional_fault_unloads_directly(self):
        self.move()
        self.targets = self.home[:]
        for _ in range(40):
            self.assertEqual(self.frame((11, 21), code=wire.PROTECTION_OVERCURRENT | wire.PROTECTION_VOLTAGE)[0], wire.POLICY)
        mode, _ = self.frame((11, 21), code=wire.PROTECTION_OVERCURRENT | wire.PROTECTION_VOLTAGE)
        self.assertEqual(mode, wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.last_error, '')

    def test_cockpit_normal_release_uses_lease_and_manual_input_or_hard_release_cancels(self):
        access = MotionAccess(self.c, clock=lambda: self.now)
        owner = 'a' * 24
        for _ in range(55):
            self.frame(())
            access.movement_state(self.c.status())
        access.cockpit_motion(owner, 1, 'begin', [.2, 0., 0.])
        self.frame(())
        self.assertTrue(access.cockpit_motion(owner, 2, 'drive', [0.,0.,0.], roller_release=True)['roller_gliding'])
        self.assertEqual(self.frame(())[1][2], self.driving[2])
        # New cockpit drive command immediately takes over instead of locking out.
        access.cockpit_motion(owner, 3, 'begin', [-.3, 0., -.4])
        self.assertEqual(self.c.twist, [-.3, 0., -.4])
        self.assertFalse(self.c.status()['roller']['stop_pose_active'])
        self.frame(())
        self.assertTrue(access.cockpit_motion(owner, 4, 'drive', [0.,0.,0.], roller_release=True)['roller_gliding'])
        access.cockpit_motion(owner, 5, 'release')
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.assertFalse(self.c.status()['roller']['stop_pose_active'])
        with self.assertRaises(ValueError):
            access.cockpit_motion(owner, 6, 'drive', [0.,0.,0.], roller_release=True)

    def test_smooth_release_decel_ramps_down_and_safety_or_reverse_zeros_immediately(self):
        # Ramp up to full +0.40 over 40 frames (0.80 s at 0.50/s accel limit).
        for _ in range(40):
            self.c.command(twist=[.4, 0., 0.])
            self.frame(())
        self.assertAlmostEqual(self.c._roller_vx_cmd, 0.40, places=5)
        # Releasing ramps smoothly at ROLLER_VX_DECEL_LIMIT (0.80/s -> 0.016/step) instead of snapping to 0.
        self.assertTrue(self.release())
        self.frame(())
        self.assertAlmostEqual(self.c._roller_vx_cmd, 0.384, places=5)
        self.assertAlmostEqual(self.c.policy.infer.call_args.args[4][0], 0.384, places=5)
        for _ in range(24):
            self.release()
            self.frame(())
        self.assertAlmostEqual(self.c._roller_vx_cmd, 0.0, places=5)
        # Reverse command resets immediately without waiting for decel ramp.
        for _ in range(20):
            self.c.command(twist=[.4, 0., 0.])
            self.frame(())
        self.assertAlmostEqual(self.c._roller_vx_cmd, 0.20, places=5)
        self.c.command(twist=[-.4, 0., 0.])
        self.frame(())
        self.assertAlmostEqual(self.c._roller_vx_cmd, -0.01, places=5)
        # Protection / obstacle stop zeroes _roller_vx_cmd immediately.
        self.c._roller_vx_cmd = 0.35
        self.c._roller_glide_result = 'obstacle'
        self.c.command(twist=[0., 0., 0.])
        self.frame(())
        self.assertEqual(self.c._roller_vx_cmd, 0.0)


class StallRecoveryTest(MotionFeedbackCase):
    def test_sustained_overcurrent_unloads_directly_at_one_minute_without_default_pose_retreat(self):
        # First sample starts candidate tracking; 2999 more 20 ms samples = 59.98 s (stays active in POLICY).
        for _ in range(3000):
            mode, _ = self.frame((21,))
            self.assertEqual(mode, wire.POLICY)
            self.assertEqual(self.c.mode, 'policy')
        # At 60.00 s of continuous overcurrent, unloads directly to 'off' without HOLD retreat or error banner.
        mode, _ = self.frame((21,))
        self.assertEqual(mode, wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.last_error, '')
        self.assertEqual(self.c.stall.phase, 'idle')
        self.assertEqual(self.c.status()['stall_recovery'], {'phase': 'idle', 'servo_ids': []})
        events = [call.args[0] for call in self.c.servo_feedback_log.record.call_args_list]
        self.assertEqual(events, ['stall_disarmed'])
        self.assertEqual(self.c.servo_feedback_log.record.call_args.kwargs['servo_ids'], [21])

    def test_after_auto_unload_hold_and_policy_rearm_freely_without_walk_lockout(self):
        for _ in range(3001):
            self.frame((12, 21))
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.last_error, '')
        self.frame((), enabled=False)
        # User can freely enter Default pose ('hold') without being forced to click Walk ('policy').
        self.assertEqual(self.c.set_mode('hold'), {'mode': 'hold'})
        self.assertEqual(self.frame((), enabled=False)[0], wire.ARM)
        self.assertEqual(self.frame(())[0], wire.HOLD)
        # Hold mode also auto-unloads after 60 s of continuous overcurrent, and allows re-entering policy.
        for _ in range(3000):
            self.assertEqual(self.frame((21,))[0], wire.HOLD)
        self.assertEqual(self.frame((21,))[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.frame((), enabled=False)
        self.assertEqual(self.c.set_mode('policy'), {'mode': 'policy'})
        self.assertEqual(self.frame((), enabled=False)[0], wire.ARM)

    def test_sit_and_getup_tolerate_sub_minute_overcurrent_and_unload_at_one_minute(self):
        self.c.sitstand_phase = 'sit'
        for _ in range(3000):  # Up to 59.98 s while sitting stays in POLICY (no 1.5 s retreat).
            self.assertEqual(self.frame((13, 23))[0], wire.POLICY)
        self.assertEqual(self.frame((13, 23))[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.sitstand_phase, 'idle')

        self.frame((), enabled=False)
        self.c.set_mode('policy')
        self.frame(())
        self.c.recovery.phase = 'getup'
        for _ in range(3000):
            self.assertEqual(self.frame((12,), gravity=(0, 1, 0))[0], wire.POLICY)
        self.assertEqual(self.frame((12,), gravity=(0, 1, 0))[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')

    def test_transient_moving_or_at_target_alarms_allow_ordinary_getup(self):
        for alarms, speed, code, count in [((21,), 0., 8, 10), ((12, 21), 10., 8, 40),
                                            ((21,), 0., 2, 40), ((31,), 0., 8, 40)]:
            for _ in range(count):
                self.frame(alarms, speed=speed, code=code, gravity=(0, 1, 0))
        self.assertEqual(self.c.stall.phase, 'idle')
        self.assertEqual(self.c.recovery.phase, 'getup')

    def test_single_stall_with_missing_other_servo_still_unloads_at_one_minute(self):
        mask = wire.ALL_MASK ^ (1 << MOTOR_IDS.index(22))
        for _ in range(3000):
            self.assertEqual(self.frame((21,), mask=mask)[0], wire.POLICY)
        mode, _ = self.frame((21,), mask=mask)
        self.assertEqual(mode, wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        events = [call.args[0] for call in self.c.servo_feedback_log.record.call_args_list]
        self.assertEqual(events, ['stall_disarmed'])

    def test_gaps_and_moving_encoders_keep_policy_running(self):
        for _ in range(2000):
            self.frame((12,))
        self.seq += 10
        self.now += .2
        self.c.stall.thermal_heat.clear()
        for _ in range(2000):
            self.frame((12,))
        self.assertEqual(self.c.mode, 'policy')
        self.c.stall.thermal_heat.clear()
        for _ in range(50):
            self.angles[self.joints[0]] += 2.
            self.frame((12,))
        self.assertLessEqual(self.c.stall.stall_heat.get(self.joints[0], 0), 20_000)
        self.assertEqual(self.c.mode, 'policy')

    def test_dynamic_high_difficulty_actions_do_not_trip_on_overcurrent(self):
        self.c.kick_side = 'left'
        self.c.kick_until = self.now + 0.4
        for _ in range(20):
            self.assertEqual(self.frame((12, 21))[0], wire.POLICY)
        self.assertEqual(self.c.mode, 'policy')
        for _ in range(40):
            self.frame(())

        self.c.sitstand_phase = 'stand'
        self.c.sitstand_until = self.now + 1.2
        for _ in range(60):
            self.assertEqual(self.frame((12, 21))[0], wire.POLICY)
        self.assertEqual(self.c.mode, 'policy')
        for _ in range(80):
            self.frame(())

        self.c._roulade_started_at = self.now
        self.c.roulade_until = self.now + 1.7
        for _ in range(85):
            self.assertEqual(self.frame((12, 21))[0], wire.POLICY)
        self.assertEqual(self.c.mode, 'policy')

    def test_speed_quantization_jitter_and_overcurrent_flicker_do_not_defeat_one_minute_unload(self):
        unloaded = False
        for tick in range(4200):
            alarms = () if tick % 10 == 5 else (12,)
            speed = 8.79 if tick % 7 == 3 else 0.
            mode, _ = self.frame(alarms, speed=speed)
            if mode == wire.DISARM:
                unloaded = True
                break
        self.assertTrue(unloaded)
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.last_error, '')

    def test_small_error_static_overcurrent_and_roller_overcurrent_unload_at_one_minute(self):
        # < 12 deg error (static heavy load) unloads via thermal bucket at 60.0 s.
        i = MOTOR_IDS.index(21)
        self.angles = list(self.c.policy.default_deg)
        self.targets = list(self.angles)
        self.targets[i] += 8.  # Below MIN_ERROR_DEG (12 deg).
        for _ in range(3000):
            self.assertEqual(self.frame((21,))[0], wire.POLICY)
        self.assertEqual(self.frame((21,))[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.assertIn('thermal', self.c.servo_feedback_log.record.call_args.kwargs['reason'])

        # In roller mode, 60.0 s of continuous non-stop overcurrent unloads directly.
        self.frame((), enabled=False)
        self.c.set_mode('policy')
        self.c.set_roller_mode(True)
        self.frame(())
        for _ in range(3000):
            self.assertEqual(self.frame((21,))[0], wire.POLICY)
        self.assertEqual(self.frame((21,))[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')

    def test_pure_overheat_unloads_promptly_even_in_roller_or_dynamic_and_short_error_packet(self):
        self.c.set_roller_mode(True)
        self.c._roulade_started_at = self.now
        self.c.roulade_until = self.now + 1.7
        for _ in range(40):
            self.assertEqual(self.frame((11,), code=wire.PROTECTION_OVERHEAT)[0], wire.POLICY)
        self.assertEqual(self.frame((11,), code=wire.PROTECTION_OVERHEAT)[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')
        self.assertIn('hardware servo fault', self.c.servo_feedback_log.record.call_args.kwargs['reason'])

        # Error-only short packet (missing from fb.mask) with overheat also unloads directly at 0.8 s.
        self.frame((), enabled=False)
        self.c.set_mode('policy')
        self.c.set_roller_mode(False)
        self.frame(())
        mask_no_11 = wire.ALL_MASK ^ (1 << MOTOR_IDS.index(11))
        for _ in range(40):
            self.assertEqual(self.frame((11,), mask=mask_no_11, code=wire.PROTECTION_OVERHEAT)[0], wire.POLICY)
        self.assertEqual(self.frame((11,), mask=mask_no_11, code=wire.PROTECTION_OVERHEAT)[0], wire.DISARM)
        self.assertEqual(self.c.mode, 'off')

    def test_mouth_grip_overcurrent_during_pick_never_unloads_legs(self):
        self.c.pick_active = True
        mouth = MOTOR_IDS.index(34)
        self.angles = list(self.c.policy.default_deg)
        self.targets = list(self.angles)
        self.angles[mouth] = 20.
        self.targets[mouth] = 0.
        for _ in range(3200):  # > 60 s of mouth gripping an object under overcurrent.
            self.assertEqual(self.frame((34,))[0], wire.POLICY)
        self.assertEqual(self.c.mode, 'policy')
        self.assertEqual(self.c.stall.phase, 'idle')

    def test_stand_staged_smoothing_and_bumpless_walk_handoff(self):
        import math
        import numpy as np
        from controller import (
            POLICY_INDEX,
            SITSTAND_SIT_ALPHAS,
            SITSTAND_SIT_SETTLE_ALPHAS,
            SITSTAND_STAND_ACTION_SCALE,
            SITSTAND_STAND_ALPHAS,
            SITSTAND_STAND_SETTLE_ALPHAS,
        )
        self.angles = list(self.c.policy.default_deg)
        self.angles[3] = 28.0  # Left knee away from home (-2 deg) before sit starts.
        self.targets = list(self.angles)
        self.frame(())
        self.c.last_action = list(self.angles)
        # Start sit phase with policy_needs_reset=True: verify bumpless _act_filt seed + SITSTAND_SIT_ALPHAS.
        self.c.sitstand_phase = 'sit'
        self.c._action_first_target = 'sit'
        self.c.policy_needs_reset = True
        seen_calls = []
        orig_infer = self.c.sitstand_policy.infer
        orig_to_deg = self.c.sitstand_policy.action_to_deg

        def spy_infer(*args, **kwargs):
            seen_calls.append(('infer', kwargs.get('action_alphas')))
            return orig_infer(*args, **kwargs)

        def spy_to_deg(action, *, action_scale=None):
            seen_calls.append(('deg', action_scale))
            return orig_to_deg(action, action_scale=action_scale)

        with patch.object(self.c.sitstand_policy, 'infer', side_effect=spy_infer), \
             patch.object(self.c.sitstand_policy, 'action_to_deg', side_effect=spy_to_deg):
            with patch.object(self.c.sitstand_policy.session, 'run',
                              return_value=[np.zeros((1, 14), dtype=np.float32)]):
                self.frame(())
            self.assertEqual(seen_calls[0], ('infer', SITSTAND_SIT_ALPHAS))
            self.assertEqual(seen_calls[1], ('deg', None))
            # Left knee is policy index 3 (motor ID 13 at index 3): seeded to radians(28 - (-2)) * sit_alpha!
            expected_sit_lkn = math.radians(28.0 - (-2.0)) * SITSTAND_SIT_ALPHAS[0]
            self.assertAlmostEqual(float(self.c.sitstand_policy._act_filt[3]), expected_sit_lkn, places=5)

            # Once knees fold (>52 deg) and body stays calm past 0.75 + 0.40 = 1.15 s, sit settles to (0.72, 0.78).
            self.angles[3] = 75.0
            self.angles[8] = -75.0
            for _ in range(60):
                self.frame(())
            self.assertAlmostEqual(seen_calls[-2][1][0], SITSTAND_SIT_SETTLE_ALPHAS[0], places=6)
            self.assertAlmostEqual(seen_calls[-2][1][1], SITSTAND_SIT_SETTLE_ALPHAS[1], places=6)
            # External gyro disturbance immediately restores responsive SITSTAND_SIT_ALPHAS.
            self.gyro = (0.0, math.radians(30.0), 0.0)
            self.frame(())
            self.assertEqual(seen_calls[-2], ('infer', SITSTAND_SIT_ALPHAS))
            self.gyro = (0.0, 0.0, 0.0)
            self.angles = list(self.c.policy.default_deg)
            self.angles[3] = 28.0
            seen_calls.clear()

            # Start stand phase on first frame (burst smoothing up to 0.48 s when knees never flexed >30 deg).
            self.c.sitstand_phase = 'stand'
            self.c._action_first_target = 'stand'
            self.c.sitstand_until = self.now + 1.2
            for _ in range(25):  # Frame 0 + 0.48 s <= 0.48 s burst window.
                self.frame(())
            self.assertEqual(seen_calls[0], ('infer', SITSTAND_STAND_ALPHAS))
            self.assertEqual(seen_calls[1], ('deg', SITSTAND_STAND_ACTION_SCALE))
            self.assertEqual(seen_calls[-2], ('infer', SITSTAND_STAND_ALPHAS))
            self.assertAlmostEqual(seen_calls[-1][1], SITSTAND_STAND_ACTION_SCALE, places=6)
            # Advance past 0.78 s -> settled stand alphas (0.35, 0.45) matching walk_policy and scale 1.0.
            for _ in range(16):
                self.frame(())
            self.assertAlmostEqual(seen_calls[-2][1][0], SITSTAND_STAND_SETTLE_ALPHAS[0], places=6)
            self.assertAlmostEqual(seen_calls[-2][1][1], SITSTAND_STAND_SETTLE_ALPHAS[1], places=6)
            self.assertAlmostEqual(seen_calls[-1][1], 1.0, places=6)
            # The 28-degree knee keeps stand active. Straighten it for a settled handoff.
            self.assertEqual(self.c.sitstand_phase, 'stand')
            self.angles = list(self.c.policy.default_deg)
            for _ in range(30):
                last_ss_filt = self.c.sitstand_policy._act_filt.copy()
                with patch.object(self.c.walk_policy.session, 'run',
                                  return_value=[np.zeros((1, 14), dtype=np.float32)]):
                    self.frame(())
                if self.c.sitstand_phase != 'stand':
                    break
            self.assertEqual(self.c.sitstand_phase, 'idle')
            # On the handoff step, walk_policy.prev_action was zeroed before run -> 0,
            # while _act_filt started from last_ss_filt and decayed by walk alphas (0.35 / 0.45) instead of snapping to 0!
            expected_leg = last_ss_filt[:5] * self.c.walk_policy.action_alpha
            expected_head = last_ss_filt[5:9] * self.c.walk_policy.action_alpha_head
            np.testing.assert_allclose(self.c.walk_policy._act_filt[:5], expected_leg, atol=1e-6)
            np.testing.assert_allclose(self.c.walk_policy._act_filt[5:9], expected_head, atol=1e-6)

            # Verify physical 8-frame upright-calm handoff & Crash [24] ankle/pitch guard:
            # crouched knees (45 deg) OR flexed ankles (+39/-49 deg) hold stand past 1.20 s (up to 2.20 s)!
            seen_calls.clear()
            self.c.sitstand_phase = 'stand'
            self.c._action_first_target = 'stand'
            self.c.sitstand_until = self.now + 1.2
            self.angles = list(self.c.policy.default_deg)
            self.angles[3] = 45.0
            self.angles[8] = -45.0
            for _ in range(62):  # Reaches 1.24 s (> 1.20 s) while knees are 45 deg
                self.frame(())
            self.assertEqual(self.c.sitstand_phase, 'stand')
            # Knees straighten to +8/-7 (<32 deg) BUT ankles still flexed (+39/-49) -> MUST stay in 'stand'!
            self.angles = list(self.c.policy.default_deg)
            self.angles[3] = 8.0
            self.angles[8] = -7.0
            self.angles[4] = 39.0
            self.angles[9] = -49.0
            for _ in range(12):
                self.frame(())
            self.assertEqual(self.c.sitstand_phase, 'stand')
            # Once upright & calm at HOME for 8 consecutive frames, hand off cleanly to walk!
            self.angles = list(self.c.policy.default_deg)
            with patch.object(self.c.walk_policy.session, 'run',
                              return_value=[np.zeros((1, 14), dtype=np.float32)]):
                for idx in range(8):
                    self.frame(())
                    if idx < 7:
                        self.assertEqual(self.c.sitstand_phase, 'stand')
            self.assertEqual(self.c.sitstand_phase, 'idle')
