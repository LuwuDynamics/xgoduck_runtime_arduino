"""Pure input mapping + control handoff/disconnect tests; no motors needed."""
import ast
import json
import tempfile
import zlib
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'python'), str(ROOT/'tools/gamepad')]
from input_reader import normalize, is_gamepad, gamepad_name, button_state
from dualsense_hidraw import parse_report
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
        self.assertEqual(motion(self.data), [-.18, -.3, -1.])
        self.assertEqual(motion(self.data, roller=True), [-.4, 0., -.25])
        self.data['axes']['ly'] = -1
        self.assertEqual(motion(self.data)[0], .2)
        self.assertEqual(motion(self.data, roller=True)[0], .4)

    def test_keyboard_and_partial_devices_rejected(self):
        self.assertFalse(is_gamepad({1:[30,31],3:[0,1]}))
        self.assertTrue(is_gamepad({1:[304,305],3:[0,1,3,4]}))

    def test_dualsense_identity_and_button_mapping(self):
        class Axis:
            def __init__(self, value, low=0, high=255):
                self.value, self.min, self.max = value, low, high

        class SonyInfo:
            vendor, product = 0x054C, 0x0CE6

        class DualSense:
            name, info = 'Wireless Controller', SonyInfo()

            def absinfo(self, code):
                return {2: Axis(200), 5: Axis(0), 16: Axis(-1, -1, 1), 17: Axis(1, -1, 1)}.get(code)

        dev = DualSense()
        self.assertEqual(gamepad_name(dev), 'PlayStation DualSense')
        state = button_state(dev, [304, 310])
        self.assertTrue(state['south'])
        self.assertTrue(state['lb'])
        self.assertTrue(state['lt'])  # L2 analogue fallback
        self.assertFalse(state['rt'])
        self.assertTrue(state['left'])
        self.assertTrue(state['down'])
        self.assertFalse(state['right'])
        self.assertFalse(state['up'])
        self.assertTrue(is_gamepad({1: [304, 305, 307, 308, 310, 311, 312, 313, 314, 315, 316, 317, 318],
                                    3: [0, 1, 2, 3, 4, 5, 16, 17]}))

    def test_dualsense_edge_identity(self):
        info = type('EdgeInfo', (), {'vendor': 0x054C, 'product': 0x0DF2})()
        dev = type('Edge', (), {'name': 'Wireless Controller', 'info': info})()
        self.assertEqual(gamepad_name(dev), 'PlayStation DualSense Edge')

    def test_dualsense_minimal_hidraw_report(self):
        raw = bytes([1, 128, 128, 220, 20, 0x08, 0x20, 0, 0, 0])
        parsed = parse_report(raw)
        self.assertIsNotNone(parsed)
        axes, buttons = parsed
        self.assertEqual((axes['lx'], axes['ly']), (0., 0.))
        self.assertGreater(axes['rx'], 0.5)
        self.assertLess(axes['ry'], -0.5)
        self.assertTrue(buttons['start'])
        self.assertFalse(buttons['west'])
        self.assertIsNone(parse_report(raw[:-1]))

    def test_dualsense_hidraw_analog_triggers_are_bindable(self):
        l2 = bytes([1, 128, 128, 128, 128, 0x08, 0, 0, 255, 0])
        r2 = bytes([1, 128, 128, 128, 128, 0x08, 0, 0, 0, 255])
        self.assertTrue(parse_report(l2)[1]['lt'])
        self.assertFalse(parse_report(l2)[1]['rt'])
        self.assertTrue(parse_report(r2)[1]['rt'])
        self.assertFalse(parse_report(r2)[1]['lt'])

    def test_dualsense_hidraw_report(self):
        raw = bytearray(78)
        raw[0], raw[1] = 49, 1
        raw[2:8] = bytes([128, 128, 220, 20, 0, 0])  # left centred, right up-right
        raw[9] = 0x08  # hat centre, buttons[0]
        raw[10] = 0x20  # Options / Start, buttons[1]
        crc = zlib.crc32(bytes((0xA1,)), 0xFFFFFFFF)
        crc = ~zlib.crc32(bytes(raw[:-4]), crc) & 0xFFFFFFFF
        raw[-4:] = crc.to_bytes(4, 'little')
        parsed = parse_report(bytes(raw))
        self.assertIsNotNone(parsed)
        axes, buttons = parsed
        self.assertGreater(axes['rx'], 0.5)
        self.assertLess(axes['ry'], -0.5)
        self.assertTrue(buttons['start'])
        self.assertFalse(buttons['west'])
        self.assertFalse(any(buttons[k] for k in ('left', 'right', 'up', 'down')))
        raw[2] ^= 0xFF
        self.assertIsNone(parse_report(bytes(raw)))

    def test_arm_requires_new_button_press_without_lb(self):
        self.data['buttons']['start']=True
        self.g.consume(self.data)
        self.c.set_mode.assert_called_once_with('policy')
        self.c.set_mode.reset_mock()
        self.g.consume(self.data)
        self.c.set_mode.assert_not_called()
        self.c.command.assert_called_with(twist=[.2,0.,-.5],source='gamepad')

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
        self.c.command.assert_called_with(twist=[.2, 0., -.5], source='gamepad')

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

    def test_learning_accepts_l2_and_r2(self):
        for button in ('lt', 'rt'):
            self.learn('pick')
            self.data['buttons'] = {button: True}
            self.g.consume(self.data)
            self.assertEqual(self.g.bindings['pick'], button)
            self.assertEqual(json.loads(self.g.bindings_path.read_text())['pick'], button)
            self.data['buttons'] = {}

    def test_head_bindings_turn_head_in_walk_mode(self):
        self.c.mode = 'policy'
        self.c.feedback = Mock(enabled=True)
        self.c.head = [0., 0., 0., 0.]
        self.g.bindings.update(left_kick=None, right_kick=None,
                               head_left='up', head_right='down', head_center='back')
        for button, yaw in (('up', .3), ('down', -.3), ('back', 0.)):
            self.c.command.reset_mock()
            self.g.consume(dict(self.data, buttons={button: True}))
            head_calls = [call for call in self.c.command.call_args_list
                          if call.kwargs.get('head') is not None]
            self.assertTrue(head_calls)
            self.assertEqual(head_calls[0].kwargs['head'][2], yaw)

    def test_head_bindings_reject_roller_mode(self):
        self.c.mode = 'policy'
        self.c.feedback = Mock(enabled=True)
        self.c.roller_mode = True
        self.g.bindings.update(head_left='up')
        self.g.consume(dict(self.data, buttons={'up': True}))
        self.assertEqual(self.g.status()['error'], 'stand up before switching roller mode')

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
        expected = dict(saved, sit=None, roller=None, left_kick=None, right_kick=None,
                        head_left='left', head_right='right', head_center=None) | dict.fromkeys(ns['SOUND_BINDINGS'])
        self.assertEqual(loaded.bindings, expected)
        self.assertEqual(loaded.binding_message, '')
        self.assertEqual(json.loads(self.g.bindings_path.read_text()), saved)

    def test_legacy_head_defaults_move_to_free_buttons_on_conflict(self):
        saved = dict(walk='north', hold='east', off='south', pick='rb', roulade='lb',
                     sit='down', left_kick='left', right_kick='right')
        self.g.bindings_path.write_text(json.dumps(saved))
        with unittest.mock.patch.object(threading.Thread, 'start'):
            loaded = GamepadControl(self.c, Mock(), self.g.bindings_path)
        self.assertEqual(loaded.binding_message, '')
        self.assertEqual(loaded.bindings['left_kick'], 'left')
        self.assertEqual(loaded.bindings['right_kick'], 'right')
        self.assertEqual(loaded.bindings['head_left'], 'up')
        self.assertEqual(loaded.bindings['head_right'], 'back')
        self.assertEqual(len(set(b for b in loaded.bindings.values() if b)),
                         len([b for b in loaded.bindings.values() if b]))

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


if __name__=='__main__': unittest.main()
