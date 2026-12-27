"""Tests for robot appearance profile (XGO-Duck / XGO-BD) and backend 180° camera flip."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
sys.path.insert(0, str(ROOT / 'tools/device-test'))
sys.path.insert(0, str(ROOT / 'python/vendor/luwu_os'))
sys.path.insert(0, str(ROOT / 'python/vendor/luwu_os/apps/voice_chat'))

import robot_profile
from voice_config import VoiceConfig
from motion_calibration import AppController
from forward_avoidance import ForwardAvoidance, GuardedWalkingPolicy
import voice_media


def make_asymmetric_jpeg() -> bytes:
    """Create a 64x48 JPEG with bright red top-left and bright blue bottom-right."""
    img = Image.new('RGB', (64, 48), (20, 20, 20))
    for y in range(24):
        for x in range(32):
            img.putpixel((x, y), (240, 20, 20))
    for y in range(24, 48):
        for x in range(32, 64):
            img.putpixel((x, y), (20, 40, 240))
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=95)
    return buf.getvalue()


class RobotProfileUnitTest(unittest.TestCase):
    def test_bd_models_folder_contains_full_onnx_set(self):
        bd_dir = robot_profile.profile_model_dir('bd')
        self.assertEqual(bd_dir, ROOT / 'python/bd_models')
        expected = [
            'xgoduck_walk.onnx',
            'xgoduck_roller.onnx',
            'xgoduck_getup.onnx',
            'xgoduck_roller_getup.onnx',
            'xgoduck_pick.onnx',
            'xgoduck_roulade.onnx',
            'xgoduck_sitstand.onnx',
            'xgoduck_ballkick_left.onnx',
            'xgoduck_ballkick_right.onnx',
        ]
        for name in expected:
            self.assertTrue((bd_dir / name).is_file(), f'missing {name} in bd_models/')

    def test_persistence_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'robot_profile.json'
            self.assertEqual(robot_profile.load_robot_profile(path), 'duck')
            robot_profile.save_robot_profile('bd', path)
            self.assertEqual(robot_profile.load_robot_profile(path), 'bd')
            self.assertEqual(robot_profile.profile_info('bd')['name'], 'XGO-BD')
            self.assertTrue(robot_profile.profile_info('bd')['default_camera_flip'])
            self.assertFalse(robot_profile.profile_info('duck')['default_camera_flip'])
            with self.assertRaises(ValueError):
                robot_profile.save_robot_profile('invalid', path)

    def test_voice_config_camera_flip_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = VoiceConfig(Path(tmp) / 'voice_config.json')
            self.assertIsNone(cfg.get()['camera_flip'])
            cfg.update({'camera_flip': True})
            self.assertIs(cfg.get()['camera_flip'], True)
            cfg.update({'camera_flip': False})
            self.assertIs(cfg.get()['camera_flip'], False)
            cfg.update({'camera_flip': None})
            self.assertIsNone(cfg.get()['camera_flip'])
            for bad in ('true', 1, 0, []):
                with self.assertRaises(ValueError):
                    cfg.update({'camera_flip': bad})


class ControllerProfileSwitchTest(unittest.TestCase):
    def test_hot_switch_loads_bd_models_disarms_and_keeps_avoidance_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Mock()
            ctrl = AppController(bridge, data_dir=tmp)
            guard = ForwardAvoidance(Mock(), settings={'enabled': False})
            ctrl.attach_forward_avoidance(guard)

            self.assertEqual(ctrl.robot_profile, 'duck')
            self.assertEqual(ctrl.walk_policy.file, 'xgoduck_walk.onnx')
            self.assertEqual(ctrl.getup_policy.file, 'xgoduck_getup.onnx')
            self.assertEqual(ctrl.sitstand_policy.file, 'xgoduck_sitstand.onnx')
            self.assertEqual(ctrl.status()['robot_profile']['name'], 'XGO-Duck')

            # Simulate armed standing state before switching.
            ctrl.mode = 'policy'
            result = ctrl.set_robot_profile('bd')
            self.assertTrue(result['changed'])
            self.assertTrue(result['disarmed'])
            self.assertEqual(result['id'], 'bd')
            self.assertEqual(result['name'], 'XGO-BD')
            self.assertTrue(result['default_camera_flip'])
            self.assertEqual(ctrl.mode, 'off')
            self.assertEqual(ctrl.walk_policy.file, 'bd_models/xgoduck_walk.onnx')
            self.assertEqual(ctrl.getup_policy.file, 'bd_models/xgoduck_getup.onnx')
            self.assertEqual(ctrl.sitstand_policy.file, 'bd_models/xgoduck_sitstand.onnx')
            self.assertEqual(ctrl.roller_policy.file, 'bd_models/xgoduck_roller.onnx')
            self.assertIsInstance(ctrl.walk_policy, GuardedWalkingPolicy)
            self.assertIsInstance(ctrl.roller_policy, GuardedWalkingPolicy)
            self.assertEqual(ctrl.status()['robot_profile']['id'], 'bd')
            self.assertEqual(ctrl.status()['robot_profile']['name'], 'XGO-BD')

            # Persisted across controller restart.
            ctrl2 = AppController(bridge, data_dir=tmp)
            self.assertEqual(ctrl2.robot_profile, 'bd')
            self.assertEqual(ctrl2.walk_policy.file, 'bd_models/xgoduck_walk.onnx')
            self.assertEqual(ctrl2.getup_policy.file, 'bd_models/xgoduck_getup.onnx')

            # Reject switch while in exclusive calibrate mode.
            ctrl.mode = 'calibrate'
            with self.assertRaisesRegex(ValueError, 'calibrate'):
                ctrl.set_robot_profile('duck')

            # Switch back cleanly once exited.
            ctrl.mode = 'shadow'
            back = ctrl.set_robot_profile('duck')
            self.assertTrue(back['changed'])
            self.assertFalse(back['disarmed'])
            self.assertEqual(ctrl.walk_policy.file, 'xgoduck_walk.onnx')


class BackendCameraFlipTest(unittest.TestCase):
    def test_bench_and_usb_vision_rotate_180_in_lockstep(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = VoiceConfig(Path(tmp) / 'voice_config.json')
            gate = Mock()
            volume = Mock()
            bench = voice_media.MediaBench(cfg, volume, gate)
            try:
                raw = make_asymmetric_jpeg()
                fake_proc = Mock()
                fake_proc.poll.return_value = None
                bench.camera = fake_proc
                bench.jpeg = raw
                bench.frames = 1

                # Default profile duck -> not flipped
                with patch.object(voice_media, 'load_robot_profile', return_value='duck'):
                    self.assertFalse(bench.camera_flipped())
                    snap, _, ok = bench.next_frame(preview=False)
                    self.assertTrue(ok)
                    img_normal = Image.open(io.BytesIO(snap))
                    r, g, b = img_normal.getpixel((8, 8))
                    self.assertGreater(r, 180)
                    self.assertLess(b, 80)

                # When profile is bd and camera_flip is unset (None) -> defaults to flipped
                with patch.object(voice_media, 'load_robot_profile', return_value='bd'):
                    self.assertTrue(bench.camera_flipped())
                    prev, _, ok = bench.next_frame(preview=True)
                    self.assertTrue(ok)
                    img_prev = Image.open(io.BytesIO(prev))
                    r, g, b = img_prev.getpixel((8, 8))
                    # Bottom-right blue rotated 180° into top-left
                    self.assertGreater(b, 180)
                    self.assertLess(r, 80)

                # Explicit manual toggle persists and bumps frame counter
                before_frames = bench.frames
                bench.set_camera_flip(True)
                self.assertIs(cfg.get()['camera_flip'], True)
                self.assertEqual(bench.frames, before_frames + 1)

                # Snapshot (preview=False) is rotated 180°
                snap_flipped, _, ok = bench.next_frame(preview=False)
                self.assertTrue(ok)
                img_snap = Image.open(io.BytesIO(snap_flipped))
                r, g, b = img_snap.getpixel((8, 8))
                self.assertGreater(b, 180)
                self.assertLess(r, 80)

                # AI USBVision.capture() receives rotated JPEG + rotated PIL image
                import threading
                def push_frame():
                    with bench.frame_ready:
                        bench.frames += 1
                        bench.frame_ready.notify_all()
                def fake_start():
                    threading.Timer(0.02, push_frame).start()
                with patch.object(bench, 'camera_start', side_effect=fake_start):
                    USBVision = voice_media.vision_type()
                    vision = USBVision('aa:bb:cc', 'client-1', bench)
                    ai_jpeg, ai_img = vision.capture()
                    r1, g1, b1 = ai_img.getpixel((8, 8))
                    self.assertGreater(b1, 180)
                    self.assertLess(r1, 80)
                    r2, g2, b2 = Image.open(io.BytesIO(ai_jpeg)).getpixel((8, 8))
                    self.assertGreater(b2, 180)
                    self.assertLess(r2, 80)

                # Manual toggle back to False restores upright image immediately
                bench.set_camera_flip(False)
                self.assertIs(cfg.get()['camera_flip'], False)
                snap_back, _, ok = bench.next_frame(preview=False)
                self.assertTrue(ok)
                r, g, b = Image.open(io.BytesIO(snap_back)).getpixel((8, 8))
                self.assertGreater(r, 180)
                self.assertLess(b, 80)
            finally:
                bench.camera = None
                bench.close()


if __name__ == '__main__':
    unittest.main()
