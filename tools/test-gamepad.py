"""Pure input mapping + control handoff/disconnect tests; no motors needed."""
import ast
import json
import tempfile
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'python'), str(ROOT/'tools/gamepad')]
from input_reader import (
    normalize, is_gamepad, gamepad_layout, read_gamepad_state, trigger_pressed,
    SDLBackend, read_sdl_controller_state, read_sdl_joystick_state,
    SDL_CONTROLLERAXISMOTION, SDL_CONTROLLERBUTTONDOWN, SDL_CONTROLLERBUTTONUP,
    SDL_CONTROLLERDEVICEREMOVED, SDL_JOYAXISMOTION, SDL_JOYBUTTONDOWN, SDL_JOYHATMOTION,
    SDL_HAT_UP, SDL_HAT_RIGHT, _SDLEvent,
)
from bluez_config import update_main_conf_text, apply_bluez_config
from types import SimpleNamespace
from duck_sound import KINDS
# Avoid FastAPI/httpx dependencies for local tests; exercise actual control code.
source = ast.parse((ROOT/'python/gamepad.py').read_text())
nodes = [n for n in source.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in ('motion_from_input','GamepadControl')]
nodes += [n for n in source.body if isinstance(n, ast.Assign)]
ns = dict(time=time, threading=threading, json=json, Path=Path, KINDS=KINDS)
exec(compile(ast.Module(body=nodes, type_ignores=[]), 'gamepad.py', 'exec'), ns)
GamepadControl, motion = ns['GamepadControl'], ns['motion_from_input']


