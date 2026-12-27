"""Cockpit duck-call mouth animation in default pose (hold) and walking (policy)."""
import array
import asyncio
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
import controller
import wire
from duck_sound import KINDS, sound_pcm
from local_ipc import JsonServer, request
from motion_access import MotionAccess
from rl_core import DEFAULT_DEG, MOUTH_INDEX
from speech_mouth import (
    DUCK_CALL_MAX_DURATION_S,
    DUCK_CALL_MAX_POINTS,
    MAX_DEGREES,
    MIN_DEGREES,
    duck_call_mouth_points,
)
from voice_config import VoiceConfig
from audio_devices import Volume
import voice_media
from voice_media import AudioGate, MediaBench
from voice_process import Runtime

CARDS = [
    dict(card='2', id='Mic', key='usb:mic', input=True, output=False),
    dict(card='3', id='Speaker', key='usb:speaker', input=False, output=True),
]
REAL_POPEN = subprocess.Popen


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class DuckCallMouthEnvelopeTest(unittest.TestCase):
    def test_all_seven_duck_calls_produce_visible_bounded_curves_that_close(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                pcm = sound_pcm(kind, 'XGO-Duck', 0, 24000, 0)
                points = duck_call_mouth_points(pcm, 24000)
                self.assertTrue(points)
                self.assertLessEqual(len(points), DUCK_CALL_MAX_POINTS)
                offsets = [t for t, _ in points]
                angles = [deg for _, deg in points]
                self.assertEqual(offsets, sorted(offsets))
                self.assertEqual(offsets[0], 0.0)
                self.assertLessEqual(offsets[-1], DUCK_CALL_MAX_DURATION_S)
                self.assertTrue(all(MIN_DEGREES <= deg <= MAX_DEGREES for deg in angles))
                self.assertGreaterEqual(max(angles), 15.0)
                self.assertEqual(angles[-1], MIN_DEGREES)

    def test_greet_has_two_syllable_opening_and_is_gain_invariant(self):
        peaks = []
        for gain_db in (0, 6, 12):
            pcm = sound_pcm('greet', 'XGO-Duck', 0, 24000, gain_db)
            points = duck_call_mouth_points(pcm, 24000)
            angles = [deg for _, deg in points]
            peaks.append(max(angles))
            # Two-syllable greeting: opens, dips in the inter-syllable gap, opens again.
            first_peak = max(deg for t, deg in points if t < .45)
            gap_min = min(deg for t, deg in points if .45 <= t <= .58)
            second_peak = max(deg for t, deg in points if t > .58)
            self.assertGreater(first_peak, 15.0)
            self.assertLess(gap_min, 5.0)
            self.assertGreater(second_peak, 15.0)
        self.assertLess(max(peaks) - min(peaks), 1.0)

    def test_silence_returns_empty_and_invalid_inputs_raise(self):
        self.assertEqual(duck_call_mouth_points(bytes(4800), 24000), [])
        for bad_rate in (0, 100, True, '24000', None):
            with self.assertRaises(ValueError):
                duck_call_mouth_points(bytes(960), bad_rate)
        for bad_pcm in (b'\x00', 'abc', None):
            with self.assertRaises(ValueError):
                duck_call_mouth_points(bad_pcm, 24000)


class CockpitDuckCallMouthMotionTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.seq = 0
        self.c = controller.Controller(Mock())
        self.access = MotionAccess(self.c, clock=lambda: self.now)
        self.feedback(enabled=True)

    def feedback(self, enabled=True, *, mask=wire.ALL_MASK, command_age_us=10000,
                 imu_ok=True, flags_extra=0):
        self.seq += 1
        sample = self.seq * 10000
        flags = int(imu_ok) | (2 if enabled else 0) | flags_extra
        raw = wire.STATE.pack(
            b'DQS1', 1, flags, mask,
            self.seq, sample, sample, self.c.seq,
            command_age_us, 10000, 500, 0, 0, 0,
            0, 0, -16384, 0, 0, 0,
            *DEFAULT_DEG, *([0.] * 15), *DEFAULT_DEG,
        )
        self.c.receive(raw)

    def advance(self, seconds, *, step=0.02):
        end = self.now + seconds
        while self.now < end:
            self.now = min(end, self.now + step)
            self.access.tick_speech()

    def test_hold_default_pose_animates_mouth_without_voice_session_and_preserves_pose(self):
        self.c.set_mode('hold')
        self.feedback(enabled=True)
        self.c.step()
        before = wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])
        self.assertEqual(before[4], wire.HOLD)
        self.assertIsNone(self.access.voice_session)

        points = duck_call_mouth_points(sound_pcm('greet', 'XGO-Duck', 0, 24000, 0), 24000)
        res = self.access.duck_call_mouth(points)
        self.assertTrue(res['ok'])
        self.assertTrue(res['active'])
        self.assertEqual(res['reason'], 'duck_call')
        self.assertEqual(self.c.mode, 'hold')
        self.assertFalse(self.c.arm_pending)

        seen = [self.c.mouth]
        for _ in range(len(points)):
            self.advance(0.02)
            seen.append(self.c.mouth)
            self.c.step()
            pkt = wire.COMMAND.unpack(self.c.bridge.notify.call_args.args[1])
            self.assertEqual(pkt[4], wire.HOLD)
            self.assertEqual(pkt[7:7 + MOUTH_INDEX], before[7:7 + MOUTH_INDEX])
            self.assertAlmostEqual(pkt[7 + MOUTH_INDEX], self.c.mouth, places=4)

        self.assertGreater(max(seen), 15.0)
        self.advance(0.30)
        self.assertEqual(self.c.mouth, MIN_DEGREES)
        self.assertFalse(self.access.speech_mouth.status()['active'])
        self.assertEqual(self.c.mode, 'hold')

    def test_policy_walking_animates_mouth_without_interrupting_drive_or_head(self):
        self.c.set_mode('policy')
        self.feedback(enabled=True)
        self.c.input_source = 'cockpit'
        self.c.command(twist=[0.15, 0.0, 0.3], head=[0.0, 0.0, 0.25, 0.0], source='cockpit')
        self.c.step()
        before_mode = self.c.mode

        points = duck_call_mouth_points(sound_pcm('inquire', 'XGO-Duck', 0, 24000, 0), 24000)
        res = self.access.duck_call_mouth(points)
        self.assertTrue(res['ok'])
        self.assertGreater(self.c.mouth, 0.0)

        max_mouth = self.c.mouth
        for _ in range(15):
            self.advance(0.02)
            max_mouth = max(max_mouth, self.c.mouth)
            self.assertEqual(self.c.twist, [0.15, 0.0, 0.3])
            self.assertEqual(self.c.head, [0.0, 0.0, 0.25, 0.0])
            self.assertEqual(self.c.input_source, 'cockpit')
            self.assertEqual(self.c.mode, before_mode)

        self.assertGreater(max_mouth, 20.0)
        self.advance(1.0)
        self.assertEqual(self.c.mouth, MIN_DEGREES)
        self.assertEqual(self.c.twist, [0.15, 0.0, 0.3])
        self.assertEqual(self.c.head, [0.0, 0.0, 0.25, 0.0])

    def test_non_hold_and_non_walk_states_never_arm_or_move_mouth(self):
        points = [[0.0, 12.0], [0.1, 20.0], [0.2, MIN_DEGREES]]
        cases = [
            dict(mode='shadow'),
            dict(mode='off'),
            dict(mode='calibrate'),
            dict(mode='servo_debug'),
            dict(mode='policy', enabled=False),
            dict(mode='hold', enabled=False),
            dict(mode='policy', phase='getup'),
            dict(mode='policy', phase='default_pose'),
            dict(mode='policy', pick=True),
            dict(mode='policy', roll=True),
            dict(mode='policy', sitstand='sit'),
            dict(mode='policy', sitstand='stand'),
            dict(mode='policy', kick='left'),
            dict(mode='policy', kick='right'),
            dict(mode='policy', headstand=True),
            dict(mode='policy', prep=True),
            dict(mode='policy', fault_hold=True),
            dict(mode='policy', mask=wire.ALL_MASK & ~(1 << MOUTH_INDEX)),
            dict(mode='hold', mask=wire.ALL_MASK & ~(1 << MOUTH_INDEX)),
            dict(mode='policy', watchdog=True),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.setUp()
                self.c._servo_feedback_history.clear()
                self.c.mode = case['mode']
                self.feedback(
                    enabled=case.get('enabled', True),
                    mask=case.get('mask', wire.ALL_MASK),
                    flags_extra=4 if case.get('watchdog') else 0,
                )
                self.c.recovery.phase = case.get('phase', 'walk')
                self.c.pick_active = case.get('pick', False)
                self.c.roulade_until = time.monotonic() + 5.0 if case.get('roll') else 0.0
                self.c.sitstand_phase = case.get('sitstand', 'idle')
                self.c.kick_until = time.monotonic() + 5.0 if case.get('kick') else 0.0
                self.c.kick_side = case.get('kick')
                self.c.headstand_active = case.get('headstand', False)
                self.c.action_preparation = {'name': 'pick'} if case.get('prep') else None
                self.c.fault_hold = case.get('fault_hold', False)

                res = self.access.duck_call_mouth(points)
                self.assertFalse(res['ok'])
                self.advance(0.1)
                self.assertEqual(self.c.mouth, 0.0)
                self.assertFalse(self.c.arm_pending)
                self.assertEqual(self.c.mode, case['mode'])

    def test_manual_mouth_stop_and_mode_takeover_override_duck_call(self):
        self.c.set_mode('policy')
        self.feedback(enabled=True)
        self.c.step()
        points = [[0.0, 12.0], [0.1, 22.0], [0.3, MIN_DEGREES]]

        self.assertTrue(self.access.duck_call_mouth(points)['ok'])
        self.assertEqual(self.c.mouth, 12.0)
        self.access.cockpit_motion('a' * 24, 1, 'mouth_open')
        self.assertEqual(self.c.mouth, 20.0)
        self.advance(0.15)
        self.assertEqual(self.c.mouth, 20.0)

        self.assertTrue(self.access.duck_call_mouth(points)['ok'])
        self.assertEqual(self.c.mouth, 12.0)
        self.access.cockpit_motion('a' * 24, 2, 'stop')
        self.assertEqual(self.c.mouth, 0.0)
        self.advance(0.15)
        self.assertEqual(self.c.mouth, 0.0)

        self.assertTrue(self.access.duck_call_mouth(points)['ok'])
        self.assertEqual(self.c.mouth, 12.0)
        self.access.duck_call_mouth([])
        self.assertEqual(self.c.mouth, MIN_DEGREES)
        self.advance(0.15)
        self.assertEqual(self.c.mouth, MIN_DEGREES)

    def test_heartbeat_transitions_do_not_cancel_active_duck_call_mouth(self):
        self.c.set_mode('hold')
        self.feedback(enabled=True)
        self.access.heartbeat(101)
        self.access.heartbeat(None)
        points = [[0.0, 10.0], [0.1, 20.0], [0.2, MIN_DEGREES]]
        self.assertTrue(self.access.duck_call_mouth(points)['ok'])
        self.assertEqual(self.c.mouth, 10.0)
        # Chat session reconnects while the duck call is still playing.
        self.access.heartbeat(102)
        self.advance(0.1)
        self.assertEqual(self.c.mouth, 20.0)
        # Incoming TTS speech cleanly takes over when it starts.
        self.assertTrue(self.access.speech(102, 1, 1, [[self.now + 0.04, 7.0]])['ok'])
        self.advance(0.06)
        self.assertEqual(self.c.mouth, 7.0)
        self.access.close()
        self.assertEqual(self.c.mouth, MIN_DEGREES)

    def test_fall_mid_quack_cancels_duck_call_mouth(self):
        self.c.set_mode('policy')
        self.feedback(enabled=True)
        self.assertTrue(self.access.duck_call_mouth([[0.0, 15.0], [0.2, 22.0]])['ok'])
        self.assertEqual(self.c.mouth, 15.0)
        self.c.recovery.phase = 'getup'
        self.advance(0.04)
        self.assertEqual(self.c.mouth, MIN_DEGREES)
        self.assertFalse(self.access.speech_mouth.status()['active'])

    def test_invalid_duck_call_points_rejected_atomically(self):
        self.c.set_mode('hold')
        self.feedback(enabled=True)
        invalid = [
            None,
            {},
            [[0.0, True]],
            [[True, 5.0]],
            [[-0.01, 5.0]],
            [[DUCK_CALL_MAX_DURATION_S + 0.1, 5.0]],
            [[0.0, MIN_DEGREES - 0.1]],
            [[0.0, MAX_DEGREES + 0.1]],
            [[0.0, float('nan')]],
            [[float('inf'), 5.0]],
            [[0.1, 10.0], [0.05, 5.0]],
            [[0.0, 5.0]] * (DUCK_CALL_MAX_POINTS + 1),
        ]
        for bad in invalid:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.access.duck_call_mouth(bad)
                self.assertEqual(self.c.mouth, 0.0)

    def test_authenticated_ipc_endpoint_drives_hold_and_policy(self):
        self.c.set_mode('hold')
        self.feedback(enabled=True)

        def dispatch(method, path, body):
            if method == 'POST' and path == '/duck-call-mouth':
                return self.access.duck_call_mouth(**body)
            raise ValueError('unknown route')

        server = JsonServer(0, 'secret-token', dispatch)
        server.start()
        self.addCleanup(server.close)
        port = server.server.server_port
        with self.assertRaisesRegex(ValueError, 'authentication'):
            request(port, 'bad-token', '/duck-call-mouth', {'points': [[0.0, 14.0]]})
        res = request(port, 'secret-token', '/duck-call-mouth',
                      {'points': [[0.0, 14.0], [0.1, 21.0]]})
        self.assertTrue(res['ok'])
        self.assertEqual(self.c.mouth, 14.0)
        self.advance(0.1)
        self.assertEqual(self.c.mouth, 21.0)


class MediaBenchDuckCallMouthTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = VoiceConfig(Path(self.temp.name) / 'settings.json')
        self.volume = Volume(self.config, cards=lambda: CARDS, run=Mock())
        self.paused = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        runtime = Mock(loop=self.loop)

        async def pause_for_media():
            self.paused.set()

        runtime.pause_for_media = pause_for_media
        self.gate = AudioGate(runtime)
        self.mouth_calls = []
        self.bench = MediaBench(
            self.config, self.volume, self.gate,
            duck_call_mouth=lambda pts: self.mouth_calls.append(pts),
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.bench.close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=2)
        self.loop.close()

    def _wait_gate_free(self):
        until = time.monotonic() + 2
        while self.gate.busy() and time.monotonic() < until:
            time.sleep(0.01)
        self.assertFalse(self.gate.busy())

    def test_cockpit_duck_calls_trigger_mouth_points_and_music_does_not(self):
        def fake_aplay(cmd, **kwargs):
            return REAL_POPEN([sys.executable, '-c', 'import time; time.sleep(0.03)'], **kwargs)

        with patch('voice_media.usb_audio_cards', return_value=CARDS), \
             patch('voice_media.subprocess.Popen', side_effect=fake_aplay):
            proc = self.bench.audio_start('playing', source='music')
            proc.wait(timeout=2)
            self._wait_gate_free()
            self.assertEqual(self.mouth_calls, [])

            for kind in ('greet', 'chirp', 'wheee'):
                proc = self.bench.audio_start('playing', source='duck-' + kind)
                proc.wait(timeout=2)
                self._wait_gate_free()

        self.assertEqual(len(self.mouth_calls), 3)
        for pts in self.mouth_calls:
            self.assertTrue(pts)
            self.assertGreater(max(deg for _, deg in pts), 15.0)
            self.assertEqual(pts[-1][1], MIN_DEGREES)

    def test_stopping_duck_call_early_sends_mouth_stop(self):
        def slow_aplay(cmd, **kwargs):
            return REAL_POPEN([sys.executable, '-c', 'import time; time.sleep(5)'], **kwargs)

        with patch('voice_media.usb_audio_cards', return_value=CARDS), \
             patch('voice_media.subprocess.Popen', side_effect=slow_aplay):
            self.bench.audio_start('playing', source='duck-wheee')
            self.assertEqual(len(self.mouth_calls), 1)
            self.assertTrue(self.mouth_calls[0])
            self.bench.audio_stop()
            self._wait_gate_free()

        self.assertEqual(len(self.mouth_calls), 2)
        self.assertEqual(self.mouth_calls[1], [])

    def test_mouth_ipc_failure_never_breaks_audio_or_leaks_gate(self):
        self.bench.duck_call_mouth = Mock(side_effect=OSError('motion ipc offline'))

        def fake_aplay(cmd, **kwargs):
            return REAL_POPEN([sys.executable, '-c', 'pass'], **kwargs)

        with patch('voice_media.usb_audio_cards', return_value=CARDS), \
             patch('voice_media.subprocess.Popen', side_effect=fake_aplay):
            proc = self.bench.audio_start('playing', source='duck-greet')
            proc.wait(timeout=2)
            self._wait_gate_free()
        self.bench.duck_call_mouth.assert_called_once()


class RuntimeEndToEndDuckCallMouthTest(unittest.IsolatedAsyncioTestCase):
    async def test_voice_runtime_cockpit_duck_call_opens_mouth_in_hold_and_policy(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = VoiceConfig(Path(temp.name) / 'voice.json')
        config.update({'enabled': False})  # Offline / chat disabled must still work.
        now = [200.0]
        seq = [0]
        c = controller.Controller(Mock())
        access = MotionAccess(c, clock=lambda: now[0])

        def feed():
            seq[0] += 1
            sample = seq[0] * 10000
            raw = wire.STATE.pack(
                b'DQS1', 1, 3, wire.ALL_MASK,
                seq[0], sample, sample, c.seq, 10000, 10000, 500, 0, 0, 0,
                0, 0, -16384, 0, 0, 0,
                *DEFAULT_DEG, *([0.] * 15), *DEFAULT_DEG,
            )
            c.receive(raw)

        feed()

        def dispatch(method, path, body):
            if method == 'POST' and path == '/heartbeat':
                return access.heartbeat(**body)
            if method == 'POST' and path == '/duck-call-mouth':
                return access.duck_call_mouth(**body)
            raise ValueError('unknown route')

        ipc = JsonServer(0, 'e2e-token', dispatch)
        ipc.start()
        self.addCleanup(ipc.close)

        class StubOnboarding:
            ready = bound = False
            generation = 0
            mqtt = {}

            def __init__(self):
                self.stop = asyncio.Event()

            def ready_for(self, _url):
                return False

            def snapshot(self):
                return dict(state='disabled', ready=False, bound=False)

            async def run(self):
                await self.stop.wait()

        runtime = Runtime('e2e-token', ipc.server.server_port, config, onboarding=StubOnboarding())
        runtime.volume.cards = lambda: CARDS
        runtime.volume.run = Mock()

        def fake_aplay(cmd, **kwargs):
            return REAL_POPEN([sys.executable, '-c', 'import time; time.sleep(0.03)'], **kwargs)

        signals = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        with patch.dict(os.environ, DUCK_MEDIA_PORT=str(free_port()), DUCK_VOICE_PORT=str(free_port())), \
             patch('voice_process.usb_audio_cards', return_value=CARDS), \
             patch('voice_media.usb_audio_cards', return_value=CARDS), \
             patch.object(voice_media.legacy.doubao, 'load_config', return_value={}), \
             patch('voice_media.subprocess.Popen', side_effect=fake_aplay):
            task = asyncio.create_task(runtime.run())
            try:
                until = time.monotonic() + 5
                while runtime.bench is None and time.monotonic() < until:
                    await asyncio.sleep(0.02)
                self.assertIsNotNone(runtime.bench)

                for mode in ('hold', 'policy'):
                    with self.subTest(mode=mode):
                        feed()
                        c.set_mode(mode)
                        feed()
                        c.step()
                        proc = await asyncio.to_thread(runtime.bench.audio_start, 'playing', source='duck-greet')
                        await asyncio.to_thread(proc.wait, 2)
                        feed()
                        self.assertGreater(c.mouth, 0.0)
                        peak = c.mouth
                        for _ in range(30):
                            feed()
                            now[0] += 0.02
                            access.tick_speech()
                            peak = max(peak, c.mouth)
                        self.assertGreater(peak, 15.0)
                        feed()
                        now[0] += 2.0
                        access.tick_speech()
                        self.assertEqual(c.mouth, MIN_DEGREES)
            finally:
                runtime.stop.set()
                await asyncio.wait_for(task, 5)
                for sig, handler in signals.items():
                    asyncio.get_running_loop().remove_signal_handler(sig)
                    signal.signal(sig, handler)


if __name__ == '__main__':
    unittest.main()
