"""Exercise the pinned upstream motion stack through the AI boundary without physical I/O."""
import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
import controller
import wire
from motion_access import MotionAccess
from rl_core import DEFAULT_DEG, MOTOR_IDS


def method_sha256(node):
    """Pin syntax independently of Python 3.11/3.13 AST dump formatting."""
    def canonical(value):
        if isinstance(value, ast.AST):
            return [type(value).__name__, [[key, canonical(item)]
                    for key, item in ast.iter_fields(value) if key != 'type_params']]
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, bytes):
            return {'bytes': value.hex()}
        return value
    return hashlib.sha256(json.dumps(canonical(node), separators=(',', ':'),
                                     ensure_ascii=True).encode()).hexdigest()


class BaselineTest(unittest.TestCase):
    def test_motion_sources_models_and_matching_web_match_recorded_baseline(self):
        manifest = json.loads((ROOT / 'provenance/motion.json').read_text())
        for name, expected in manifest['sha256'].items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), expected)
        source = (ROOT / 'sketch/sketch.ino').read_text()
        for overlay in (manifest['sketch']['id_protection_overlays']
                        + manifest['sketch']['servo_reply_diagnostic_overlays']
                        + manifest['sketch']['reliable_transport_overlays']
                        + manifest['imu_recovery_overlay']['sketch_overlays']
                        + manifest['sketch']['sitting_calibration_overlays']):
            self.assertEqual(source.count(overlay['integrated']), 1)
            source = source.replace(overlay['integrated'], overlay['upstream'])
        for line in manifest['sketch']['optional_overlay']:
            self.assertEqual(source.count(line), 1)
            source = source.replace(line+'\n', '')
        bridge = manifest['sketch']['bridge_overlay']
        self.assertEqual(source.count(bridge['integrated']), 1)
        source = source.replace(bridge['integrated'], bridge['upstream'])
        for overlay in manifest['sketch']['servo_test_overlays']:
            self.assertEqual(source.count(overlay['integrated']), 1)
            source = source.replace(overlay['integrated'], overlay['upstream'])
        for overlay in manifest['sketch'].get('runtime_gains_overlays', []):
            self.assertEqual(source.count(overlay['integrated']), overlay.get('count', 1))
            source = source.replace(overlay['integrated'], overlay['upstream'])
        for overlay in manifest['sketch'].get('transport_overlays', []):
            self.assertEqual(source.count(overlay['integrated']), 1)
            source = source.replace(overlay['integrated'], overlay['upstream'])
        display = manifest['sketch']['startup_display_overlay']
        self.assertEqual(source.count(display['integrated']), 1)
        source = source.replace(display['integrated'], display['upstream'])
        for overlay in manifest['mcu_compatibility']['battery_overlays']:
            self.assertEqual(source.count(overlay['integrated']), 1)
            source = source.replace(overlay['integrated'], overlay['upstream'])
        self.assertEqual(hashlib.sha256(source.encode()).hexdigest(), manifest['sketch']['source_sha256'])

    def test_motion_math_models_and_control_methods_keep_upstream_implementation(self):
        manifest = json.loads((ROOT / 'provenance/motion.json').read_text())
        for name in manifest['stable_exact_files']:
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(),
                                 manifest['source']['sha256'][name])
        source_overlays = {}
        for group in ('speech_mouth_overlay', 'default_pose_overlay', 'imu_recovery_overlay'):
            for name, overlays in manifest[group]['source_overlays'].items():
                source_overlays.setdefault(name, []).extend(overlays)
        for name, overlays in source_overlays.items():
            with self.subTest(source_overlay=name):
                source = (ROOT / name).read_text()
                for overlay in overlays:
                    self.assertEqual(source.count(overlay['integrated']), 1)
                    source = source.replace(overlay['integrated'], overlay['upstream'])
                self.assertEqual(hashlib.sha256(source.encode()).hexdigest(),
                                 manifest['source']['sha256'][name])
        node = next(n for n in ast.parse((ROOT / 'python/controller.py').read_text()).body
                    if isinstance(n, ast.ClassDef) and n.name == 'Controller')
        actual = {n.name: method_sha256(n)
                  for n in node.body if isinstance(n, ast.FunctionDef)}
        for name, digest in manifest['stable_controller_methods'].items():
            with self.subTest(method=name):
                self.assertEqual(actual[name], digest)
        for name, digest in manifest['preserved_sha256'].items():
            with self.subTest(preserved=name):
                self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), digest)

    def test_existing_mcu_normal_control_matches_stable_and_preserves_wire_abi(self):
        provenance = json.loads((ROOT / 'provenance/motion.json').read_text())
        manifest = provenance['mcu_compatibility']
        self.assertEqual(wire.STATE.format, manifest['state_format'])
        self.assertEqual(wire.COMMAND.format, manifest['command_format'])
        source = (ROOT / 'sketch/sketch.ino').read_text()
        start = source.index('static void controlTask(')
        task = source[start:source.index('\nstatic void reportTask(', start)]
        for overlay in (provenance['sketch']['servo_reply_diagnostic_overlays']
                        + provenance['sketch']['reliable_transport_overlays']
                        + provenance['imu_recovery_overlay']['sketch_overlays']
                        + provenance['sketch']['sitting_calibration_overlays']):
            if overlay.get('control_task'):
                self.assertEqual(task.count(overlay['integrated']), 1)
                task = task.replace(overlay['integrated'], overlay['upstream'])
        servo_test_overlays = [o for o in provenance['sketch']['servo_test_overlays'] if o.get('control_task')]
        for overlay in servo_test_overlays + manifest['gain_call_overlays'] + manifest['battery_overlays']:
            self.assertEqual(task.count(overlay['integrated']), overlay.get('count', 1))
            task = task.replace(overlay['integrated'], overlay['upstream'])
        self.assertEqual(hashlib.sha256(task.encode()).hexdigest(), manifest['normal_control_task_sha256'])

    def make_motion(self, enabled, synchronized_clock=False, *, mask=wire.ALL_MASK):
        self.now, self.seq = 20., 0
        if synchronized_clock:
            timer = patch('controller.time.monotonic', side_effect=lambda: self.now)
            timer.start()
            self.addCleanup(timer.stop)
        self.c = controller.Controller(Mock())  # Actual five ONNX sessions.
        self.access = MotionAccess(self.c, clock=lambda: self.now)
        self.feedback(enabled, mask=mask)
        self.access.heartbeat(101)

    def feedback(self, enabled=True, *, mask=wire.ALL_MASK, servo_debug=False,
                 command_seq=None, command_age_us=0, targets=DEFAULT_DEG,
                 angles=DEFAULT_DEG, sample_us=None, imu_ok=True):
        self.seq += 1
        sample = self.seq * 10000 if sample_us is None else sample_us
        flags = int(imu_ok) | (2 if enabled else 0) | (16 if servo_debug else 0)
        raw = wire.STATE.pack(b'DQS1', 1, flags, mask,
            self.seq, sample, sample, self.c.seq if command_seq is None else command_seq,
            command_age_us, 10000, 500, 0, 0, 0,
            0, 0, -16384, 0, 0, 0, *angles, *([0.] * 15), *targets)
        self.c.receive(raw)

    def battery_tick(self, millivolts, *, enabled=True, elapsed=.125):
        self.now += elapsed
        self.feedback(enabled)
        self.c.receive_diagnostics(wire.DIAGNOSTIC_V2.pack(b'DQD2', *([0] * 16), millivolts))
        self.c.step()
        if self.c.action_preparation:
            self.c._keep_warm_idle()

    def test_servo_test_start_probes_target_missing_from_latest_frame(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        self.c.set_mode('servo_debug')
        self.feedback(enabled=False, mask=0, servo_debug=True)
        target_id = 12
        def notify(name, payload):
            self.assertEqual(name, 'duck_servo')
            _, op, sid, _, _, _, _, session = wire.SERVO.unpack(payload)
            self.assertEqual((op, sid), (wire.SERVO_TEST_START, target_id))
            self.c.receive_servo_reply(wire.SERVO_REPLY.pack(b'DQS3', op, sid, 1, 0, 2033, session, 0, 0))
        self.c.bridge.notify.side_effect = notify
        started = self.c.servo_test('start', target_id)
        self.assertEqual(started['raw_pos'], 2033)
        with self.assertRaisesRegex(ValueError, 'No servo replied'):
            self.c.servo_test('move', target_id, started['session'], 2)

    def test_servo_test_stop_cancels_pending_move_and_requires_matching_torque_readback(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        self.c.set_mode('servo_debug')
        self.feedback(enabled=False, servo_debug=True)
        target_id, session = 12, 42
        self.c.guarded_servo_test = (target_id, session)
        move_sent = Event()
        torque_off = False

        def notify(name, payload):
            self.assertEqual(name, 'duck_servo')
            _, op, sid, _, _, _, _, sid_session = wire.SERVO.unpack(payload)
            self.assertEqual((sid, sid_session), (target_id, session))
            if op == wire.SERVO_TEST_MOVE:
                move_sent.set()
                return
            self.assertEqual(op, wire.SERVO_TEST_STOP)
            self.c.receive_servo_reply(wire.SERVO_REPLY.pack(b'DQS3', op, sid, 1, 1, 0, session + 1, 0, 0))
            self.assertFalse(self.c.servo_reply_event.is_set())
            self.c.receive_servo_reply(wire.SERVO_REPLY.pack(b'DQS3', op, sid, 1, torque_off, 0, session, 0, 0))

        self.c.bridge.notify.side_effect = notify
        with ThreadPoolExecutor(max_workers=1) as worker:
            move = worker.submit(self.c.servo_test, 'move', target_id, session, 30)
            self.assertTrue(move_sent.wait(1))
            with self.assertRaisesRegex(ValueError, 'did not confirm that torque is off'):
                self.c.servo_test('stop', target_id, session)
            with self.assertRaisesRegex(ValueError, 'angle update cancelled'):
                move.result(timeout=1)
        torque_off = True
        reply = self.c.servo_test('stop', target_id, session)
        self.assertTrue(reply['torque_off'])
        self.assertIsNone(self.c.guarded_servo_test)

    def pose_frame(self, expected_mode=wire.HOLD, **feedback):
        self.now += controller.CONTROL_PERIOD
        self.feedback(**feedback)
        self.c.bridge.notify.reset_mock()
        self.c.step()
        method, payload = self.c.bridge.notify.call_args.args
        self.assertEqual(method, 'duck_command')
        packet = wire.COMMAND.unpack(payload)
        self.assertEqual(packet[4], expected_mode)
        for sent, logged in zip(packet[7:], self.c.last_action):
            self.assertAlmostEqual(sent, logged, delta=1e-5)  # Wire targets are float32.
        return packet[7:]

    def test_default_pose_scales_with_largest_angle_and_finishes_all_joints_together(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        home = self.c.policy.default_deg
        for delta, seconds in ((15., 1.), (75., 1.5), (120., 2.), (168., 2.)):
            with self.subTest(delta=delta):
                self.c.set_mode('off')
                self.feedback(enabled=False)
                self.access.web_mode('hold')
                # The robot moved between the click and ARM. Use the actual ARM sample.
                start = home.copy()
                start[2] -= 12.
                start[12] += delta
                start[14] += 9.
                prev = self.pose_frame(wire.ARM, enabled=False, angles=start)
                self.assertEqual(list(prev), start)
                frames = round(seconds / controller.CONTROL_PERIOD)
                for i in range(1, frames + 1):
                    if i == 12:
                        self.access.web_mode('hold')  # A repeated click must not restart the ramp.
                    point = self.pose_frame(angles=prev, targets=prev)
                    progress = (start[12] - point[12]) / delta
                    self.assertAlmostEqual((point[2] - start[2]) / 12., progress, places=5)
                    self.assertAlmostEqual((start[14] - point[14]) / 9., progress, places=5)
                    self.assertLessEqual(0., point[12])
                    self.assertLess(point[12], prev[12])
                    if i in (1, frames):
                        self.assertLess(prev[12] - point[12], .01)
                    if 2*i == frames:
                        self.assertAlmostEqual(progress, .5)
                    prev = point
                self.assertEqual(list(prev), home)
                self.assertEqual(list(self.pose_frame()), home)

    def test_default_pose_from_policy_and_roller_change_use_measured_pose(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.set_mode('hold')
        start = DEFAULT_DEG.copy()
        start[3] = -120.
        self.assertEqual(list(self.pose_frame(angles=start)), start)
        for _ in range(20):
            point = self.pose_frame(angles=start)
        self.assertTrue(start[3] < point[3] < DEFAULT_DEG[3])
        self.c.set_roller_mode(True)
        self.assertEqual(self.pose_frame(angles=point), point)
        self.c.command(mouth=18.)
        self.assertEqual(self.pose_frame()[14], 18.)
        self.c.command(mouth=0.)
        for _ in range(100):
            point = self.pose_frame()
        self.assertEqual(list(point), self.c.roller_policy.default_deg)

    def test_default_pose_does_not_catch_up_after_pause_or_survive_disarm(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('hold')
        start = DEFAULT_DEG.copy()
        start[12] = 160.
        point = self.pose_frame(angles=start)
        for _ in range(45):
            point = self.pose_frame(angles=point, targets=point)
        self.now += 2.
        self.c.bridge.notify.reset_mock()
        self.c.step()
        self.c.bridge.notify.assert_not_called()
        self.assertTrue(self.c.fault_hold)
        resumed = self.pose_frame(angles=point, targets=point)
        self.assertEqual(resumed, point)
        self.assertLess(self.pose_frame(angles=resumed)[12], resumed[12])
        self.c.set_mode('off')
        self.pose_frame(wire.DISARM)
        self.feedback(enabled=False)
        self.c.set_mode('hold')
        start[12] = -70.
        self.assertEqual(list(self.pose_frame(wire.ARM, enabled=False, angles=start)), start)
        self.assertLess(self.pose_frame(angles=start)[12], -69.)
        self.pose_frame(wire.DISARM, imu_ok=False)
        self.assertEqual(self.c.mode, 'shadow')
        self.pose_frame(wire.DISARM, enabled=False)

    def test_default_pose_resumes_from_last_accepted_target_after_command_loss(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('hold')
        start = DEFAULT_DEG.copy()
        start[12] = 168.
        retained = self.pose_frame(angles=start)
        for _ in range(40):
            retained = self.pose_frame(angles=retained, targets=retained)
        accepted = self.c.seq
        # Feedback continues, but several consecutive outgoing commands are lost.
        for tick in range(1, 9):
            self.now += .02
            self.feedback(angles=retained, targets=retained, command_seq=accepted,
                          command_age_us=tick * 20000)
            self.c.step()
        self.assertTrue(self.c.fault_hold)
        self.assertEqual(self.c.bridge_recovery, 'command')
        self.feedback(angles=retained, targets=retained, command_seq=self.c.seq)
        self.c.step()
        self.assertIsNone(self.c.bridge_recovery)
        self.assertEqual(self.pose_frame(angles=retained, targets=retained), retained)
        self.assertLess(self.pose_frame(angles=retained, targets=retained)[12], retained[12])

    def test_calibration_pose_uses_hold_and_disarms_when_its_heartbeat_expires(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        self.access.web_mode('calibrate')
        self.c.cal_done[2] = True
        self.c.bridge.notify.reset_mock()
        self.assertEqual(self.access.start_calibration_pose(), {'mode': 'hold'})
        cal_frames = [wire.CAL.unpack(call.args[1])[2]
                      for call in self.c.bridge.notify.call_args_list if call.args[0] == 'duck_cal']
        self.assertEqual(cal_frames, [wire.CAL_EXIT])
        self.assertFalse(any(self.c.cal_done))
        self.c.step()
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.ARM)
        self.feedback()
        self.c.step()
        target = wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])
        self.assertEqual(target[4], wire.HOLD)
        self.assertEqual(list(target[7:]), self.c.policy.default_deg)
        targets_by_id = dict(zip(MOTOR_IDS, target[7:]))
        self.assertEqual([targets_by_id[sid] for sid in (13, 14, 23, 24)],
                         [-2.0, 20.0, 2.0, -20.0])
        self.now += 1.5
        self.feedback()
        self.assertEqual(self.access.renew_calibration_pose(), {'ok': True})
        self.now += 1.75
        self.feedback()
        self.access.tick()
        self.assertEqual(self.c.mode, 'hold')
        self.now += .5
        self.feedback()
        with self.assertRaisesRegex(ValueError, 'test has ended'):
            self.access.renew_calibration_pose()
        self.access.tick()
        self.assertEqual(self.c.mode, 'shadow')
        self.c.step()
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.DISARM)

    def test_calibration_pose_needs_full_feedback_and_manual_hold_drops_its_lease(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        self.access.web_mode('calibrate')
        self.feedback(enabled=False, mask=wire.ALL_MASK & ~(1 << 2))
        with self.assertRaisesRegex(ValueError, 'All 15 servos'):
            self.access.start_calibration_pose()
        self.assertEqual(self.c.mode, 'calibrate')
        self.feedback(enabled=False)
        self.access.start_calibration_pose()
        self.feedback()
        self.access.web_mode('hold')
        self.now += 3.
        self.feedback()
        self.access.tick()
        self.assertEqual(self.c.mode, 'hold')
        with self.assertRaisesRegex(ValueError, 'test has ended'):
            self.access.renew_calibration_pose()

    def test_feedback_pause_preserves_torque_and_resumes_original_mode(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        for mode, command_mode in (('hold', wire.HOLD), ('policy', wire.POLICY)):
            with self.subTest(mode=mode):
                self.c.set_mode(mode)
                self.c.command(twist=[.1, 0., 0.])
                self.c.step()
                self.c.bridge.notify.reset_mock()
                self.now += .16
                self.c.step()
                self.now += .5
                self.c.step()
                self.c.bridge.notify.assert_not_called()
                self.assertTrue(self.c.fault_hold)
                self.assertEqual(self.c.mode, mode)

                self.feedback()
                self.c.step()
                command = wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])
                self.assertEqual(command[4], command_mode)
                self.assertEqual(command[2], self.c.feedback.sample_us)
                self.assertEqual(self.c.mode, mode)
                self.assertFalse(self.c.fault_hold)
                self.assertEqual(self.c.last_error, '')
                self.assertEqual(self.c.twist, [0., 0., 0.])
                self.assertIn('ignored', self.c.command(twist=[.1, 0., 0.]))
                self.c.command(twist=[0., 0., 0.])
                self.assertEqual(self.c.command(twist=[.1, 0., 0.]), {'ok': True})

    def test_live_feedback_with_a_frozen_command_echo_only_sends_retained_targets(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.command(twist=[.1, 0., 0.])
        self.c.step()
        accepted = self.c.seq
        targets = [17.] * 15
        for tick in range(1, 43):
            self.now += .025
            self.feedback(command_seq=accepted, command_age_us=tick * 25000, targets=targets)
            self.c.step()
            if tick == 8:
                self.c.bridge.notify.reset_mock()
        self.assertEqual(self.c.bridge_stall(), 'command')
        self.assertTrue(self.c.fault_hold)
        self.assertEqual(self.c.twist, [0.] * 3)
        self.assertGreater(self.c.bridge.notify.call_count, 1)
        for call in self.c.bridge.notify.call_args_list:
            packet = wire.COMMAND.unpack(call.args[1])
            self.assertEqual(packet[4], wire.HOLD)
            self.assertEqual(packet[7:], tuple(targets))

        self.feedback(command_seq=accepted)  # A fresh state alone is insufficient.
        self.c.step()
        self.assertEqual(self.c.status()['bridge_recovery'], 'command')
        self.feedback(command_seq=self.c.seq, targets=targets)
        self.c.step()
        self.c.step()
        self.assertIsNone(self.c.status()['bridge_recovery'])
        self.assertFalse(self.c.fault_hold)
        self.assertEqual(self.c.mode, 'policy')
        self.assertEqual(self.c.twist, [0.] * 3)

    def test_soft_reconnect_never_arms_after_the_mcu_unloaded(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('hold')
        self.c.step()
        self.now += 1.01
        self.assertEqual(self.c.bridge_stall(), 'feedback')
        self.c.bridge.notify.reset_mock()
        self.c.step()
        self.c.bridge.notify.assert_not_called()

        self.feedback(enabled=False)
        with self.assertRaisesRegex(ValueError, 'Bridge is reconnecting'):
            self.c.set_mode('policy')
        self.c.step()
        self.feedback(enabled=False)
        self.c.step()
        self.assertIsNone(self.c.status()['bridge_recovery'])
        self.assertEqual(self.c.mode, 'shadow')
        self.assertEqual({wire.COMMAND.unpack(call.args[1])[4]
                          for call in self.c.bridge.notify.call_args_list}, {wire.DISARM})

    def test_no_command_stall_when_the_controller_is_not_transmitting(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        self.c.step()
        self.now += 1.01
        self.feedback(enabled=False, command_seq=0, command_age_us=0xffffffff)
        self.assertIsNone(self.c.bridge_stall())

    def test_feedback_pause_preserves_sitting_and_cancels_queued_stand(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.set_sitstand('sit')
        self.c.action_preparation['warm_passes'] = 1
        self.now += .21
        self.feedback()
        self.c.step()
        self.assertEqual(self.c.sitstand_phase, 'sit')
        self.c.set_sitstand('stand')

        self.now += .16
        self.c.step()
        self.feedback()
        self.c.step()
        self.assertFalse(self.c.fault_hold)
        self.assertIsNone(self.c.action_preparation)
        self.assertEqual(self.c.sitstand_phase, 'sit')
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_sitstand.onnx')

    def test_feedback_return_reports_actual_mcu_disarm_without_rearming(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('hold')
        self.now += .16
        self.c.step()
        self.feedback(enabled=False)
        self.c.step()
        self.assertEqual(self.c.mode, 'shadow')
        self.assertFalse(self.c.fault_hold)
        self.assertEqual(self.c.last_error, 'MCU released torque during the feedback pause')
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.DISARM)

    def test_imu_reinitialization_keeps_torque_off_after_feedback_recovers(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.bridge.notify.reset_mock()
        self.feedback(enabled=False, imu_ok=False)
        self.c.step()
        for _ in range(6):
            self.now += .02
            self.feedback(enabled=False)
            self.c.step()
        self.assertEqual(self.c.mode, 'shadow')
        self.assertFalse(self.c.arm_pending)
        commands = [wire.COMMAND.unpack(call.args[1])[4]
                    for call in self.c.bridge.notify.call_args_list if call.args[0] == 'duck_command']
        self.assertTrue(commands)
        self.assertEqual(set(commands), {wire.DISARM})

    def test_battery_warns_once_then_disarms_and_requires_recovery(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.battery_warning = Mock()
        with patch('controller.threading.Thread') as audio:
            for _ in range(41):
                self.battery_tick(6700)
            self.assertEqual(self.c.status()['battery'],
                             dict(voltage_v=6.7, below_threshold=False, low=False, phase='normal'))
            self.assertIsNone(self.c.battery_since)
            for _ in range(8):
                self.battery_tick(6600)
            self.assertIsNotNone(self.c.battery_since)
            self.battery_tick(6700)
            self.assertIsNone(self.c.battery_since)
            for _ in range(40):
                self.battery_tick(6600)
            self.assertEqual(self.c.status()['battery'],
                             dict(voltage_v=6.6, below_threshold=True, low=False, phase='normal'))
            self.battery_tick(6600)
            self.assertEqual(self.c.battery_phase, 'warning')
            audio.assert_called_once_with(target=self.c._play_battery_warning,
                                          args=(self.c.battery_warning_done,),
                                          name='battery-warning', daemon=True)
            self.assertEqual(self.c.status()['battery'],
                             dict(voltage_v=6.6, below_threshold=True, low=True, phase='warning'))
            with self.assertRaisesRegex(ValueError, 'Low battery'):
                self.c.set_mode('hold')
            for _ in range(64):
                self.battery_tick(6600)
            self.assertEqual(self.c.battery_phase, 'warning')
            self.assertEqual(self.c.sitstand_phase, 'sit')
            self.assertEqual(self.c.status()['active_model'], 'xgoduck_sitstand.onnx')
            self.c._play_battery_warning(self.c.battery_warning_done)
            self.c.battery_warning.assert_called_once_with()
            self.battery_tick(6600)
            self.assertEqual(self.c.battery_phase, 'locked')
            self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.DISARM)
            for _ in range(20):
                self.battery_tick(7500, enabled=False)
            self.assertEqual(self.c.status()['battery'],
                             dict(voltage_v=7.5, below_threshold=False, low=True, phase='locked'))
            for _ in range(17):
                self.battery_tick(7600, enabled=False)
            self.assertEqual(self.c.battery_phase, 'normal')
            self.assertEqual(self.c.mode, 'off')
            audio.assert_called_once()

    def test_charge_reminder_requires_fresh_low_voltage_and_rearms_after_charge(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.battery_warning = Mock()
        with patch('controller.threading.Thread') as audio:
            for _ in range(82):
                self.battery_tick(7000)
            for _ in range(80):
                self.battery_tick(6900)
            self.battery_tick(6900, elapsed=.5)  # A gap restarts confirmation.
            for _ in range(79):
                self.battery_tick(6900)
            audio.assert_not_called()
            self.battery_tick(6900)
            audio.assert_called_once_with(target=self.c.battery_warning, kwargs={'reminder': True},
                                          name='charge-reminder', daemon=True)
            self.assertEqual((self.c.battery_phase, self.c.mode), ('normal', 'policy'))
            for mv in [7000]*24 + [7600]*8 + [6800]*90:
                self.battery_tick(mv)
            audio.assert_called_once()
            for mv in [7600]*17 + [6900]*81:
                self.battery_tick(mv)
            self.assertEqual(audio.call_count, 2)
            for _ in range(41):
                self.battery_tick(6600)
            self.assertEqual(self.c.battery_phase, 'warning')
            self.assertEqual(audio.call_args.kwargs['name'], 'battery-warning')

    def test_short_warning_allows_sit_to_run_before_disarm(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('hold')
        for _ in range(41):
            self.battery_tick(5900)
        self.assertTrue(self.c.battery_warning_done.is_set())
        self.assertEqual(self.c.action_preparation['name'], 'sit')
        for _ in range(10):
            self.battery_tick(5900)
        self.assertEqual(self.c.sitstand_phase, 'sit')
        self.assertEqual(self.c._last_policy_file, 'xgoduck_sitstand.onnx')
        for _ in range(8):
            self.battery_tick(5900)
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(self.c.battery_phase, 'locked')

    def test_feedback_lost_during_battery_sit_disarms_immediately(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        for _ in range(44):
            self.battery_tick(5900)
        self.assertEqual(self.c.sitstand_phase, 'sit')
        self.now += .2
        self.c.step()
        self.assertEqual(self.c.mode, 'off')
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.DISARM)

    def test_battery_disarms_if_warning_never_finishes(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('hold')
        self.c.battery_warning = Mock()
        with patch('controller.threading.Thread'):
            for _ in range(41):
                self.battery_tick(5900)
            self.assertEqual(self.c.battery_phase, 'warning')
            self.assertFalse(self.c.battery_warning_done.is_set())
            for _ in range(int(controller.BATTERY_WARNING_TIMEOUT_S / .125)):
                self.battery_tick(5900)
        self.assertEqual(self.c.battery_phase, 'locked')
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.DISARM)

    def test_battery_does_not_arm_unpowered_servos_and_ignores_missing_voltage(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        self.c.receive_diagnostics(wire.DIAGNOSTIC.pack(b'DQD1', *([0] * 16)))
        self.assertEqual(self.c.status()['battery'],
                         dict(voltage_v=None, below_threshold=False, low=False, phase='normal'))
        for _ in range(41):
            self.battery_tick(5900, enabled=False)
        self.assertEqual(self.c.battery_phase, 'locked')
        self.assertEqual(self.c.sitstand_phase, 'idle')
        self.assertTrue(self.c.bridge.notify.call_args_list)
        for command in self.c.bridge.notify.call_args_list:
            self.assertEqual(wire.COMMAND.unpack(command.args[1])[4], wire.DISARM)

    def test_stand_uses_restored_signature_then_arms_at_measured_pose(self):
        self.make_motion(enabled=False)
        result = self.access.start_action(kind='stand', session=101)
        self.assertEqual(result['status'], 'accepted')
        self.c.step()
        command = wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])
        self.assertEqual(command[4], wire.ARM)
        self.assertEqual(list(command[7:]), list(self.c.feedback.angles))
        self.feedback(enabled=True)
        self.c.step()
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.POLICY)
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')

    def test_stand_tolerates_fifteen_missed_feedback_frames_for_one_servo(self):
        self.make_motion(enabled=False, synchronized_clock=True)
        index = controller.MOTOR_IDS.index(22)
        missing_22 = wire.ALL_MASK ^ (1 << index)
        missing_21_and_22 = missing_22 ^ (1 << controller.MOTOR_IDS.index(21))
        start = self.now
        for missed in range(1, 16):
            self.now = start + missed / 100
            self.feedback(enabled=False, mask=missing_22 if missed <= 8 else missing_21_and_22)
            status = self.c.status()
            self.assertNotIn(22, status['servo_ids'])
            self.assertIn(22, status['motion_servo_ids'])
            self.assertFalse(status['full_robot_ready'])
        self.c.bridge.notify.assert_not_called()
        self.assertEqual(self.access.start_action(kind='stand', session=101)['status'], 'accepted')
        self.c.step()
        command = wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])
        self.assertEqual(command[4], wire.ARM)
        self.assertAlmostEqual(command[7 + index], DEFAULT_DEG[index])

        self.now = start + .16
        self.feedback(enabled=True, mask=missing_21_and_22)
        status = self.c.status()
        self.assertIn(21, status['motion_servo_ids'])
        with self.assertRaisesRegex(ValueError, '22 号舵机'):
            self.access._require_feedback(status)

        self.now += .01
        angles = list(DEFAULT_DEG)
        angles[index] = 12.5
        self.feedback(enabled=True, mask=wire.ALL_MASK, angles=angles)
        status = self.c.status()
        self.assertEqual(status['angles'][index], 12.5)
        self.assertTrue(status['full_robot_ready'])
        self.assertIn(22, status['motion_servo_ids'])

    def test_motion_feedback_window_expires_on_time_gap_or_mcu_restart(self):
        mask = wire.ALL_MASK ^ (1 << controller.MOTOR_IDS.index(22))
        self.make_motion(enabled=False, synchronized_clock=True, mask=mask)
        self.assertNotIn(22, self.c.status()['motion_servo_ids'])

        self.now += .01
        self.feedback(enabled=False)
        self.now += .10
        self.feedback(enabled=False, mask=mask)
        self.assertIn(22, self.c.status()['motion_servo_ids'])
        self.now += .051
        self.assertNotIn(22, self.c.status()['motion_servo_ids'])

        self.now += .01
        self.feedback(enabled=False, sample_us=100_000)
        self.now += .01
        self.feedback(enabled=False, mask=mask, sample_us=250_001)
        self.assertNotIn(22, self.c.status()['motion_servo_ids'])

        self.now += .01
        self.feedback(enabled=False, sample_us=260_000)
        self.seq += 15  # Dropped Bridge packets still count toward the frame window.
        self.now += .12
        self.feedback(enabled=False, mask=mask, sample_us=380_000)
        self.assertNotIn(22, self.c.status()['motion_servo_ids'])

        self.now += .01
        self.feedback(enabled=False, sample_us=390_000)
        self.now += .01
        self.feedback(enabled=False, mask=mask, sample_us=400_000)
        self.assertIn(22, self.c.status()['motion_servo_ids'])
        self.seq -= 2  # The new stream can reuse a sequence and timestamp.
        self.now += .01
        self.feedback(enabled=False, mask=mask, sample_us=390_000)
        self.assertNotIn(22, self.c.status()['motion_servo_ids'])

    def test_ten_second_voice_move_uses_walk_and_stops_inputs_on_deadline(self):
        # Advance the controller's input timeout and the voice lease together.
        # A fast loop with real wall time would miss the one-second cutoff.
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.step()
        self.access.state()
        for _ in range(22):
            self.now += .05
            self.feedback()
            self.c.step()
            self.access.heartbeat(101)
            self.access.tick()
        result = self.access.start_action(kind='move', twist=[.2, 0, 0], duration=10., session=101)
        self.assertEqual(result['status'], 'accepted')
        self.assertAlmostEqual(self.access.action['deadline']-self.access.action['started_at'], 10.)
        self.c.step()
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')
        self.assertEqual(self.c.twist, [.2, 0., 0.])
        deadline = self.access.action['deadline']
        # Keep the actual standing observation/feedback alive during the lease.
        for _ in range(200):
            self.now += .05
            self.feedback()
            self.c.step()
            self.access.heartbeat(101)
            self.access.tick()
            self.assertEqual(self.access.action['deadline'], deadline)
            if self.now < deadline:
                self.assertEqual(self.access.action['state'], 'running')
                self.assertEqual(self.c.twist, [.2, 0., 0.])
        self.now += .01
        self.feedback()
        self.access.heartbeat(101)
        self.access.tick()
        self.assertEqual(self.access.action['state'], 'completed')
        self.assertEqual(self.c.twist, [0, 0, 0])
        self.assertEqual(self.c.mode, 'policy')

    def test_web_input_expiry_stops_travel_and_keeps_balance(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.command(twist=[.2, 0., 0.])
        self.now += 1.1
        self.feedback()
        self.c.step()
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.assertEqual(self.c.mode, 'policy')
        self.assertEqual(wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])[4], wire.POLICY)

    def test_stale_voice_session_does_not_renew_stable_input_timeout(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.access.start_action(kind='stand', session=101)
        self.now += .9
        self.feedback()
        self.access.tick()
        self.assertEqual(self.access.action['state'], 'cancelled')
        self.assertEqual(self.c.input_source, 'web')
        self.assertEqual(self.c.twist, [0., 0., 0.])
        cancelled_input_time = self.c.web_time
        self.now += 2.
        self.feedback()
        self.access.tick()
        self.assertEqual(self.c.web_time, cancelled_input_time)

    def test_stable_defaults_and_roller_selection_keep_fixed_encoder_center(self):
        self.make_motion(enabled=True)
        self.assertFalse(self.c.roller_mode)
        self.assertEqual(self.c.policy.file, 'xgoduck_walk.onnx')
        self.assertEqual(self.c.policy.action_alpha_head, .45)
        encoder_center = self.c.status()['encoder_center']
        self.c.set_roller_mode(True)
        self.assertEqual(self.c.policy.file, 'xgoduck_roller.onnx')
        self.assertEqual(self.c.policy.action_scale, .6)
        self.assertNotEqual(self.c.policy.default_deg, DEFAULT_DEG)
        self.c.set_roller_mode(False)
        self.assertEqual(self.c.policy.default_deg, DEFAULT_DEG)
        self.assertEqual(self.c.status()['encoder_center'], encoder_center)

    def test_hardware_raw_feedback_never_pushes_software_center_commands(self):
        self.make_motion(enabled=False)
        self.c.receive_raw(wire.RAW.pack(b'DQR2', wire.ALL_MASK, 0, *([2047] * 15)))
        self.assertEqual(self.c.raw_pos, [2047] * 15)
        self.assertEqual(self.c.status()['encoder_center'], 2047)
        self.c.bridge.notify.assert_not_called()

    def test_web_roller_switch_retires_queued_voice_commands_without_disarming(self):
        self.make_motion(enabled=True)
        self.access.start_action(kind='stand', session=101)
        self.access.start_action(kind='move', duration=2., twist=[.2, 0, 0], session=101)
        result = self.access.web_roller(True)
        self.assertTrue(result['enabled'])
        self.assertEqual(self.c.policy.file, 'xgoduck_roller.onnx')
        self.assertEqual(self.c.input_source, 'web')
        self.assertEqual(self.c.mode, 'policy')
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.assertFalse(self.access.pending)
        self.assertEqual(self.access.action['state'], 'cancelled')

    def test_web_voice_and_gamepad_use_master_walking_bounds(self):
        self.make_motion(enabled=True)
        for source in ('web', 'voice', 'gamepad'):
            self.c.input_source = source
            for vx in (-.2, .2):
                self.c.command(twist=[vx, 0., 0.], source=source)
                self.assertEqual(self.c.twist[0], vx)
            for vx in (-.201, .201):
                with self.assertRaisesRegex(ValueError, 'walking vx'):
                    self.c.command(twist=[vx, 0., 0.], source=source)
        self.c.set_roller_mode(True)
        for vx in (-.4, .4):
            self.c.command(twist=[vx, 0., 0.], source='gamepad')
            self.assertEqual(self.c.twist[0], vx)

    def test_real_sitstand_policy_returns_to_walking_after_stand(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.step()
        self.access.web_sitstand('sit')
        self.finish_preparation()
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_sitstand.onnx')
        self.assertEqual(self.c.sitstand_phase, 'sit')
        self.access.web_sitstand('stand')
        policy = self.c.sitstand_policy
        with patch.object(policy, 'infer', wraps=policy.infer) as infer, \
                patch.object(policy, 'action_to_deg', wraps=policy.action_to_deg) as target, \
                patch.object(policy, 'reset_action_filter', wraps=policy.reset_action_filter) as reset:
            self.finish_preparation()
            self.assertEqual(infer.call_args.kwargs, {'action_alphas': controller.SITSTAND_STAND_ALPHAS})
            self.assertEqual(target.call_args.kwargs, {'action_scale': controller.SITSTAND_STAND_ACTION_SCALE})
            reset.assert_not_called()
        deadline = self.c.sitstand_until
        self.assertAlmostEqual(deadline - self.now, 1.2)
        # Must NOT hand off before SITSTAND_STAND_MIN_S (0.55s) even when upright & calm
        for _ in range(10):
            self.now += .02
            self.feedback()
            self.c.step()
        self.assertEqual(self.c.sitstand_phase, 'stand')
        # Crash [24] regression: knees < 32 deg (Lkn=+8, Rkn=-7) MUST NOT hand off while ankles are flexed (+39/-49)
        self.now = deadline + .02
        bad_angles = list(controller.DEFAULT_DEG)
        bad_angles[controller.SITSTAND_KNEE_INDICES[0]] = 8.0
        bad_angles[controller.SITSTAND_KNEE_INDICES[1]] = -7.0
        bad_angles[controller.ROULADE_ANKLE_INDICES[0]] = 39.0
        bad_angles[controller.ROULADE_ANKLE_INDICES[1]] = -49.0
        for _ in range(12):
            self.now += .02
            self.feedback(angles=bad_angles)
            self.c.step()
        self.assertEqual(self.c.sitstand_phase, 'stand')
        # Once upright & calm at HOME for SITSTAND_SETTLE_FRAMES (8), hand off cleanly to walk
        for i in range(controller.SITSTAND_SETTLE_FRAMES):
            self.now += .02
            self.feedback(angles=list(controller.DEFAULT_DEG))
            self.c.step()
            if i < controller.SITSTAND_SETTLE_FRAMES - 1:
                self.assertEqual(self.c.sitstand_phase, 'stand')
        self.assertEqual(self.c.sitstand_phase, 'idle')
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')

    def test_fall_debounce_uses_separate_pitch_and_roll_thresholds(self):
        upright = [0.0, 0.0, -1.0]
        for axis, threshold in ((0, 55.0), (1, 35.0)):
            for sign in (-1, 1):
                with self.subTest(axis=axis, sign=sign):
                    recovery = controller.Recovery()
                    gravity = upright.copy()
                    gravity[axis] = sign * math.tan(math.radians(threshold - 1))
                    for frame in range(8):
                        self.assertFalse(recovery.update(gravity, frame * .02))
                    gravity[axis] = sign * math.tan(math.radians(threshold + 1))
                    for frame in range(7):
                        self.assertFalse(recovery.update(gravity, frame * .02))
                    self.assertFalse(recovery.update(gravity, .14, valid=False))
                    for frame in range(7):
                        self.assertFalse(recovery.update(gravity, .16 + frame * .02))
                    self.assertTrue(recovery.update(gravity, .30))
                    self.assertEqual(recovery.phase, 'getup')
                    for frame in range(49):
                        self.assertFalse(recovery.update(upright, .32 + frame * .02))
                    self.assertTrue(recovery.update(upright, 1.30))
                    self.assertEqual(recovery.phase, 'walk')

    def test_sitstand_fall_runs_getup_model_on_detection_frame(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.step()
        self.access.web_sitstand('sit')
        self.finish_preparation()
        self.assertEqual(self.c.sitstand_phase, 'sit')
        policy = self.c.getup_policy
        with patch.object(policy, 'infer', wraps=policy.infer) as infer:
            for frame in range(8):
                self.now += .02
                self.feedback()
                self.c.filtered['grav'] = [0.0, -math.sin(math.radians(36)), -math.cos(math.radians(36))]
                self.c.step()
                if frame < 7:
                    infer.assert_not_called()
            infer.assert_called_once()
        self.assertEqual(self.c.sitstand_phase, 'idle')
        self.assertEqual(self.c.recovery.phase, 'getup')
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_getup.onnx')

    def test_heading_hold_reaches_both_walking_policies(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        for skating, kp in ((False, 1.5), (True, 1.0)):
            with self.subTest(skating=skating):
                self.c.set_roller_mode(skating)
                self.now += .02
                self.feedback()
                self.assertTrue(self.c.heading.status()['initialized'])
                head = [.1, .2, 0., 0.]
                self.c.command(twist=[.1, 0., 0.], head=head)
                self.c.heading.yaw += math.radians(10.)
                with patch.object(self.c.policy, 'infer', wraps=self.c.policy.infer) as infer:
                    self.c.step()
                    twist, pose = infer.call_args.args[-2:]
                    self.assertAlmostEqual(twist[2], -kp * math.radians(10.))
                    self.assertEqual(pose, [0.] * 4 if skating else head)
                    self.c.command(twist=[.1, 0., .2])
                    self.c.step()
                    self.assertEqual(infer.call_args.args[-2][2], .2)
                    self.assertFalse(self.c.heading.status()['active'])

    def test_real_kick_policies_suppress_travel_and_return_to_walking(self):
        for profile in ('duck', 'bd'):
            with self.subTest(profile=profile), patch.object(controller, 'load_robot_profile', return_value=profile):
                self.check_kick_policies(profile)

    def check_kick_policies(self, profile):
        prefix = 'bd_models/' if profile == 'bd' else ''
        self.make_motion(enabled=True, synchronized_clock=True)
        self.assertEqual(self.c.robot_profile, profile)
        self.c.set_mode('policy')
        self.c.step()
        for side in ('left', 'right'):
            name = f'xgoduck_ballkick_{side}.onnx'
            if profile == 'bd':
                self.assertEqual(hashlib.sha256((ROOT / 'python' / prefix / name).read_bytes()).digest(),
                                 hashlib.sha256((ROOT / 'python' / name).read_bytes()).digest())
            self.access.web_action('kick', side)
            self.finish_preparation()
            self.c.command(twist=[.2, 0., 0.])
            self.assertEqual(self.c.twist, [0., 0., 0.])
            self.c.step()
            self.assertEqual(self.c.status()['active_model'], prefix + name)
            kick = self.c.status()[side + '_kick']
            self.assertEqual(kick['seconds'], .6)
            self.assertEqual((kick['action_alpha'], kick['action_alpha_head'], kick['action_scale']),
                             (0.2, 0.2, 1.0))
            self.now += .59
            self.feedback()
            self.c.step()
            self.assertEqual(self.c.status()['active_model'], prefix + name)
            self.now += .02
            self.feedback()
            self.c.step()
            self.assertEqual(self.c.status()['active_model'], prefix + 'xgoduck_walk.onnx')

    def test_web_sit_can_follow_voice_motion_without_a_mode_change(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        for _ in range(23):
            self.now += .05
            self.feedback()
            self.c.step()
            self.access.heartbeat(101)
            self.access.tick()
        self.access.start_action(kind='move', twist=[.1, 0., 0.], session=101)
        self.access.web_sitstand('sit')
        self.assertEqual(self.c.twist, [0., 0., 0.])
        self.assertEqual(self.c.input_source, 'web')
        self.assertEqual(self.access.action['state'], 'cancelled')
        self.finish_preparation()
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_sitstand.onnx')

    def finish_preparation(self):
        self.c._keep_warm_idle()
        self.now += controller.ACTION_PREPARE_S + .01
        self.feedback()
        self.c.step()

    def test_voice_kick_runs_full_window_after_preparation(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        for _ in range(23):
            self.now += .05
            self.feedback()
            self.c.step()
            self.access.heartbeat(101)
            self.access.tick()
        self.access.start_action(kind='left_kick', session=101)
        self.access.tick()
        self.assertTrue(self.c.status()['action_preparation']['active'])
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')
        self.finish_preparation()
        self.access.tick()
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_ballkick_left.onnx')
        self.now += .25
        self.feedback()
        self.c.step()
        self.access.heartbeat(101)
        self.access.tick()
        self.assertEqual(self.access.action['state'], 'running')
        self.now += controller.KICK_S - .24
        self.feedback()
        self.c.step()
        self.access.tick()
        self.assertEqual(self.access.action['state'], 'completed')
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')

    def test_lease_status_matches_full_status_and_default_deg_cache_tracks_home(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.step()
        for mask in (wire.ALL_MASK, wire.ALL_MASK & ~(1 << 2)):
            self.feedback(enabled=True, mask=mask)
            full = self.c.status()
            light = self.c.lease_status()
            for key, value in light.items():
                if key in ('servo_ids', 'motion_servo_ids', 'missing_joint_ids'):
                    self.assertEqual(list(value), full[key], key)
                elif key in ('action_preparation', 'pick', 'roulade', 'sitstand', 'left_kick', 'right_kick'):
                    for subkey, subval in value.items():
                        self.assertEqual(subval, full[key][subkey], f'{key}.{subkey}')
                else:
                    self.assertEqual(value, full[key], key)
        deg1 = self.c.policy.default_deg
        deg1[0] += 99.0
        self.assertNotEqual(self.c.policy.default_deg[0], deg1[0])
        orig = float(self.c.policy.home_deg[0])
        try:
            self.c.policy.home_deg[0] = orig + 5.0
            self.assertAlmostEqual(self.c.policy.default_deg[0], orig + 5.0, places=4)
        finally:
            self.c.policy.home_deg[0] = orig

    def test_roulade_closed_loop_early_handoff_and_rise_extension(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c.set_mode('policy')
        self.c.step()

        # 1) Early completion + native V12 phase command (`twist[0]`) and dual-stage settle alpha ramp:
        #    During flip (<300°): twist[0]==0.0, alpha==ROULADE_ALPHA (0.18).
        #    Once inverted & accum>=300° & grav_z<-0.55: twist[0] latches 1.0 sticky, alpha ramps 0.18->0.38 over 0.20s.
        self.c.start_roulade()
        self.finish_preparation()
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_roulade.onnx')
        roul_calls = []
        orig_roul = self.c.roulade_policy.infer

        def spy_roul_infer(*a, **kw):
            roul_calls.append((list(a[4]), kw.get('action_alphas')))
            return orig_roul(*a, **kw)

        wy_roll = math.radians(335.0) / 1.24
        with patch.object(self.c.roulade_policy, 'infer', side_effect=spy_roul_infer):
            for k in range(62):
                self.now += .02
                self.feedback()
                theta = math.radians(335.0) * ((k + 1) / 62.0)
                self.c.filtered['grav'] = [math.sin(theta), 0.0, -math.cos(theta)]
                self.c.filtered['gyro_rad'] = [0.0, wy_roll, 0.0]
                self.c.step()
            self.assertTrue(self.c.status()['roulade']['active'])
            # Flip start must have twist[0]==0.0 and ROULADE_ALPHA; end of roll (>300° & gz<-0.55) must have latched twist[0]==1.0
            self.assertEqual(roul_calls[0][0][0], 0.0)
            self.assertEqual(roul_calls[0][1], (controller.ROULADE_ALPHA, controller.ROULADE_ALPHA))
            self.assertEqual(roul_calls[-1][0][0], 1.0)
            self.assertGreater(roul_calls[-1][1][0], controller.ROULADE_ALPHA)
            # High body pitch rate (-2.1 rad/s > 1.2 rad/s) & backward bounce (-18°) must keep twist[0]==1.0 sticky & ramp alpha->0.38!
            for _ in range(12):
                self.now += .02
                self.feedback()
                self.c.filtered['grav'] = [math.sin(math.radians(-18.0)), 0.0, -math.cos(math.radians(-18.0))]
                self.c.filtered['gyro_rad'] = [0.0, -2.1, 0.0]
                self.c.step()
                self.assertTrue(self.c.status()['roulade']['active'])
            self.assertEqual(roul_calls[-1][0][0], 1.0)
            self.assertAlmostEqual(roul_calls[-1][1][0], controller.ROULADE_STAND_ALPHA, places=4)
        # Calm upright hold for ROULADE_SETTLE_FRAMES -> hands off on final frame with clean walk filter reset!
        seeded_seen = []
        orig_infer = self.c.walk_policy.infer

        def spy_walk_infer(*a, **kw):
            seeded_seen.append(self.c.walk_policy._act_filt.copy())
            return orig_infer(*a, **kw)

        with patch.object(self.c.walk_policy, 'infer', side_effect=spy_walk_infer):
            for f in range(controller.ROULADE_SETTLE_FRAMES):
                self.now += .02
                self.feedback()
                self.c.filtered['grav'] = [0.0, 0.0, -1.0]
                self.c.filtered['gyro_rad'] = [0.0, 0.3, 0.0]
                self.c.step()
                if f < controller.ROULADE_SETTLE_FRAMES - 1:
                    self.assertTrue(self.c.status()['roulade']['active'])
        self.assertFalse(self.c.status()['roulade']['active'])
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')
        self.assertEqual(len(seeded_seen), 1)
        self.assertTrue((abs(seeded_seen[0]) < 1e-6).all())

        # 2) Slow rise extension + race-condition regression test:
        #    When now is 5 ms before ROULADE_S (2.0s) and ONNX inference takes 8 ms (pushing post-infer clock past 2.0s),
        #    the proactive extension (now >= roulade_until - 2*dt) prevents post-inference abort and finishes cleanly!
        self.c.start_roulade()
        self.finish_preparation()
        wy_slow = math.radians(275.0) / 1.98
        for k in range(99):
            self.now += .02
            self.feedback()
            theta = math.radians(275.0) * ((k + 1) / 99.0)
            self.c.filtered['grav'] = [math.sin(theta), 0.0, -math.cos(theta)]
            self.c.filtered['gyro_rad'] = [0.0, wy_slow, 0.0]
            self.c.step()
        # Simulate 5 ms before 2.00s boundary + 8 ms ONNX inference latency
        self.now += .015
        self.feedback()
        self.c.filtered['grav'] = [math.sin(math.radians(295.0)), 0.0, -math.cos(math.radians(295.0))]
        self.c.filtered['gyro_rad'] = [0.0, 3.0, 0.0]
        orig_roul_infer = self.c.roulade_policy.infer

        def slow_roul_infer(*a, **kw):
            self.now += .008
            return orig_roul_infer(*a, **kw)

        with patch.object(self.c.roulade_policy, 'infer', side_effect=slow_roul_infer):
            self.c.step()
        self.assertTrue(self.c.status()['roulade']['active'])
        # Finish rising past 310° + hold calm upright for ROULADE_SETTLE_FRAMES (< 2.80s) -> completes cleanly!
        for k in range(6):
            self.now += .02
            self.feedback()
            theta = math.radians(305.0 + k * 8.0)
            self.c.filtered['grav'] = [math.sin(theta), 0.0, -math.cos(theta)]
            self.c.filtered['gyro_rad'] = [0.0, 8.0, 0.0]
            self.c.step()
        for _ in range(controller.ROULADE_SETTLE_FRAMES):
            self.now += .02
            self.feedback()
            self.c.filtered['grav'] = [0.0, 0.0, -1.0]
            self.c.filtered['gyro_rad'] = [0.0, 0.3, 0.0]
            self.c.step()
        self.assertFalse(self.c.status()['roulade']['active'])
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')

        # 3) Posture, symmetry, ankle flatness, and ankle velocity guards:
        self.c.start_roulade()
        self.finish_preparation()
        wy_roll = math.radians(335.0) / 1.24
        for k in range(62):
            self.now += .02
            self.feedback()
            theta = math.radians(335.0) * ((k + 1) / 62.0)
            self.c.filtered['grav'] = [math.sin(theta), 0.0, -math.cos(theta)]
            self.c.filtered['gyro_rad'] = [0.0, wy_roll, 0.0]
            self.c.step()
        lhp_i, rhp_i = controller.ROULADE_HIP_PITCH_INDICES
        lak_i, rak_i = controller.ROULADE_ANKLE_INDICES
        # Asymmetric hips (Lhp=-40°, Rhp=+14° -> |Lhp+Rhp|=26° > 14°) must NOT hand off
        for _ in range(controller.ROULADE_SETTLE_FRAMES):
            self.now += .02
            self.feedback()
            self.c.filtered['grav'] = [0.0, 0.0, -1.0]
            self.c.filtered['gyro_rad'] = [0.0, 0.2, 0.0]
            angles = list(self.c.filtered['angles_deg'])
            angles[lhp_i], angles[rhp_i] = -40.0, 14.0
            self.c.filtered['angles_deg'] = angles
            self.c.step()
            self.assertTrue(self.c.status()['roulade']['active'])
        # Cocked heels (Lak=+70°, Rak=-72°) must NOT hand off
        for _ in range(controller.ROULADE_SETTLE_FRAMES):
            self.now += .02
            self.feedback()
            self.c.filtered['grav'] = [0.0, 0.0, -1.0]
            self.c.filtered['gyro_rad'] = [0.0, 0.2, 0.0]
            angles = list(self.c.filtered['angles_deg'])
            angles[lhp_i], angles[rhp_i] = -24.0, 22.0
            angles[lak_i], angles[rak_i] = 70.0, -72.0
            self.c.filtered['angles_deg'] = angles
            self.c.step()
            self.assertTrue(self.c.status()['roulade']['active'])
        # Flat ankles whipping past HOME at -450 deg/s (> 120 deg/s) must NOT hand off
        for _ in range(controller.ROULADE_SETTLE_FRAMES):
            self.now += .02
            self.feedback()
            self.c.filtered['grav'] = [0.0, 0.0, -1.0]
            self.c.filtered['gyro_rad'] = [0.0, 0.2, 0.0]
            angles = list(self.c.filtered['angles_deg'])
            angles[lhp_i], angles[rhp_i] = -24.0, 22.0
            angles[lak_i], angles[rak_i] = 24.0, -24.0
            self.c.filtered['angles_deg'] = angles
            vels = list(self.c.filtered['vels_deg'])
            vels[lak_i], vels[rak_i] = -450.0, 450.0
            self.c.filtered['vels_deg'] = vels
            self.c.step()
            self.assertTrue(self.c.status()['roulade']['active'])
        # Once hips, ankles, and joint velocities are all calm for ROULADE_SETTLE_FRAMES, hands off on final frame
        for f in range(controller.ROULADE_SETTLE_FRAMES):
            self.now += .02
            self.feedback()
            self.c.filtered['grav'] = [0.0, 0.0, -1.0]
            self.c.filtered['gyro_rad'] = [0.0, 0.2, 0.0]
            angles = list(self.c.filtered['angles_deg'])
            angles[lhp_i], angles[rhp_i] = -24.0, 22.0
            angles[lak_i], angles[rak_i] = 24.0, -24.0
            self.c.filtered['angles_deg'] = angles
            vels = list(self.c.filtered['vels_deg'])
            vels[lak_i], vels[rak_i] = -25.0, 25.0
            self.c.filtered['vels_deg'] = vels
            self.c.step()
            if f < controller.ROULADE_SETTLE_FRAMES - 1:
                self.assertTrue(self.c.status()['roulade']['active'])
        self.assertFalse(self.c.status()['roulade']['active'])
        self.assertEqual(self.c.status()['active_model'], 'xgoduck_walk.onnx')

    def test_command_acc_x_bias_ignores_pure_turn_and_slews_smoothly_on_vx(self):
        self.make_motion(enabled=True, synchronized_clock=True)
        self.c._imu_record = {'acc_offset_ms2': [0.0, 0.0, 0.0], 'gyro_zero_dps': [0.0, 0.0, 0.0]}
        self.c.set_mode('policy')
        self.now += .01
        self.feedback()

        # Pure in-place turning must NOT inject a fake pitch bias or step shock on release.
        for wz in (1.0, -1.0, 0.02, 0.0):
            self.c.command(twist=[0.0, 0.0, wz])
            for _ in range(10):
                self.now += .01
                self.feedback()
                self.assertEqual(self.c.filter.command_acc_x_bias_ms2, 0.0)

        # Full forward vx ramps smoothly to +COMMAND_ACC_X_BIAS_MS2 without a single-frame step jump.
        self.c.command(twist=[controller.COMMAND_ACC_X_BIAS_VX_FULL, 0.0, 0.0])
        self.now += .01
        self.feedback()
        first = self.c.filter.command_acc_x_bias_ms2
        self.assertAlmostEqual(first, controller.COMMAND_ACC_X_BIAS_RATE_MS3 * 0.01, places=5)
        self.assertLess(first, controller.COMMAND_ACC_X_BIAS_MS2)
        for _ in range(60):
            self.now += .01
            self.feedback()
        self.assertAlmostEqual(self.c.filter.command_acc_x_bias_ms2, controller.COMMAND_ACC_X_BIAS_MS2, places=5)

        # Instant release from full forward glides down at <= COMMAND_ACC_X_BIAS_RATE_MS3 instead of jumping.
        self.c.command(twist=[0.0, 0.0, 0.0])
        self.now += .01
        self.feedback()
        self.assertAlmostEqual(
            self.c.filter.command_acc_x_bias_ms2,
            controller.COMMAND_ACC_X_BIAS_MS2 - controller.COMMAND_ACC_X_BIAS_RATE_MS3 * 0.01,
            places=5,
        )
        for _ in range(60):
            self.now += .01
            self.feedback()
        self.assertEqual(self.c.filter.command_acc_x_bias_ms2, 0.0)

        # Entering hold/non-walk resets temporary trim immediately.
        self.c.command(twist=[-controller.COMMAND_ACC_X_BIAS_VX_FULL, 0.0, 0.0])
        for _ in range(20):
            self.now += .01
            self.feedback()
        self.assertLess(self.c.filter.command_acc_x_bias_ms2, 0.0)
        self.c.set_mode('hold')
        self.now += .01
        self.feedback()
        self.assertEqual(self.c.filter.command_acc_x_bias_ms2, 0.0)


class HardwareCenterMigrationTest(unittest.TestCase):
    def test_migration_keeps_hardware_center_angle_origin_and_never_overwrites(self):
        spec = importlib.util.spec_from_file_location('center_migration', ROOT / 'tools/migrate-hardware-centers.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'data/zero_pos.json'
            result = module.migrate(target)
            self.assertEqual(result['zero_pos'], [2047]*15)
            self.assertEqual(result['ids'], list(controller.MOTOR_IDS))
            before = target.read_bytes()
            with self.assertRaises(FileExistsError):
                module.migrate(target)
            self.assertEqual(target.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