class GamepadTest(unittest.TestCase):
    def setUp(self):
        self.c = Mock(lock=threading.RLock(), mode='off', input_source='gamepad')
        self.c.battery_phase, self.c.generation = 'normal', 0
        self.c.fault_hold = False
        self.c.bridge_recovery = None
        self.c._motion_needs_neutral = set()
        self.c.roller_mode = False
        self.c._imu_job = {'active': False}
        self.c.sitstand_phase, self.c.kick_until = 'idle', 0.
        self.g = GamepadControl.__new__(GamepadControl)
        self.g.controller = self.c
        self.g.wait_for_neutral = False
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.g.bindings_path = Path(self.temp.name)/'bindings.json'
        self.g.bindings = dict(ns['DEFAULT_BINDINGS'])
        self.g.learning = None
        self.g.binding_message = ''
        self.g.enabled, self.g.identity, self.g.buttons, self.g.error = True, 'pad1', {}, ''
        self.g.play_sound = Mock()
        self.g.sound_error = ''
        self.g._sound_worker = None
        self.data = dict(connected=True, stamp=time.monotonic(), id='pad1',
            axes=dict(lx=0, ly=-1, rx=.5, ry=0), buttons=dict(lb=False))

    def test_web_cannot_overwrite_gamepad_commands(self):
        source = ast.parse((ROOT/'python/controller.py').read_text())
        cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == 'Controller')
        functions = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in ('command', '_roller_command_locked')]
        import math
        ns = dict(math=math, time=time, EXCLUSIVE_MODES=('calibrate','servo_debug'))
        exec(compile(ast.Module(body=functions, type_ignores=[]), 'controller.py', 'exec'), ns)
        self.c._roller_pose = None
        self.c._roller_command_locked = ns['_roller_command_locked'].__get__(self.c)
        self.c.pick_active = False
        self.c.twist = [.2,0,0]
        result = ns['command'](self.c, twist=[0,0,0])
        self.assertIn('ignored',result)
        self.assertEqual(self.c.twist,[.2,0,0])
        ns['command'](self.c, twist=[.1,0,0], source='gamepad')
        self.assertEqual(self.c.twist,[.1,0,0])

    def test_deadzone_and_bounded_motion(self):
        self.assertEqual(normalize(0,-32768,32767),0)
        self.assertEqual(normalize(128,0,255),0)
        self.assertEqual(normalize(-999,-100,100),-1)
        self.assertEqual(normalize(999,-100,100),1)
        self.assertEqual(motion(self.data),[.2,0.,-.5])
        self.data['buttons']['lb']=False
        self.assertEqual(motion(self.data),[.2,0.,-.5])
        self.data['axes'] = dict(lx=0,ly=0,rx=0,ry=0)
        self.assertEqual(motion(self.data),[0.,0.,0.])

    def test_walking_and_roller_use_the_matching_master_ranges(self):
        self.data['axes'] = dict(lx=1, ly=1, rx=1, ry=0)
        self.assertEqual(motion(self.data), [-.2, -.3, -1.])
        self.assertEqual(motion(self.data, roller=True), [-.4, 0., -.45])
        self.data['axes']['ly'] = -1
        self.assertEqual(motion(self.data)[0], .2)
        self.assertEqual(motion(self.data, roller=True)[0], .4)

    def test_keyboard_and_partial_devices_rejected(self):
        self.assertFalse(is_gamepad({1:[30,31],3:[0,1]}))
        self.assertFalse(is_gamepad({1:[272,330],3:[0,1,3,4]}))
        self.assertFalse(is_gamepad({3:[0,1,2,3,4,5]}))
        self.assertTrue(is_gamepad({1:[304,305],3:[0,1,3,4]}))
        self.assertTrue(is_gamepad({1:[304,305],3:[0,1,2,5]}))
        self.assertTrue(is_gamepad({1:[288,289,290,291],3:[0,1,3,4,16,17]}))

    def test_arm_requires_new_button_press_without_lb(self):
        self.data['buttons']['start']=True
        self.g.consume(self.data)
        self.c.set_mode.assert_called_once_with('policy')
        self.c.set_mode.reset_mock()
        self.g.consume(self.data)
        self.c.set_mode.assert_not_called()
        self.assertEqual(self.c.command.call_args.kwargs['source'], 'gamepad')
        for actual, expected in zip(self.c.command.call_args.kwargs['twist'], [.0875, 0., -.21875]):
            self.assertAlmostEqual(actual, expected)

    def test_stop_wins_over_start(self):
        self.data['buttons'].update(east=True,start=True)
        self.g.consume(self.data)
        self.c.set_mode.assert_called_once_with('off')

    def test_disconnect_and_stale_snapshot_follow_retained_gamepad_off_behavior(self):
        for patch in ({'connected':False},{'stamp':time.monotonic()-1},{'id':'replacement'}):
            with self.subTest(patch=patch):
                self.g.enabled=True;self.c.set_mode.reset_mock();self.c.pause_motion.reset_mock()
                self.c.input_source = 'gamepad'
                self.g.consume(dict(self.data,**patch))
                self.assertFalse(self.g.enabled)
                self.c.set_mode.assert_called_once_with('off')
                self.c.pause_motion.assert_not_called()
                self.assertEqual(self.c.input_source,'web')

    def test_calibration_releases_source_without_changing_its_mode(self):
        self.c.mode='calibrate'
        self.g.consume(self.data)
        self.assertFalse(self.g.enabled)
        self.c.set_mode.assert_not_called()

    def test_enabling_requires_neutral_and_does_not_arm(self):
        self.g.client=Mock()
        self.g.client.get.return_value.json.return_value={'input':self.data}
        with self.assertRaisesRegex(ValueError,'Center'):
            self.g.enable(True)
        self.data['axes']={k:0 for k in self.data['axes']};self.data['buttons']={}
        self.c.mode, self.c.input_source = 'policy', 'voice'
        self.g.enable(True)
        self.assertTrue(self.g.enabled)
        self.assertEqual(self.c.input_source, 'voice')
        self.c.set_mode.assert_not_called()
        self.c.pause_motion.assert_not_called()

    def test_held_axes_wait_for_neutral_after_stop(self):
        self.g.wait_for_neutral = True
        self.g.consume(self.data)
        self.c.command.assert_not_called()
        self.g.consume(dict(self.data, axes={key: 0 for key in self.data['axes']}))
        self.assertFalse(self.g.wait_for_neutral)
        self.g.consume(self.data)
        self.c.command.assert_called_with(twist=[.05, 0., -.125], source='gamepad')

    def learn(self, action='pick'):
        self.g.enabled = False
        self.g.client = Mock()
        self.g.client.get.return_value.json.return_value = {'input': self.data}
        self.g.configure(dict(operation='learn', action=action))

    def test_learning_short_press_persists_without_motion(self):
        self.learn('sit')
        self.data['button_presses'] = {'west': 1}
        self.g.consume(self.data)
        self.assertIsNone(self.g.learning)
        self.assertEqual(self.g.bindings['sit'], 'west')
        self.assertEqual(json.loads(self.g.bindings_path.read_text())['sit'], 'west')
        self.c.set_sitstand.assert_not_called()
        self.c.set_mode.assert_not_called()
        self.c.command.assert_not_called()
        with unittest.mock.patch.object(threading.Thread, 'start'):
            loaded = GamepadControl(self.c, Mock(), self.g.bindings_path)
        self.assertEqual(loaded.bindings['sit'], 'west')

    def test_learning_waits_for_release_and_rejects_duplicate(self):
        self.data['buttons']['east'] = True
        self.learn()
        self.g.consume(self.data)
        self.assertIsNotNone(self.g.learning)
        self.data['buttons']['east'] = False
        self.g.consume(self.data)
        self.data['buttons']['east'] = True
        self.g.consume(self.data)
        self.assertIsNone(self.g.learning)
        self.assertIsNone(self.g.bindings['pick'])
        self.assertIn('already assigned', self.g.binding_message)

    def test_binding_timeout_disconnect_cancel_and_multiple(self):
        for patch in ({'connected':False}, {'id':'other'}, {'buttons':{'west':True,'north':True}}):
            self.learn()
            self.g.consume(dict(self.data, **patch))
            self.assertIsNone(self.g.learning)
            self.assertIsNone(self.g.bindings['pick'])
        self.learn()
        self.g.learning['until'] = time.monotonic()-1
        self.g.consume(self.data)
        self.assertIsNone(self.g.learning)
        self.learn()
        self.g.configure(dict(operation='cancel'))
        self.assertIsNone(self.g.learning)

    def test_binding_requires_disabled_and_keeps_stop(self):
        with self.assertRaisesRegex(ValueError, 'Disable'):
            self.g.configure(dict(operation='learn',action='pick'))
        self.g.enabled = False
        with self.assertRaisesRegex(ValueError, 'Torque off'):
            self.g.configure(dict(operation='clear',action='off'))
        self.learn()
        self.data['axes'] = dict(lx=0,ly=0,rx=0,ry=0)
        with self.assertRaisesRegex(ValueError, 'cancel'):
            self.g.enable(True)

    def test_custom_actions_and_stop_priority(self):
        self.g.bindings.update(pick='west',roulade='north',off='rb')
        self.data['buttons'] = {'west':True}
        self.g.consume(self.data)
        self.c.start_pick.assert_called_once()
        self.g.consume(self.data)
        self.c.start_pick.assert_called_once()
        self.data['buttons'] = {'north':True}
        self.g.consume(self.data)
        self.c.start_roulade.assert_called_once()
        self.data['buttons'] = {'rb':True,'start':True}
        self.g.consume(self.data)
        self.c.set_mode.assert_called_once_with('off')

    def test_legacy_file_keeps_custom_bindings_without_assigning_new_actions(self):
        saved = dict(walk='rb', hold=None, off='south', pick='west', roulade='north')
        self.g.bindings_path.write_text(json.dumps(saved))
        with unittest.mock.patch.object(threading.Thread, 'start'):
            loaded = GamepadControl(self.c, Mock(), self.g.bindings_path)
        expected = dict(saved, sit=None, roller=None, left_kick=None, right_kick=None) | dict.fromkeys(ns['SOUND_BINDINGS'])
        self.assertEqual(loaded.bindings, expected)
        self.assertEqual(loaded.binding_message, '')
        self.assertEqual(json.loads(self.g.bindings_path.read_text()), saved)

    def test_sit_then_walk_stands_from_the_seated_pose(self):
        self.g.bindings['sit'] = 'north'
        self.c.mode = 'policy'
        self.c.feedback = Mock(enabled=True)
        self.g.consume(dict(self.data, buttons={'north':True}))
        self.c.set_sitstand.assert_called_once_with('sit')
        self.c.sitstand_phase = 'sit'
        self.g.consume(dict(self.data, buttons={'start':True}))
        self.c.set_sitstand.assert_called_with('stand')
        self.c.set_mode.assert_not_called()

    def test_kick_sides_and_stop_priority(self):
        self.g.bindings.update(left_kick='left', right_kick='right')
        self.c.mode = 'policy'
        self.c.feedback = Mock(enabled=True)
        self.g.consume(dict(self.data, buttons={'left':True}))
        self.c.start_kick.assert_called_once_with('left')
        self.g.consume(dict(self.data, buttons={'right':True}))
        self.c.start_kick.assert_called_with('right')
        self.g.consume(dict(self.data, buttons={'left':True, 'east':True}))
        self.assertEqual(self.c.start_kick.call_count, 2)
        self.c.set_mode.assert_called_once_with('off')

    def test_rejected_sit_stays_visible_until_the_next_accepted_action(self):
        self.g.bindings['sit'] = 'north'
        self.c.feedback = Mock(enabled=False)
        self.g.consume(dict(self.data, buttons={'north':True}))
        self.c.set_sitstand.assert_not_called()
        self.g.consume(self.data)
        self.assertEqual(self.g.status()['error'], 'Stand Duck up before using this action.')
        self.g.consume(dict(self.data, buttons={'east':True}))
        self.assertEqual(self.g.status()['error'], '')

    def test_roller_toggles_once_per_press_and_waits_for_neutral(self):
        self.g.bindings['roller'] = 'lb'
        self.c.set_roller_mode.side_effect = lambda enabled: setattr(self.c, 'roller_mode', enabled)
        moving = dict(self.data, buttons={'lb':True})
        self.g.consume(moving)
        self.g.consume(moving)
        self.c.set_roller_mode.assert_called_once_with(True)
        self.c.command.assert_not_called()
        self.assertTrue(self.g.status()['roller_mode'])
        self.g.consume(dict(self.data, axes={axis:0 for axis in self.data['axes']}))
        self.g.consume(moving)
        self.c.set_roller_mode.assert_called_with(False)
        self.assertFalse(self.g.status()['roller_mode'])
        self.c.set_mode.assert_not_called()

    def test_duck_call_plays_once_and_does_not_block_motion_or_torque_off(self):
        self.g.bindings.update(duck_greet='up', duck_alarm='down')
        started = threading.Event()
        finish = threading.Event()

        def play(_kind):
            started.set()
            finish.wait(2)

        self.g.play_sound.side_effect = play
        greet = dict(self.data, buttons={'up': True})
        self.g.consume(greet)
        try:
            self.assertTrue(started.wait(1))
            self.g.consume(greet)
            self.g.consume(dict(self.data, buttons={'down': True}))
            self.g.play_sound.assert_called_once_with('greet')
            self.assertEqual(self.c.command.call_count, 3)
            self.c.set_mode.assert_not_called()
            self.assertTrue(self.g._sound_worker.is_alive())
            self.g.consume(dict(self.data, buttons={'east': True, 'up': True}))
            self.c.set_mode.assert_called_once_with('off')
        finally:
            finish.set()
            self.g._sound_worker.join(1)
        self.g.play_sound.assert_called_once_with('greet')

    def test_smoothing_ramps_to_target_and_snaps_small_tail_to_zero(self):
        for _ in range(40):
            self.g.consume(self.data)
        twist = self.c.command.call_args.kwargs['twist']
        self.assertAlmostEqual(twist[0], .2, places=3)
        self.assertAlmostEqual(twist[2], -.5, places=3)
        neutral = dict(self.data, axes=dict(lx=0, ly=0, rx=0, ry=0))
        for _ in range(15):
            self.g.consume(neutral)
        self.assertEqual(self.c.command.call_args.kwargs['twist'], [0., 0., 0.])

    def test_roller_release_glides_on_stick_release_even_while_duck_call_button_held(self):
        self.c.roller_mode = True
        self.g.bindings['duck_greet'] = 'up'
        self.c.command.return_value = {'roller_gliding': True}
        self.g.consume(self.data)
        self.assertEqual(self.c.command.call_args.kwargs['source'], 'gamepad')
        for actual, expected in zip(self.c.command.call_args.kwargs['twist'], [.1, 0., -.05625]):
            self.assertAlmostEqual(actual, expected)
        neutral_with_sound = dict(self.data, axes=dict(lx=0, ly=0, rx=0, ry=0), buttons={'up': True})
        self.g.consume(neutral_with_sound)
        self.c.command.assert_called_with(twist=[0., 0., 0.], source='gamepad', roller_release=True)
        self.g.consume(neutral_with_sound)
        self.c.command.assert_called_with(twist=[0., 0., 0.], source='gamepad', roller_release=True)
        self.c.command.return_value = {'roller_gliding': False}
        self.g.consume(neutral_with_sound)
        self.g.consume(neutral_with_sound)
        self.c.command.assert_called_with(twist=[0., 0., 0.], source='gamepad')

    def test_dpad_hat_triggers_right_stick_fallback_and_joystick_buttons(self):
        self.assertFalse(trigger_pressed(0, 0, 1023))
        self.assertFalse(trigger_pressed(0, -32768, 32767))
        self.assertTrue(trigger_pressed(700, 0, 1023))
        caps = {1: [304, 305], 3: [0, 1, 3, 4, 9, 10, 16, 17]}
        layout = gamepad_layout(caps)
        abs_map = {
            0: (0, -32768, 32767), 1: (0, -32768, 32767),
            3: (0, -32768, 32767), 4: (0, -32768, 32767),
            9: (800, 0, 1023), 10: (0, 0, 1023),
            16: (0, -1, 1), 17: (0, -1, 1),
        }
        dev = Mock()
        dev.absinfo.side_effect = lambda code: SimpleNamespace(
            value=abs_map[code][0], min=abs_map[code][1], max=abs_map[code][2])
        dev.active_keys.return_value = []
        counts = {}
        events = [
            SimpleNamespace(type=3, code=17, value=-1),
            SimpleNamespace(type=3, code=17, value=0),
        ]
        axes, buttons = read_gamepad_state(dev, layout, events, {}, counts)
        self.assertEqual(axes, dict(lx=0, ly=0, rx=0, ry=0))
        self.assertTrue(buttons['rt'])
        self.assertFalse(buttons['lt'])
        self.assertFalse(buttons['up'])
        self.assertEqual(counts, {'up': 1, 'rt': 1})

        dinput_layout = gamepad_layout({1: [304, 305], 3: [0, 1, 2, 5, 16, 17]})
        dinput_abs = {0: (128, 0, 255), 1: (128, 0, 255), 2: (255, 0, 255), 5: (0, 0, 255),
                      16: (-1, -1, 1), 17: (0, -1, 1)}
        dev.absinfo.side_effect = lambda code: SimpleNamespace(
            value=dinput_abs[code][0], min=dinput_abs[code][1], max=dinput_abs[code][2])
        axes, buttons = read_gamepad_state(dev, dinput_layout, [], {}, {})
        self.assertEqual(axes['rx'], 1.0)
        self.assertEqual(axes['ry'], -1.0)
        self.assertFalse(buttons['lt'])
        self.assertTrue(buttons['left'])

        pro_generic = gamepad_layout({1: list(range(288, 301)), 3: [0, 1, 3, 4, 16, 17]})
        dev.absinfo.side_effect = lambda code: SimpleNamespace(value=0, min=-1, max=1)
        dev.active_keys.return_value = [288, 297]
        _, buttons = read_gamepad_state(dev, pro_generic, [], {}, {})
        self.assertTrue(buttons['south'])
        self.assertTrue(buttons['start'])

    def test_bluetooth_scan_candidate_filter(self):
        srv_source = ast.parse((ROOT/'tools/gamepad/server.py').read_text())
        srv_nodes = [n for n in srv_source.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                     and n.targets[0].id in ('HID_UUIDS', 'CONTROLLER_NAMES', 'NON_GAMEPAD_NAMES')]
        srv_nodes += [n for n in srv_source.body if isinstance(n, ast.FunctionDef)
                      and n.name in ('is_unitree_remote', 'candidate')]
        srv_ns = {}
        exec(compile(ast.Module(body=srv_nodes, type_ignores=[]), 'server.py', 'exec'), srv_ns)
        candidate = srv_ns['candidate']
        for accepted in (
            {'Name': 'Pro Controller', 'Class': 0x002508},
            {'Name': 'DualSense', 'UUIDs': ['00001124-0000-1000-8000-00805f9b34fb']},
            {'Name': 'GameSir-Nova', 'UUIDs': ['00001812-0000-1000-8000-00805f9b34fb']},
            {'Alias': 'SN30 Pro'},
            {'Name': 'Flydigi Vader 3'},
            {'Name': 'Unitree-Go2'},
        ):
            self.assertTrue(candidate(accepted), accepted)
        for rejected in (
            {'Name': 'Keychron K2 Keyboard', 'UUIDs': ['00001812-0000-1000-8000-00805f9b34fb']},
            {'Name': 'MX Master Mouse', 'Appearance': 0x3c2, 'UUIDs': ['00001812-0000-1000-8000-00805f9b34fb']},
            {'Name': 'Magic Trackpad', 'Icon': 'input-tablet'},
            {'Name': 'WH-1000XM5', 'Class': 0x240404},
        ):
            self.assertFalse(candidate(rejected), rejected)

    def test_on_action_callback_runs_only_for_accepted_motion_actions(self):
        events = []
        self.g.on_action = events.append
        self.g.bindings.update(sit='north', roulade='west', duck_greet='up')
        self.c.feedback = Mock(enabled=False)
        self.g.consume(dict(self.data, buttons={'north': True}))
        self.assertEqual(events, [])
        self.g.consume(dict(self.data, buttons={'up': True}))
        self.assertEqual(events, [])
        self.g.consume(dict(self.data, buttons={'west': True}))
        self.assertEqual(events, ['roulade'])
        self.g.consume(dict(self.data, buttons={'east': True}))
        self.assertEqual(events, ['roulade', 'off'])

    def test_evdev_unsigned_axes_start_neutral_until_first_event(self):
        # Xbox BLE 045e:0b13 exposes ABS_X/Y/Z/RZ with min=0, max=65535 and initial value=0.
        layout = gamepad_layout({1: [304, 305, 307, 308], 3: [0, 1, 2, 5, 9, 10, 16, 17]})
        values = {0: 0, 1: 0, 2: 0, 5: 0, 9: 0, 10: 0, 16: 0, 17: 0}
        ranges = {0: (0, 65535), 1: (0, 65535), 2: (0, 65535), 5: (0, 65535),
                  9: (0, 1023), 10: (0, 1023), 16: (-1, 1), 17: (-1, 1)}
        dev = Mock()
        dev.absinfo.side_effect = lambda code: SimpleNamespace(
            value=values[code], min=ranges[code][0], max=ranges[code][1])
        dev.active_keys.return_value = []
        seen = set()
        axes, buttons = read_gamepad_state(dev, layout, [], {}, {}, seen_axes=seen)
        self.assertEqual(axes, dict(lx=0.0, ly=0.0, rx=0.0, ry=0.0))
        self.assertFalse(any(buttons.values()))

        # Once the controller reports real input (even full deflection to 0), it is honored.
        values[0] = 0
        values[1] = 32768
        events = [SimpleNamespace(type=3, code=0, value=0), SimpleNamespace(type=3, code=1, value=32768)]
        axes, _ = read_gamepad_state(dev, layout, events, buttons, {}, seen_axes=seen)
        self.assertEqual(axes['lx'], -1.0)
        self.assertEqual(axes['ly'], 0.0)
        self.assertEqual(axes['rx'], 0.0)

    def test_sdl_backend_controller_fallback_hotplug_and_filtering(self):
        import ctypes

        class FakeSDL:
            def __init__(self):
                self.hints = {}
                self.inited = False
                self.quit_called = False
                self.db_loaded = []
                self.closed_gc = []
                self.closed_joy = []
                self.devices = [
                    # Standard GameController (e.g. Xbox Series BLE with initial uninitialized -32768)
                    dict(inst=10, is_gc=True, name=b'Xbox Wireless Controller', attached=True,
                         axes={0: -32768, 1: -32768, 2: -32768, 3: -32768, 4: 0, 5: 0},
                         buttons={i: 0 for i in range(15)}),
                    # Non-gamepad IMU motion sensor that must be ignored
                    dict(inst=11, is_gc=False, name=b'Wireless Controller Motion Sensors', attached=True,
                         num_axes=6, num_buttons=0, num_hats=0, axes={}, buttons={}, hat=0),
                    # Unlisted generic raw joystick fallback
                    dict(inst=12, is_gc=False, name=b'Generic USB Pad', attached=True,
                         num_axes=4, num_buttons=10, num_hats=1,
                         axes={0: 0, 1: 32767, 2: 0, 3: 0}, buttons={0: 1}, hat=SDL_HAT_UP | SDL_HAT_RIGHT),
                ]
                self.queue = []

            def SDL_SetHint(self, k, v):
                self.hints[k] = v
                return 1

            def SDL_Init(self, flags):
                self.inited = True
                return 0

            def SDL_Quit(self):
                self.quit_called = True

            def SDL_RWFromFile(self, path, mode):
                self.db_loaded.append(path)
                return 0x1234

            def SDL_GameControllerAddMappingsFromRW(self, rw, freerw):
                return 754

            def SDL_PumpEvents(self):
                pass

            def SDL_PollEvent(self, ev_ptr):
                if not self.queue:
                    return 0
                src = self.queue.pop(0)
                ctypes.memmove(ev_ptr, ctypes.byref(src), ctypes.sizeof(_SDLEvent))
                return 1

            def SDL_NumJoysticks(self):
                return len(self.devices)

            def SDL_JoystickGetDeviceInstanceID(self, idx):
                return self.devices[idx]['inst']

            def SDL_IsGameController(self, idx):
                return 1 if self.devices[idx]['is_gc'] else 0

            def _by_handle(self, handle):
                return next(d for d in self.devices if d['inst'] == handle)

            def SDL_GameControllerOpen(self, idx):
                return self.devices[idx]['inst']

            def SDL_GameControllerClose(self, gc):
                self.closed_gc.append(gc)

            def SDL_GameControllerName(self, gc):
                return self._by_handle(gc)['name']

            def SDL_GameControllerGetJoystick(self, gc):
                return gc

            def SDL_GameControllerGetAxis(self, gc, axis):
                return self._by_handle(gc)['axes'].get(axis, 0)

            def SDL_GameControllerGetButton(self, gc, btn):
                return self._by_handle(gc)['buttons'].get(btn, 0)

            def SDL_JoystickOpen(self, idx):
                return self.devices[idx]['inst']

            def SDL_JoystickClose(self, joy):
                self.closed_joy.append(joy)

            def SDL_JoystickName(self, joy):
                return self._by_handle(joy)['name']

            def SDL_JoystickNumAxes(self, joy):
                return self._by_handle(joy).get('num_axes', 4)

            def SDL_JoystickNumButtons(self, joy):
                return self._by_handle(joy).get('num_buttons', 10)

            def SDL_JoystickNumHats(self, joy):
                return self._by_handle(joy).get('num_hats', 0)

            def SDL_JoystickGetAxis(self, joy, axis):
                return self._by_handle(joy)['axes'].get(axis, 0)

            def SDL_JoystickGetButton(self, joy, btn):
                return self._by_handle(joy)['buttons'].get(btn, 0)

            def SDL_JoystickGetHat(self, joy, hat):
                return self._by_handle(joy).get('hat', 0)

            def SDL_JoystickGetAttached(self, joy):
                return 1 if self._by_handle(joy)['attached'] else 0

        fake = FakeSDL()
        backend = SDLBackend(fake, db_path=ROOT / 'tools/gamepad/gamecontrollerdb.txt')
        self.assertEqual(fake.hints[b'SDL_NO_SIGNAL_HANDLERS'], b'1')
        self.assertEqual(fake.hints[b'SDL_GAMECONTROLLER_USE_BUTTON_LABELS'], b'0')
        self.assertEqual(fake.hints[b'SDL_JOYSTICK_HIDAPI'], b'1')
        self.assertEqual(len(fake.db_loaded), 1)
        self.assertEqual(backend.paths(), {'sdl:10', 'sdl:12'})
        self.assertEqual(fake.closed_joy, [11])  # IMU rejected and closed

        # Initial tick: uninitialized -32768 axes on Xbox BLE must read neutral 0.0
        sel, data, prev_id, prev_btn, counts = backend.step(None, None, {}, {}, 1.0)
        self.assertEqual(sel, 'sdl:10')
        self.assertEqual(data['backend'], 'sdl2')
        self.assertEqual(data['axes'], dict(lx=0.0, ly=0.0, rx=0.0, ry=0.0))

        # Short press + trigger press + stick motion via SDL events
        ev_axis = _SDLEvent()
        ev_axis.axis.type = SDL_CONTROLLERAXISMOTION
        ev_axis.axis.which = 10
        ev_axis.axis.axis = 0
        ev_axis.axis.value = -32768
        ev_trig = _SDLEvent()
        ev_trig.axis.type = SDL_CONTROLLERAXISMOTION
        ev_trig.axis.which = 10
        ev_trig.axis.axis = 5
        ev_trig.axis.value = 30000
        ev_down = _SDLEvent()
        ev_down.button.type = SDL_CONTROLLERBUTTONDOWN
        ev_down.button.which = 10
        ev_down.button.button = 6  # start
        ev_down.button.state = 1
        ev_up = _SDLEvent()
        ev_up.button.type = SDL_CONTROLLERBUTTONUP
        ev_up.button.which = 10
        ev_up.button.button = 6
        ev_up.button.state = 0
        fake.queue.extend([ev_axis, ev_trig, ev_down, ev_up])
        sel, data, prev_id, prev_btn, counts = backend.step(sel, prev_id, prev_btn, counts, 1.1)
        self.assertEqual(data['axes']['lx'], -1.0)
        self.assertEqual(counts.get('start'), 1)
        self.assertEqual(counts.get('rt'), 1)

        # Switch to raw joystick fallback device (sdl:12)
        sel, data, prev_id, prev_btn, counts = backend.step('sdl:12', prev_id, prev_btn, counts, 1.2)
        self.assertEqual(data['name'], 'Generic USB Pad')
        self.assertEqual(data['axes']['ly'], 1.0)
        self.assertTrue(data['buttons']['south'])
        self.assertTrue(data['buttons']['up'])
        self.assertTrue(data['buttons']['right'])

        # Hot-unplug sdl:10 -> closes gc handle once (never double-closes joy)
        ev_rem = _SDLEvent()
        ev_rem.device.type = SDL_CONTROLLERDEVICEREMOVED
        ev_rem.device.which = 10
        fake.devices[0]['attached'] = False
        fake.devices.pop(0)
        fake.queue.append(ev_rem)
        sel, data, prev_id, prev_btn, counts = backend.step(sel, prev_id, prev_btn, counts, 1.3)
        self.assertEqual(fake.closed_gc, [10])
        self.assertNotIn(10, fake.closed_joy)
        self.assertEqual(backend.paths(), {'sdl:12'})
        backend.close()
        self.assertTrue(fake.quit_called)

    def test_bluez_config_and_cache_cleanup(self):
        sample = '[General]\n#Privacy = off\n#FastConnectable = false\n#JustWorksRepairing = never\n\n[LE]\n'
        updated, changed = update_main_conf_text(sample)
        self.assertTrue(changed)
        self.assertIn('\nPrivacy = device\n', updated)
        self.assertIn('\nFastConnectable = true\n', updated)
        self.assertIn('\nJustWorksRepairing = confirm\n', updated)
        updated2, changed2 = update_main_conf_text(updated)
        self.assertFalse(changed2)
        self.assertEqual(updated2, updated)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main_conf = root / 'main.conf'
            main_conf.write_text(sample)
            modprobe = root / 'duck-bluetooth.conf'
            ertm = root / 'disable_ertm'
            ertm.write_text('N\n')
            bt_state = root / 'bt_state'
            (bt_state / '14:B5:CD:F3:84:69').mkdir(parents=True)
            res = apply_bluez_config(main_conf, modprobe, ertm, bt_state, restart_service=False)
            self.assertEqual(res, {'main_conf_changed': True, 'irks_created': ['14:B5:CD:F3:84:69'], 'modprobe_changed': True})
            identity_text = (bt_state / '14:B5:CD:F3:84:69' / 'identity').read_text()
            self.assertRegex(identity_text, r'\[General\]\nIdentityResolvingKey=[0-9A-F]{32}\n')
            res2 = apply_bluez_config(main_conf, modprobe, ertm, bt_state, restart_service=False)
            self.assertEqual(res2, {'main_conf_changed': False, 'irks_created': [], 'modprobe_changed': False})
            self.assertEqual((bt_state / '14:B5:CD:F3:84:69' / 'identity').read_text(), identity_text)
            self.assertEqual(ertm.read_text().strip(), '1')
            self.assertIn('disable_ertm=1', modprobe.read_text())

            srv_source = ast.parse((ROOT / 'tools/gamepad/server.py').read_text())
            srv_nodes = [n for n in srv_source.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                         and n.targets[0].id == 'MAC_RE']
            srv_nodes += [n for n in srv_source.body if isinstance(n, ast.FunctionDef)
                          and n.name == 'clear_bluez_cache']
            import re
            srv_ns = {'Path': Path, 're': re}
            exec(compile(ast.Module(body=srv_nodes, type_ignores=[]), 'server.py', 'exec'), srv_ns)
            clear_cache = srv_ns['clear_bluez_cache']
            cache_file = root / '14:B5:CD:F3:84:69' / 'cache' / '3C:FA:06:6B:84:69'
            cache_file.parent.mkdir(parents=True)
            cache_file.write_text('stale')
            self.assertTrue(clear_cache('14:b5:cd:f3:84:69', '3c:fa:06:6b:84:69', root=root))
            self.assertFalse(cache_file.exists())
            self.assertFalse(clear_cache('../bad', '3C:FA:06:6B:84:69', root=root))

    def test_poll_input_prefers_lightweight_input_endpoint_with_status_fallback(self):
        paths = []
        def get_input(path):
            paths.append(path)
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {'input': self.data})
        self.g.client = SimpleNamespace(get=get_input, close=lambda: None)
        self.assertEqual(self.g._poll_input(), self.data)
        self.assertEqual(paths, ['/input'])

        paths.clear()
        def get_legacy(path):
            paths.append(path)
            if path == '/input':
                return SimpleNamespace(status_code=404)
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {'input': self.data})
        self.g.client = SimpleNamespace(get=get_legacy, close=lambda: None)
        self.assertEqual(self.g._poll_input(), self.data)
        self.assertEqual(paths, ['/input', '/status'])
        paths.clear()
        self.assertEqual(self.g._poll_input(), self.data)
        self.assertEqual(paths, ['/status'])


if __name__=='__main__': unittest.main()
