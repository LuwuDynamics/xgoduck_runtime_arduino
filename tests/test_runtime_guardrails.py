"""Tests for action overflow guardrails (policy.py) and getup single-joint stall relief (controller.py)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from controller import (
    Controller,
    GETUP_HANDOFF_MAX_EXTRA_S,
    GETUP_HANDOFF_PREV_ACTION_CLIP_RAD,
    GETUP_STALL_RELIEF_ENABLED,
    GETUP_STALL_RELIEF_S,
    GETUP_STALL_TRIGGER_S,
    HEADSTAND_ALPHA,
    MCU_DISARM_PAUSE_REASON,
    POLICY_TARGET_LIMITS_DEG,
    ROLLER_GETUP_HANDOFF_MAX_TILT_DEG,
)
from policy import ACTION_ABS_LIMIT_RAD, Policy
from rl_core import DEFAULT_DEG, MOTOR_IDS, POLICY_IDS, POLICY_INDEX, ROLLER_LEG_DEFAULT_DEG
from servo_feedback_log import ServoFeedbackLog
import wire


class RuntimeGuardrailsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'servo-feedback.log'
        self.bridge = Mock()
        self.controller = Controller(self.bridge, imu_calibration_path=Path(directory.name) / 'imu.json')
        self.log = self.controller.servo_feedback_log = ServoFeedbackLog(self.path)
        self._log_closed = False
        self.addCleanup(self._close_log)
        self.now = 50.0
        self.seq = 0
        self.clock = patch('controller.time.monotonic', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def _close_log(self):
        if not self._log_closed:
            self._log_closed = True
            self.log.close()

    def frame(self, *, enabled=True, acc=(0, 0, -4096), gyro=(0, 0, 0), angles=None, vels=None):
        self.seq += 1
        sample_us = int(round(self.now * 1_000_000)) & 0xFFFFFFFF
        ang = [0.0] * 15 if angles is None else list(angles)
        vel = [0.0] * 15 if vels is None else list(vels)
        pkt = wire.STATE.pack(
            b'DQS2', 3,
            1 | (2 if enabled else 0),
            wire.ALL_MASK,
            self.seq,
            sample_us,
            sample_us,
            0, 0, 10000, 500, 0, 0, 0,
            acc[0], acc[1], acc[2],
            gyro[0], gyro[1], gyro[2],
            *(ang + vel + [0.0] * 15),
        )
        self.controller.receive(pkt)

    def last_sent_cmd(self):
        calls = [c for c in self.bridge.notify.call_args_list if c.args and c.args[0] == 'duck_command']
        self.assertTrue(calls)
        unpacked = wire.COMMAND.unpack(calls[-1].args[1])
        return unpacked[4], list(unpacked[7:22])

    def test_roller_policy_open_loop_shadow_never_overflows(self):
        # Exact 116 folded-leg pose that previously overflowed float32 at step 102.
        angles = [-0.09, -9.32, -15.21, -118.07, -74.29,
                  10.37, 10.64, 23.74, 80.70, -71.12,
                  -22.33, 70.59, -29.54, -7.03, 18.90]
        grav = [0.5239, 0.0182, -0.8516]
        p = Policy()
        ok, msg = p.load('xgoduck_roller.onnx', use_model_home=True)
        self.assertTrue(ok, msg)
        for i, mid in enumerate(POLICY_IDS):
            if mid in ROLLER_LEG_DEFAULT_DEG:
                p.home_deg[i] = ROLLER_LEG_DEFAULT_DEG[mid]
        p.action_scale = 0.6
        p.set_action_alphas(leg=0.4, head=0.5)
        p.reset_action_filter()

        for _ in range(500):
            act = p.infer(grav, [0.0, 0.0, 0.0], angles, [0.0] * 15)
            self.assertTrue(np.all(np.isfinite(act)))
            self.assertLessEqual(float(np.max(np.abs(act))), ACTION_ABS_LIMIT_RAD + 1e-6)
            deg = p.action_to_deg(act)
            self.assertEqual(len(deg), 15)
            self.assertTrue(all(np.isfinite(deg)))
            # Must encode cleanly without raising '15 finite targets required'.
            wire.encode_command(1, 0, wire.DISARM, deg)

    def test_getup_stall_relief_disabled_by_default_never_chops_getup_targets(self):
        # Zero-hack invariant: by default controller.py never overrides or zeroes getup targets mid-push.
        self.assertFalse(GETUP_STALL_RELIEF_ENABLED)
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        self.now += 0.02
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.step()

        rhp_idx = MOTOR_IDS.index(22)
        forced_deg = list(DEFAULT_DEG)
        forced_deg[rhp_idx] = -35.0
        self.controller.getup_policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
        self.controller.getup_policy.action_to_deg = lambda *a, **kw: list(forced_deg)

        angles = list(DEFAULT_DEG)
        angles[rhp_idx] = 0.0
        for _ in range(90):  # 1.8 s > legacy 0.85 s trigger
            self.now += 0.02
            self.frame(enabled=True, acc=(4096, 0, 0), angles=angles)
            self.controller.step()
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        _, sent = self.last_sent_cmd()
        self.assertAlmostEqual(sent[rhp_idx], -35.0, places=3)
        st = self.controller.status()['getup_stall_relief']
        self.assertFalse(st['enabled'])
        self.assertEqual(st['count'], 0)

    def test_getup_single_joint_stall_relief_when_explicitly_enabled(self):
        # Verify legacy opt-in relief helper still works cleanly if explicitly enabled in diagnostics.
        with patch('controller.GETUP_STALL_RELIEF_ENABLED', True):
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.set_mode('policy')
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.step()

            nck_motor_idx = MOTOR_IDS.index(30)
            lhp_motor_idx = MOTOR_IDS.index(12)
            forced_deg = [0.0] * 15
            forced_deg[nck_motor_idx] = -120.0
            forced_deg[lhp_motor_idx] = 40.0

            self.controller.getup_policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
            self.controller.getup_policy.action_to_deg = lambda *a, **kw: list(forced_deg)

            angles = [0.0] * 15
            angles[nck_motor_idx] = 3.2
            angles[lhp_motor_idx] = 40.0
            for _ in range(30):
                self.now += 0.02
                self.frame(enabled=True, acc=(4096, 0, 0), angles=angles)
                self.controller.step()
                if self.controller.status()['recovery']['phase'] == 'getup':
                    break
            self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')

            triggered_step = None
            for step_i in range(60):
                self.now += 0.02
                self.frame(enabled=True, acc=(4096, 0, 0), angles=angles)
                self.controller.step()
                cmd_mode, sent = self.last_sent_cmd()
                self.assertEqual(cmd_mode, wire.POLICY)
                self.assertAlmostEqual(sent[lhp_motor_idx], 40.0, places=3)
                if abs(sent[nck_motor_idx] - 3.2) < 0.01:
                    triggered_step = step_i
                    break

            self.assertIsNotNone(triggered_step)
            self.assertEqual(self.controller.status()['getup_stall_relief']['count'], 1)
            self.assertEqual(self.controller.status()['getup_stall_relief']['last_id'], 30)

    def test_moving_joint_or_walk_phase_never_triggers_getup_relief(self):
        self.frame(enabled=True, acc=(0, 0, -4096))
        self.controller.set_mode('policy')
        nck_motor_idx = MOTOR_IDS.index(30)
        forced_deg = [0.0] * 15
        forced_deg[nck_motor_idx] = -120.0
        self.controller.policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
        self.controller.policy.action_to_deg = lambda *a, **kw: list(forced_deg)
        self.controller.getup_policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
        self.controller.getup_policy.action_to_deg = lambda *a, **kw: list(forced_deg)

        # In 'walk' phase (upright), even 1.5 s static error must NEVER trigger getup_stall_relief.
        for _ in range(80):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096))
            self.controller.step()
        self.assertEqual(self.controller.status()['getup_stall_relief']['count'], 0)

        # In 'getup' phase, if ID 30 is actively closing the error toward -120 (-35 deg/s), never triggers relief.
        vels = [0.0] * 15
        vels[nck_motor_idx] = -35.0
        for _ in range(80):
            self.now += 0.02
            self.frame(enabled=True, acc=(4096, 0, 0), vels=vels)
            self.controller.step()
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        self.assertEqual(self.controller.status()['getup_stall_relief']['count'], 0)

    def test_back_driven_joint_triggers_getup_stall_relief_when_enabled(self):
        with patch('controller.GETUP_STALL_RELIEF_ENABLED', True):
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.set_mode('policy')
            nck_motor_idx = MOTOR_IDS.index(30)
            forced_deg = [0.0] * 15
            forced_deg[nck_motor_idx] = -120.0
            self.controller.getup_policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
            self.controller.getup_policy.action_to_deg = lambda *a, **kw: list(forced_deg)

            angles = [0.0] * 15
            angles[nck_motor_idx] = -5.0
            vels = [0.0] * 15
            vels[nck_motor_idx] = 60.0
            triggered = False
            for _ in range(90):
                self.now += 0.02
                self.frame(enabled=True, acc=(4096, 0, 0), angles=angles, vels=vels)
                self.controller.step()
                if self.controller.status()['getup_stall_relief']['count'] >= 1:
                    triggered = True
                    break
            self.assertTrue(triggered)
            self.assertEqual(self.controller.status()['getup_stall_relief']['last_id'], 30)

    def test_getup_handoff_requires_straight_legs_and_calm_tilt(self):
        home_ang = list(DEFAULT_DEG)
        crouched_ang = list(DEFAULT_DEG)
        crouched_ang[MOTOR_IDS.index(13)] = 55.0   # deep crouched left knee ("猫着腰")
        crouched_ang[MOTOR_IDS.index(23)] = -55.0  # deep crouched right knee

        self.frame(enabled=True, acc=(0, 0, -4096), angles=home_ang)
        self.controller.set_mode('policy')
        for _ in range(35):
            self.now += 0.02
            self.frame(enabled=True, acc=(4096, 0, 0), angles=crouched_ang)
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'getup':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')

        # Even with perfectly upright torso (0 deg), crouched knees (55 deg) MUST hold getup!
        for _ in range(95):  # 1.9 s (filter settle + 1.0 s stand_elapsed, still inside 1.5 s extra wait)
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=crouched_ang)
            self.controller.step()
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup',
                         'must NOT hand off to walk while knees are still deeply crouched (55 deg)')

        # Once knees straighten to HOME, handoff occurs cleanly AND seeds walk_policy._act_filt!
        last_getup_filt = None
        seen_seed = []
        orig_walk_infer = self.controller.walk_policy.infer

        def spy_walk_infer(*args, **kwargs):
            seen_seed.append(self.controller.walk_policy._act_filt.copy())
            return orig_walk_infer(*args, **kwargs)

        self.controller.walk_policy.infer = spy_walk_infer
        for _ in range(20):
            last_getup_filt = self.controller.getup_policy._act_filt.copy()
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=home_ang)
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'walk':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'walk')
        self.assertTrue(seen_seed)
        np.testing.assert_allclose(seen_seed[0], last_getup_filt, atol=1e-4)

        # Verify hard timeout fallback: persistent crouch/tilt still exits after GETUP_HANDOFF_MAX_EXTRA_S.
        for _ in range(35):
            self.now += 0.02
            self.frame(enabled=True, acc=(4096, 0, 0), angles=crouched_ang)
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'getup':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        max_steps = int((2.0 + GETUP_HANDOFF_MAX_EXTRA_S) / 0.02) + 25
        for _ in range(max_steps):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=crouched_ang)
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'walk':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'walk',
                         'must eventually hand off after GETUP_HANDOFF_MAX_EXTRA_S timeout')

    def test_fallen_policy_arm_enters_getup_immediately_without_running_walk(self):
        # Lying flat on back (+1g X) while disarmed in shadow mode.
        for _ in range(5):
            self.now += 0.02
            self.frame(enabled=False, acc=(4096, 0, 0), angles=list(DEFAULT_DEG))
            self.controller.step()

        walk_calls = []
        orig_walk_infer = self.controller.walk_policy.infer
        self.controller.walk_policy.infer = lambda *a, **kw: (walk_calls.append(1) or orig_walk_infer(*a, **kw))

        # Arming into policy while fallen MUST start directly in 'getup' — never run walk on fallen pose!
        self.controller.set_mode('policy')
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        self.now += 0.02
        self.frame(enabled=False, acc=(4096, 0, 0), angles=list(DEFAULT_DEG))
        self.controller.step()  # ARM frame
        self.now += 0.02
        self.frame(enabled=True, acc=(4096, 0, 0), angles=list(DEFAULT_DEG))
        self.controller.step()  # First active POLICY frame -> must be getup!
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        self.assertEqual(self.controller.status()['active_model'], 'xgoduck_getup.onnx')
        self.assertEqual(len(walk_calls), 0, 'walk_policy must NEVER run on a fallen robot on policy arm!')

    def test_policy_target_hardware_limit_rail_clips_ood_spikes(self):
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        # Inject an OOD -300/+238/-227 deg spike (like real 116 EV 53/57/64) alongside normal joints.
        wild = list(DEFAULT_DEG)
        wild[MOTOR_IDS.index(22)] = -300.4
        wild[MOTOR_IDS.index(24)] = -227.2
        wild[MOTOR_IDS.index(30)] = -210.2
        wild[MOTOR_IDS.index(10)] = 79.9
        wild[MOTOR_IDS.index(12)] = -22.0  # normal joint -> must pass through untouched!
        self.controller.walk_policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
        self.controller.walk_policy.action_to_deg = lambda *a, **kw: list(wild)

        self.now += 0.02
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.step()
        _, sent = self.last_sent_cmd()
        self.assertAlmostEqual(sent[MOTOR_IDS.index(22)], POLICY_TARGET_LIMITS_DEG[MOTOR_IDS.index(22)][0], places=3)
        self.assertAlmostEqual(sent[MOTOR_IDS.index(24)], POLICY_TARGET_LIMITS_DEG[MOTOR_IDS.index(24)][0], places=3)
        self.assertAlmostEqual(sent[MOTOR_IDS.index(30)], POLICY_TARGET_LIMITS_DEG[MOTOR_IDS.index(30)][0], places=3)
        self.assertAlmostEqual(sent[MOTOR_IDS.index(10)], POLICY_TARGET_LIMITS_DEG[MOTOR_IDS.index(10)][1], places=3)
        self.assertAlmostEqual(sent[MOTOR_IDS.index(12)], -22.0, places=3)

    def test_roulade_bypasses_target_rail_matching_0310(self):
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        self.controller.start_roulade()
        # Advance past action preparation so roulade_policy runs directly.
        self.controller.action_preparation = None
        self.controller.roulade_until = self.now + 2.0

        # Roulade must pass targets through 100% untouched (identical to 0.3.10),
        # including high-torque KP=5 overshoot spikes on neck/head/hip/ankle.
        roulade_targets = list(DEFAULT_DEG)
        roulade_targets[MOTOR_IDS.index(12)] = -134.0   # left_hip_pitch kick-over
        roulade_targets[MOTOR_IDS.index(22)] = 136.2    # right_hip_pitch kick-over
        roulade_targets[MOTOR_IDS.index(14)] = 129.9    # left_ankle push-off
        roulade_targets[MOTOR_IDS.index(24)] = -127.2   # right_ankle push-off
        roulade_targets[MOTOR_IDS.index(30)] = -175.0   # neck_pitch peak whip-up
        roulade_targets[MOTOR_IDS.index(31)] = 165.0    # head_pitch tuck
        roulade_targets[MOTOR_IDS.index(20)] = 35.5     # right_hip_yaw slight excursion
        self.controller.roulade_policy.infer = lambda *a, **kw: np.zeros(14, dtype=np.float32)
        self.controller.roulade_policy.action_to_deg = lambda *a, **kw: list(roulade_targets)

        self.now += 0.02
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.step()
        _, sent = self.last_sent_cmd()
        for sid, expected in ((12, -134.0), (22, 136.2), (14, 129.9), (24, -127.2),
                              (30, -175.0), (31, 165.0), (20, 35.5)):
            self.assertAlmostEqual(sent[MOTOR_IDS.index(sid)], expected, places=3)

    def test_roller_mode_routes_falls_to_roller_getup_policy_and_hands_off_smoothly(self):
        self.assertTrue(self.controller.roller_getup_policy.loaded)
        self.assertEqual(self.controller.roller_getup_policy.file, 'xgoduck_roller_getup.onnx')
        self.assertEqual(self.controller.status()['roller']['getup_model'], 'xgoduck_roller_getup.onnx')
        # Verify roller_getup_policy shares exact ROLLER_LEG_DEFAULT_DEG home with roller_policy!
        np.testing.assert_allclose(self.controller.roller_getup_policy.home_deg,
                                   self.controller.roller_policy.home_deg, atol=1e-3)

        # Barefoot mode uses xgoduck_getup.onnx on fall.
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        self.assertFalse(self.controller.roller_mode)

        # Switch to roller mode -> falls MUST route to xgoduck_roller_getup.onnx!
        self.controller.set_mode('shadow')
        self.controller.set_roller_mode(True)
        roller_home = list(self.controller.roller_policy.default_deg)
        for _ in range(45):
            self.now += 0.02
            self.frame(enabled=False, acc=(4096, 0, 0), angles=roller_home)
            self.controller.step()
        self.controller.set_mode('policy')
        self.now += 0.02
        self.frame(enabled=False, acc=(4096, 0, 0), angles=roller_home)
        self.controller.step()  # ARM frame
        rg_calls = []
        gu_calls = []
        orig_rg = self.controller.roller_getup_policy.infer
        orig_gu = self.controller.getup_policy.infer
        self.controller.roller_getup_policy.infer = lambda *a, **kw: (rg_calls.append(1) or orig_rg(*a, **kw))
        self.controller.getup_policy.infer = lambda *a, **kw: (gu_calls.append(1) or orig_gu(*a, **kw))

        self.now += 0.02
        self.frame(enabled=True, acc=(4096, 0, 0), angles=roller_home)
        self.controller.step()
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        self.assertEqual(self.controller.status()['active_model'], 'xgoduck_roller_getup.onnx')
        self.assertEqual(len(rg_calls), 1)
        self.assertEqual(len(gu_calls), 0)

        # Stand upright cleanly at roller_home -> verify scale conversion (1.0 -> 0.6) at handoff!
        seen_roller_seed = []
        orig_r = self.controller.roller_policy.infer
        self.controller.roller_policy.infer = lambda *a, **kw: (
            seen_roller_seed.append(self.controller.roller_policy._act_filt.copy()) or orig_r(*a, **kw)
        )
        last_rg_filt = None
        for _ in range(110):
            last_rg_filt = self.controller.roller_getup_policy._act_filt.copy()
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=roller_home)
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'walk':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'walk')
        self.assertEqual(self.controller.status()['active_model'], 'xgoduck_roller.onnx')
        self.assertTrue(seen_roller_seed)
        # Since roller_getup_policy.home_deg == roller_policy.home_deg, scale 1.0 -> 0.6 maps filt -> filt / 0.6!
        np.testing.assert_allclose(seen_roller_seed[0], last_rg_filt / 0.6, atol=1e-4)

    def test_bridge_pause_mcu_disarm_auto_recovers_in_policy_without_manual_off(self):
        # Exact 116 scenario: Bridge feedback drops >1 s, STM32 disarms, Bridge reconnects,
        # controller confirms Bridge handshake, waits for healthy voltage (>=7.0 V) & still IMU,
        # then clears last_error and auto-resumes policy directly into getup without manual Torque off.
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        self.now += 0.02
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.step()
        self.assertEqual(self.controller.mode, 'policy')

        # 1.1 s feedback outage -> bridge_stall('feedback') + fault_hold
        self.now += 1.10
        self.assertEqual(self.controller.bridge_stall(), 'feedback')
        self.assertTrue(self.controller.fault_hold)
        self.assertEqual(self.controller.bridge_recovery, 'feedback')

        # STM32 reconnects after 2 s with torque released (enabled=False) and fallen on back (+1g X)
        self.now += 2.0
        self.controller.receive_diagnostics(wire.DIAGNOSTIC_V2.pack(b'DQD2', *([0] * 16), 6300))
        self.frame(enabled=False, acc=(4096, 0, 0), angles=list(DEFAULT_DEG))
        self.controller.step()
        self.assertEqual(self.controller.mode, 'shadow')
        self.assertEqual(self.controller.last_error, MCU_DISARM_PAUSE_REASON)
        self.assertTrue(self.controller.status()['imu_recovery']['active'])
        # Confirm Bridge handshake with matching command_seq echoed back
        self.now += 0.02
        sample_us = int(round(self.now * 1_000_000)) & 0xFFFFFFFF
        self.seq += 1
        pkt = wire.STATE.pack(
            b'DQS2', 3, 1, wire.ALL_MASK, self.seq, sample_us, sample_us,
            self.controller.seq, 0, 10000, 500, 0, 0, 0,
            4096, 0, 0, 0, 0, 0,
            *(list(DEFAULT_DEG) + [0.0] * 15 + list(DEFAULT_DEG)),
        )
        self.controller.receive(pkt)
        self.controller.step()
        self.assertIsNone(self.controller.bridge_recovery)

        # While bus voltage is still collapsed (6.3 V < 7.0 V), must NOT re-arm yet!
        for _ in range(25):
            self.now += 0.02
            self.controller.receive_diagnostics(wire.DIAGNOSTIC_V2.pack(b'DQD2', *([0] * 16), 6300))
            self.frame(enabled=False, acc=(4096, 0, 0), angles=list(DEFAULT_DEG))
            self.controller.step()
        self.assertEqual(self.controller.mode, 'shadow')

        # Once bus voltage recovers (7.8 V) and IMU stays still for >=0.35 s, auto-resumes policy!
        for _ in range(25):
            self.now += 0.02
            self.controller.receive_diagnostics(wire.DIAGNOSTIC_V2.pack(b'DQD2', *([0] * 16), 7800))
            self.frame(enabled=False, acc=(4096, 0, 0), angles=list(DEFAULT_DEG))
            self.controller.step()
            if self.controller.mode == 'policy':
                break
        self.assertEqual(self.controller.mode, 'policy')
        self.assertEqual(self.controller.last_error, '')
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        cmd_mode, _ = self.last_sent_cmd()
        self.assertEqual(cmd_mode, wire.ARM)

    def test_severe_fall_fast_confirms_in_40ms_while_moderate_tilt_keeps_150ms(self):
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        for _ in range(5):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.step()
        self.assertEqual(self.controller.recovery.phase, 'walk')

        # Moderate roll (40 deg < 65 deg): after 3 frames (60 ms) must STILL be in walk!
        import math
        rad40 = math.radians(40.0)
        for _ in range(3):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, -int(4096 * math.sin(rad40)), -int(4096 * math.cos(rad40))),
                       angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.0, -math.sin(rad40), -math.cos(rad40)]
            self.controller.step()
        self.assertEqual(self.controller.recovery.phase, 'walk')

        # Reset upright, then severe hard fall (85 deg >= 65 deg): MUST switch to getup in 2 frames (40 ms)!
        self.now += 0.02
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.filtered['grav'] = [0.0, 0.0, -1.0]
        self.controller.step()
        self.assertEqual(self.controller.recovery.phase, 'walk')

        rad85 = math.radians(85.0)
        for step_i in range(2):
            self.now += 0.02
            self.frame(enabled=True, acc=(int(4096 * math.sin(rad85)), 0, -int(4096 * math.cos(rad85))),
                       angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [math.sin(rad85), 0.0, -math.cos(rad85)]
            self.controller.step()
            if step_i == 0:
                self.assertEqual(self.controller.recovery.phase, 'walk')
        self.assertEqual(self.controller.recovery.phase, 'getup')

    def test_roller_getup_handoff_tight_gate_and_clamped_prev_action_seed(self):
        import math
        # 1. Barefoot mode still allows handoff at 5.8 deg tilt (<= 6.5 deg).
        home_bf = list(DEFAULT_DEG)
        rad58 = math.radians(5.8)
        acc58 = (int(-4096 * math.sin(rad58)), 0, int(-4096 * math.cos(rad58)))
        self.frame(enabled=True, acc=(0, 0, -4096), angles=home_bf)
        self.controller.set_mode('policy')
        for _ in range(35):
            self.now += 0.02
            self.frame(enabled=True, acc=(4096, 0, 0), angles=home_bf)
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'getup':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')
        for _ in range(70):  # 1.4 s (> 1.0 s stand, < 1.5 s extra timeout)
            self.now += 0.02
            self.frame(enabled=True, acc=acc58, angles=home_bf)
            self.controller.filtered['grav'] = [-math.sin(rad58), 0.0, -math.cos(rad58)]
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'walk':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'walk',
                         'barefoot getup must still hand off at 5.8 deg tilt')

        # 2. Roller mode MUST hold handoff at 5.8 deg tilt (> 5.0 deg), then hand off cleanly
        # once tilt settles to <= 5.0 deg, seeding _act_filt AND clamped prev_action with zero extra EMA lag!
        self.controller.set_mode('shadow')
        self.controller.set_roller_mode(True)
        roller_home = list(self.controller.roller_policy.default_deg)
        for _ in range(45):
            self.now += 0.02
            self.frame(enabled=False, acc=(4096, 0, 0), angles=roller_home)
            self.controller.step()
        self.controller.set_mode('policy')
        self.now += 0.02
        self.frame(enabled=False, acc=(4096, 0, 0), angles=roller_home)
        self.controller.step()  # ARM frame
        self.now += 0.02
        self.frame(enabled=True, acc=(4096, 0, 0), angles=roller_home)
        self.controller.step()
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup')

        # Hold 5.8 deg backward tilt for 1.6 s (> 1.0 s stand, still within 1.5 s extra wait) -> must hold getup!
        self.assertLess(ROLLER_GETUP_HANDOFF_MAX_TILT_DEG, 5.8)
        for _ in range(80):
            self.now += 0.02
            self.frame(enabled=True, acc=acc58, angles=roller_home)
            self.controller.filtered['grav'] = [-math.sin(rad58), 0.0, -math.cos(rad58)]
            self.controller.step()
        self.assertEqual(self.controller.status()['recovery']['phase'], 'getup',
                         'roller getup must hold handoff when torso still leans 5.8 deg backward')

        # Spy on roller_policy.infer to verify seeded _act_filt, clamped prev_action, and native alpha!
        seen = []
        orig_r = self.controller.roller_policy.infer

        def spy_r(*args, **kwargs):
            seen.append((
                self.controller.roller_policy._act_filt.copy(),
                self.controller.roller_policy.prev_action.copy(),
                kwargs.get('action_alphas'),
            ))
            return orig_r(*args, **kwargs)

        self.controller.roller_policy.infer = spy_r
        last_rg_filt = None
        for _ in range(15):
            last_rg_filt = self.controller.roller_getup_policy._act_filt.copy()
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=roller_home)
            self.controller.filtered['grav'] = [0.0, 0.0, -1.0]
            self.controller.step()
            if self.controller.status()['recovery']['phase'] == 'walk':
                break
        self.assertEqual(self.controller.status()['recovery']['phase'], 'walk')
        self.assertTrue(seen)
        expected_seed = last_rg_filt / 0.6
        expected_prev = np.clip(expected_seed, -GETUP_HANDOFF_PREV_ACTION_CLIP_RAD,
                                GETUP_HANDOFF_PREV_ACTION_CLIP_RAD)
        np.testing.assert_allclose(seen[0][0], expected_seed, atol=1e-4)
        np.testing.assert_allclose(seen[0][1], expected_prev, atol=1e-4)
        self.assertIsNone(seen[0][2], 'roller handoff must not inject extra EMA phase lag')

    def _enter_active_headstand(self):
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        res = self.controller.set_headstand('toggle')
        self.assertTrue(res['preparing'])
        self.assertTrue(res['loaded'])
        self.controller.action_preparation['warm_passes'] = 1
        self.now += 0.25
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.step()
        self.assertTrue(self.controller.status()['headstand']['active'])

    def test_headstand_loads_model_home_ema15_suppresses_recovery_and_toggles_to_getup(self):
        hs = self.controller.headstand_policy
        self.assertTrue(hs.loaded)
        self.assertEqual(hs.file, 'xgoduck_headstand_flip.onnx')
        self.assertEqual(hs.action_scale, 1.0)
        self.assertAlmostEqual(hs.action_alpha, HEADSTAND_ALPHA, places=4)
        self.assertAlmostEqual(hs.action_alpha_head, HEADSTAND_ALPHA, places=4)
        expected_home = np.array([
            0.0, -5.0, -22.0, -2.0, 20.0, 20.0, 20.0, 0.0, 0.0,
            0.0, 5.0, 22.0, 2.0, -20.0,
        ], dtype=np.float32)
        np.testing.assert_allclose(hs.home_deg, expected_home, atol=1e-2)

        self._enter_active_headstand()
        st = self.controller.status()
        self.assertEqual(st['active_model'], 'xgoduck_headstand_flip.onnx')

        # Inverted headstand gravity must NOT trip getup recovery while headstand is active, and marks achieved=True.
        for _ in range(30):
            self.now += 0.02
            self.frame(enabled=True, acc=(2458, 0, 3277), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.60, 0.0, 0.80]
            self.controller.step()
        st_inv = self.controller.status()
        self.assertTrue(st_inv['headstand']['active'])
        self.assertTrue(st_inv['headstand']['achieved'])
        self.assertEqual(st_inv['recovery']['phase'], 'walk')
        self.assertEqual(st_inv['active_model'], 'xgoduck_headstand_flip.onnx')

        # Toggling off while inverted cleanly exits headstand and immediately hands off to getup (no upside-down walk).
        st_stop = self.controller.set_headstand('toggle')
        self.assertFalse(st_stop['active'])
        self.assertEqual(st_stop['last_exit'], 'manual_stop')
        st_after = self.controller.status()
        self.assertFalse(st_after['headstand']['active'])
        self.assertEqual(st_after['recovery']['phase'], 'getup')
        self.assertEqual(st_after['active_model'], 'xgoduck_getup.onnx')

    def test_headstand_side_collapse_auto_exits_to_getup_and_re_enables_after_standing(self):
        self._enter_active_headstand()
        # Sideways tumble onto shoulder (|gy| > 0.62) for >= 0.45 s -> auto-exit into getup!
        for _ in range(25):
            self.now += 0.02
            self.frame(enabled=True, acc=(400, 3400, -1800), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.10, 0.82, -0.56]
            self.controller.step()
        st_fall = self.controller.status()
        self.assertFalse(st_fall['headstand']['active'])
        self.assertEqual(st_fall['headstand']['last_exit'], 'collapse')
        self.assertEqual(st_fall['recovery']['phase'], 'getup')
        self.assertEqual(st_fall['active_model'], 'xgoduck_getup.onnx')

        # Once getup stands the duck back upright calmly for >= 1.0 s, recovery returns to walk and user can retry.
        for _ in range(60):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.0, 0.0, -1.0]
            self.controller.filtered['gyro_rad'] = [0.0, 0.0, 0.0]
            self.controller.step()
        st_up = self.controller.status()
        self.assertEqual(st_up['recovery']['phase'], 'walk')
        retry = self.controller.set_headstand('start')
        self.assertTrue(retry['preparing'])

    def test_headstand_backward_collapse_and_overflip_auto_exits_to_getup(self):
        self._enter_active_headstand()
        # Backward collapse onto rear shell (gx < -0.45) for >= 0.45 s -> auto-exit into getup.
        for _ in range(25):
            self.now += 0.02
            self.frame(enabled=True, acc=(-3200, 0, 2400), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [-0.80, 0.0, 0.60]
            self.controller.step()
        st = self.controller.status()
        self.assertFalse(st['headstand']['active'])
        self.assertEqual(st['headstand']['last_exit'], 'collapse')
        self.assertEqual(st['recovery']['phase'], 'getup')

    def test_headstand_launch_timeout_exits_to_getup_when_fallen_or_walk_when_upright(self):
        # Case 1: stuck lying forward on nose/belly after 5.0 s -> auto-exit into getup.
        self._enter_active_headstand()
        for _ in range(255):
            self.now += 0.02
            self.frame(enabled=True, acc=(3600, 0, -1900), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.88, 0.0, -0.47]
            self.controller.step()
        st1 = self.controller.status()
        self.assertFalse(st1['headstand']['active'])
        self.assertEqual(st1['headstand']['last_exit'], 'launch_timeout')
        self.assertEqual(st1['recovery']['phase'], 'getup')

        # Reset upright and Case 2: stayed standing upright for 5.0 s -> cleanly exit back to walk (no spurious getup).
        self.controller.recovery.reset()
        self._enter_active_headstand()
        for _ in range(255):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.0, 0.0, -1.0]
            self.controller.step()
        st2 = self.controller.status()
        self.assertFalse(st2['headstand']['active'])
        self.assertEqual(st2['headstand']['last_exit'], 'launch_timeout')
        self.assertEqual(st2['recovery']['phase'], 'walk')

    def test_headstand_post_achieve_brief_dip_tolerated_prolonged_fall_triggers_getup(self):
        self._enter_active_headstand()
        # Achieve stable headstand first (0.4 s)
        for _ in range(20):
            self.now += 0.02
            self.frame(enabled=True, acc=(2458, 0, 3277), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.60, 0.0, 0.80]
            self.controller.step()
        self.assertTrue(self.controller.status()['headstand']['achieved'])

        # Brief 0.6 s forward foot-tap dip (gx=+0.90, gz=-0.43) must be tolerated so policy can self-recover!
        for _ in range(30):
            self.now += 0.02
            self.frame(enabled=True, acc=(3700, 0, -1700), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.90, 0.0, -0.43]
            self.controller.step()
        self.assertTrue(self.controller.status()['headstand']['active'])
        self.assertEqual(self.controller.status()['recovery']['phase'], 'walk')

        # Staying fallen past 1.8 s total -> cleanly exits headstand into getup!
        for _ in range(70):
            self.now += 0.02
            self.frame(enabled=True, acc=(3700, 0, -1700), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.90, 0.0, -0.43]
            self.controller.step()
        st = self.controller.status()
        self.assertFalse(st['headstand']['active'])
        self.assertEqual(st['headstand']['last_exit'], 'fall_lost')
        self.assertEqual(st['recovery']['phase'], 'getup')

    def test_sitstand_stand_timeout_refuses_crouched_walk_handoff_and_returns_to_sit(self):
        # Regression for .88 V46 Runs 2-4: if stand times out after 2.2 s while knees are still folded
        # (~79 deg), controller MUST NOT switch to walk (66-72 deg leg target jump flips backward!).
        # Instead, it must stay on sitstand_policy, smoothly return to 'sit' with stand_timed_out=True,
        # and only hand off to walk when continuous upright settle succeeds (Run 1).
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        crouched = [
            -5.0, -19.0, -50.5, 78.7, 50.4,
            3.4, 16.4, 51.2, -79.8, -53.3,
            24.6, 49.8, 0.0, 0.0, 0.0,
        ]
        # Force sit -> stand without needing live ONNX action semantics
        self.controller.sitstand_phase = 'stand'
        self.controller.sitstand_until = self.now + 1.2
        self.controller._stand_started_at = self.now
        self.controller._stand_settle_count = 0
        self.controller._action_first_target = None

        walk_called = []
        orig_walk_infer = self.controller.policy.infer
        def _watch_walk(*a, **kw):
            walk_called.append(self.now)
            return orig_walk_infer(*a, **kw)
        self.controller.policy.infer = _watch_walk

        # Step 2.4 s while crouched (exceeding 1.2 + 1.0 = 2.2 s hard_timeout)
        for _ in range(120):
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=crouched)
            self.controller.filtered['grav'] = [0.12, 0.0, -0.9927]
            self.controller.filtered['gyro_rad'] = [0.0, 0.0, 0.0]
            self.controller.filtered['angles_deg'] = list(crouched)
            self.controller.filtered['vels_deg'] = [0.0] * 15
            self.controller.step()

        st = self.controller.status()
        self.assertEqual(walk_called, [], 'crouched timeout must NEVER hand off to walk policy!')
        self.assertEqual(st['sitstand']['phase'], 'sit')
        self.assertTrue(st['sitstand']['stand_timed_out'])
        self.assertEqual(st['sitstand']['stand_timeout_count'], 1)
        self.assertEqual(st['last_error'], 'stand_timeout')

        # Now verify upright settled stand DOES hand off cleanly to walk (Run 1 behavior)
        self.controller.sitstand_phase = 'stand'
        self.controller.sitstand_until = self.now + 1.2
        self.controller._stand_started_at = self.now
        self.controller._stand_settle_count = 0
        self.controller._stand_timed_out = False
        for _ in range(50):  # 1.0 s >= 0.55 s min + 8 settle frames
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
            self.controller.filtered['grav'] = [0.0, 0.0, -1.0]
            self.controller.filtered['gyro_rad'] = [0.0, 0.0, 0.0]
            self.controller.filtered['angles_deg'] = list(DEFAULT_DEG)
            self.controller.filtered['vels_deg'] = [0.0] * 15
            self.controller.step()
            if self.controller.sitstand_phase == 'idle':
                break
        st_ok = self.controller.status()
        self.assertEqual(st_ok['sitstand']['phase'], 'idle')
        self.assertFalse(st_ok['sitstand']['stand_timed_out'])
        self.assertTrue(len(walk_called) >= 1)

    def test_sitstand_stand_timeout_allows_walk_handoff_when_already_upright_standing(self):
        # XgoDuck-friendly refinement: if 2.2 s hard_timeout expires while the robot IS already standing
        # upright (knees <= 22 deg, |pitch| <= 15 deg, |roll| <= 16 deg, |gyro| <= 1.2 rad/s) — e.g.,
        # ankles slightly past SITSTAND_SETTLE_ANKLE_ERR_DEG so settle_cnt stayed 0 — hand off cleanly
        # to walk instead of sitting back down!
        self.frame(enabled=True, acc=(0, 0, -4096), angles=list(DEFAULT_DEG))
        self.controller.set_mode('policy')
        standing_offset_ankle = list(DEFAULT_DEG)
        # Keep knees upright (12 deg <= 22 deg) but push ankles 18 deg off DEFAULT_DEG (> 14 deg settle limit)
        standing_offset_ankle[3] = 12.0
        standing_offset_ankle[8] = -12.0
        standing_offset_ankle[4] = DEFAULT_DEG[4] + 18.0
        standing_offset_ankle[9] = DEFAULT_DEG[9] - 18.0

        self.controller.sitstand_phase = 'stand'
        self.controller.sitstand_until = self.now + 1.2
        self.controller._stand_started_at = self.now
        self.controller._stand_settle_count = 0
        self.controller._action_first_target = None

        walk_called = []
        orig_walk_infer = self.controller.policy.infer
        def _watch_walk(*a, **kw):
            walk_called.append(self.now)
            return orig_walk_infer(*a, **kw)
        self.controller.policy.infer = _watch_walk

        for _ in range(115):  # 2.30 s > 2.20 s hard_timeout
            self.now += 0.02
            self.frame(enabled=True, acc=(0, 0, -4096), angles=standing_offset_ankle)
            self.controller.filtered['grav'] = [0.07, 0.0, -0.9975]  # ~4 deg pitch
            self.controller.filtered['gyro_rad'] = [0.0, 0.1, 0.0]
            self.controller.filtered['angles_deg'] = list(standing_offset_ankle)
            self.controller.filtered['vels_deg'] = [0.0] * 15
            self.controller.step()
            if self.controller.sitstand_phase == 'idle':
                break

        st = self.controller.status()
        self.assertEqual(st['sitstand']['phase'], 'idle')
        self.assertFalse(st['sitstand']['stand_timed_out'])
        self.assertTrue(len(walk_called) >= 1)


if __name__ == '__main__':
    unittest.main()
