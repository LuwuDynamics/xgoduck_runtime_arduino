"""Unit tests for pure-C libaudio_io DSP, AudioCodec native ALSA mode,
adaptive prebuffer, low-latency lip-sync, and thread/CPU scheduling."""
import array
import ctypes
import math
import os
from pathlib import Path
import queue
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'python/vendor/luwu_os'
for path in (ROOT / 'python', VENDOR, VENDOR / 'apps/voice_chat', VENDOR / 'apps/ai'):
    s = str(path)
    if s not in sys.path:
        sys.path.insert(0, s)

from audio_devices import Volume, aec_playback_transform, scale_pcm
from libs.audio_io import InMeta, InStats, OutStats, load_library
from speech_mouth import MIN_DEGREES, SpeechMouthMotion, SpeechMouthPublisher


def _sine_i16(freq_hz, rate, n_frames, amp=20000.0, channels=1):
    t = np.arange(n_frames, dtype=np.float64) / float(rate)
    mono = np.round(amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.int16)
    if channels == 1:
        return mono
    return np.repeat(mono[:, None], channels, axis=1).reshape(-1)


class NativeDspTest(unittest.TestCase):
    def setUp(self):
        self.lib = load_library()

    def test_apply_gain_i16_scales_mutes_and_saturates(self):
        src = (ctypes.c_int16 * 5)(1000, -1000, 20000, -20000, 0)
        dst = (ctypes.c_int16 * 5)()

        self.lib.audio_io_apply_gain_i16(src, dst, 5, ctypes.c_float(0.5))
        self.assertEqual(list(dst), [500, -500, 10000, -10000, 0])

        self.lib.audio_io_apply_gain_i16(src, dst, 5, ctypes.c_float(0.0))
        self.assertEqual(list(dst), [0, 0, 0, 0, 0])

        self.lib.audio_io_apply_gain_i16(src, dst, 5, ctypes.c_float(3.0))
        self.assertEqual(list(dst), [3000, -3000, 32767, -32768, 0])

    def test_decim3_unity_dc_passband_and_aliasing_rejection(self):
        # 1. Unity DC gain (stereo 48k -> 16k)
        n_in = 960  # 20ms @ 48kHz
        dc_in = np.full(n_in * 2, 12000, dtype=np.int16)
        out = np.zeros((n_in // 3 + 4) * 2, dtype=np.int16)
        n_out = self.lib.audio_io_dsp_decim3_test(
            dc_in.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            n_in, 2,
            out.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        )
        self.assertEqual(n_out, n_in // 3)
        # Skip initial 8-sample FIR transient, check steady-state unity DC.
        steady = out[16 : n_out * 2]
        self.assertTrue(np.all(np.abs(steady.astype(np.int32) - 12000) <= 5))

        # 2. 1 kHz passband preserved within 1 dB
        tone_pass = _sine_i16(1000.0, 48000, 4800, amp=20000.0, channels=1)
        out_pass = np.zeros(2000, dtype=np.int16)
        n_pass = self.lib.audio_io_dsp_decim3_test(
            tone_pass.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            4800, 1,
            out_pass.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        )
        self.assertEqual(n_pass, 1600)
        rms_in = float(np.sqrt(np.mean(tone_pass[200:].astype(np.float64) ** 2)))
        rms_out = float(np.sqrt(np.mean(out_pass[100:n_pass].astype(np.float64) ** 2)))
        self.assertGreater(rms_out / rms_in, 0.90)

        # 3. 16 kHz / 18 kHz out-of-band energy rejected (> 35 dB attenuation)
        for alias_freq in (14000.0, 16000.0, 20000.0):
            tone_stop = _sine_i16(alias_freq, 48000, 4800, amp=20000.0, channels=1)
            out_stop = np.zeros(2000, dtype=np.int16)
            n_stop = self.lib.audio_io_dsp_decim3_test(
                tone_stop.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                4800, 1,
                out_stop.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            )
            rms_stop = float(np.sqrt(np.mean(out_stop[100:n_stop].astype(np.float64) ** 2)))
            atten_db = 20.0 * math.log10(max(1e-6, rms_stop) / rms_in)
            self.assertLess(atten_db, -35.0, f'weak alias rejection at {alias_freq} Hz: {atten_db:.1f} dB')

    def test_upsamp3_unity_dc_and_stereo_duplication(self):
        n_in = 320  # 20ms @ 16kHz
        dc_in = np.full(n_in, 10000, dtype=np.int16)
        out = np.zeros(n_in * 3 * 2, dtype=np.int16)
        n_out = self.lib.audio_io_dsp_upsamp3_test(
            dc_in.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            n_in, 2,
            out.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        )
        self.assertEqual(n_out, n_in * 3)
        stereo = out.reshape(-1, 2)
        np.testing.assert_array_equal(stereo[:, 0], stereo[:, 1])
        steady = stereo[12:, 0].astype(np.int32)
        self.assertTrue(np.all(np.abs(steady - 10000) <= 5))

        # 1 kHz sine wave keeps smooth amplitude without clipping
        sine_in = _sine_i16(1000.0, 16000, 1600, amp=18000.0, channels=1)
        out_mono = np.zeros(1600 * 3, dtype=np.int16)
        n_m = self.lib.audio_io_dsp_upsamp3_test(
            sine_in.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
            1600, 1,
            out_mono.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        )
        self.assertEqual(n_m, 4800)
        rms_in = float(np.sqrt(np.mean(sine_in[100:].astype(np.float64) ** 2)))
        rms_out = float(np.sqrt(np.mean(out_mono[300:n_m].astype(np.float64) ** 2)))
        self.assertAlmostEqual(rms_out / rms_in, 1.0, delta=0.08)


class VectorizedScalePcmTest(unittest.TestCase):
    def test_scale_pcm_matches_reference_and_scalar_gain_parity(self):
        raw = array.array('h', [-32768, -16384, -1, 0, 1, 16384, 32767]).tobytes()
        self.assertEqual(scale_pcm(raw, 0), bytes(len(raw)))
        self.assertEqual(scale_pcm(raw, 100), raw)
        half = np.frombuffer(scale_pcm(raw, 50), dtype='<i2').tolist()
        self.assertEqual(half, [-16384, -8192, 0, 0, 0, 8192, 16383])
        clipped = np.frombuffer(scale_pcm(raw, 200), dtype='<i2').tolist()
        self.assertEqual(clipped, [-32768, -32768, -2, 0, 2, 32767, 32767])

        # Verify scalar_gain matches Volume.pcm attenuation exactly across volumes.
        vol = Volume(SimpleNamespace(get=lambda: {'volume': 100, 'output_gain_db': 0}))
        active = [True]
        fn = aec_playback_transform(vol, 12.0, lambda: active[0], knee_volume=30)
        self.assertTrue(callable(getattr(fn, 'scalar_gain', None)))
        g_active = fn.scalar_gain()
        self.assertAlmostEqual(g_active, 10 ** (-12.0 / 20.0), places=5)
        active[0] = False
        self.assertAlmostEqual(fn.scalar_gain(), 1.0, places=6)
        vol.value = 60
        active[0] = True
        expected_db = 12.0 * (60 - 30) / 70.0
        self.assertAlmostEqual(fn.scalar_gain(), 0.6 * (10 ** (-expected_db / 20.0)), places=5)


class FakeNativeOut:
    def __init__(self, device='hw:2,0', app_rate=16000, period_ms=20, buffer_ms=60):
        self.device = device
        self.app_rate = app_rate
        self.hw_rate = 48000
        self.hw_channels = 2
        self.period_frames = 960
        self.buffer_frames = 2880
        self.active = True
        self.latency = 0.04
        self.writes = []
        self.flushes = []
        self.resets = []
        self.gains = []
        self.opus_fed_calls = []
        self.track_far_calls = []
        self.far_chunks = []
        self.mouth_chunks = []
        self.closed = False
        self.st = OutStats(
            hw_rate=48000, hw_channels=2, period_frames=960, buffer_frames=2880,
            hw_delay_frames=1920, queued_samples=0, callbacks=10, underruns=0,
            pcm_starvations=0, far_drops=0, last_cb_ns=time.monotonic_ns(),
            audible_until_ns=0, far_seq=5, max_gap_ms=21.2, last_starvation_ms=0.0,
            active=1, has_data=0,
        )

    def write(self, pcm, *, is_speech=True, generation=0):
        self.writes.append((pcm, is_speech, generation))
        self.st.queued_samples += len(pcm) // 2
        return len(pcm) // 2

    def flush(self, new_gen):
        self.flushes.append(new_gen)
        self.st.queued_samples = 0
        self.st.audible_until_ns = 0

    def set_gain(self, gain):
        self.gains.append(gain)

    def set_opus_fed(self, fed):
        self.opus_fed_calls.append(fed)

    def set_track_far_drops(self, enabled):
        self.track_far_calls.append(enabled)

    def reset_ref(self, gen):
        self.resets.append(gen)

    def drain_far(self, through_seq=0):
        if self.far_chunks:
            return self.far_chunks.pop(0)
        return b''

    def drain_mouth(self):
        if self.mouth_chunks:
            return self.mouth_chunks.pop(0)
        return None

    def stats(self):
        return self.st

    def close(self):
        self.closed = True
        self.active = False


class FakeNativeIn:
    def __init__(self, device='hw:1,0', app_rate=16000, hw_rate_hint=48000, channels=1,
                 period_ms=20, buffer_ms=80, linked_out=None):
        self.device = device
        self.app_rate = app_rate
        self.hw_rate = hw_rate_hint or 48000
        self.hw_channels = channels
        self.channels = channels
        self.period_frames = 960
        self.buffer_frames = 3840
        self.linked_out = linked_out
        self.active = True
        self.latency = 0.02
        self.cleared = 0
        self.closed = False
        self.items = []
        self.st = InStats(
            hw_rate=self.hw_rate, hw_channels=channels, period_frames=960,
            buffer_frames=3840, hw_delay_frames=960, queued_frames=0,
            callbacks=20, overruns=0, ring_drops=0, last_cb_ns=time.monotonic_ns(),
            max_gap_ms=20.4, max_work_ms=0.18, active=1,
        )

    def set_linked_out(self, out):
        self.linked_out = out

    def clear(self):
        self.cleared += 1

    def read(self, req_frames, timeout_ms=50):
        if self.items:
            return self.items.pop(0)
        return None

    def stats(self):
        return self.st

    def close(self):
        self.closed = True
        self.active = False


def _import_audio_codec():
    # Ensure opuslib/sounddevice mocks exist on dev hosts without libopus if needed.
    try:
        import audio_codec
        return audio_codec
    except Exception:
        return None


class AudioCodecNativeModeTest(unittest.TestCase):
    def setUp(self):
        self.ac = _import_audio_codec()
        if self.ac is None:
            self.skipTest('audio_codec dependencies (opuslib/sounddevice) unavailable on this host')

    def _make_codec(self, **kwargs):
        with patch.object(self.ac, 'LocalAEC') as aec_cls:
            aec = aec_cls.return_value
            aec.available = True
            aec.backend = 'dtln_aec'
            aec.sub_frame_size = 160
            aec.estimated_delay_ms = 86.5
            aec._destroyed = False
            aec.pop_reference.return_value = bytes(1920)
            aec.process.side_effect = lambda near, far: near
            codec = self.ac.AudioCodec(
                native_input=dict(device='hw:1,0', hw_rate=48000, period_ms=20, buffer_ms=80),
                native_output=dict(device='hw:2,0', period_ms=20, buffer_ms=60),
                prebuffer_ms=120,
                adaptive_prebuffer=True,
                aec_ref_delay_ms=100,
                **kwargs,
            )
        return codec

    def test_zero_restart_flush_and_gain_sync_and_mouth_batching(self):
        codec = self._make_codec()
        fake_out = FakeNativeOut()
        fake_in = FakeNativeIn(linked_out=fake_out)
        codec._native_out = fake_out
        codec.output_stream = fake_out
        codec._native_in = fake_in
        codec.input_stream = fake_in
        codec._running = True

        # 1. Scalar gain sync pushes float directly to C without Python PCM transform
        vol = Volume(SimpleNamespace(get=lambda: {'volume': 100, 'output_gain_db': 0}))
        codec.output_transform = aec_playback_transform(vol, 12.0, lambda: True, knee_volume=30)
        pcm = array.array('h', [1000, -1000] * 480).tobytes()
        codec._write_native_pcm(pcm, is_speech=True, generation=codec._pcm_generation)
        self.assertEqual(len(fake_out.gains), 1)
        self.assertAlmostEqual(fake_out.gains[0], 10 ** (-12.0 / 20.0), places=5)
        self.assertEqual(fake_out.writes[-1], (pcm, True, 0))

        # 2. Custom non-scalar output_transform resets C gain to 1.0 and transforms in Python
        codec.output_transform = lambda b: bytes(len(b))
        codec._write_native_pcm(pcm, is_speech=True, generation=codec._pcm_generation)
        self.assertEqual(fake_out.gains[-1], 1.0)
        self.assertEqual(fake_out.writes[-1], (bytes(len(pcm)), True, 0))

        # 3. Zero-restart flush clears C ring without abort/sleep/note_output_restart
        fake_out.st.audible_until_ns = time.monotonic_ns() + 50_000_000
        self.assertFalse(codec.is_playback_idle())
        reset_obs = Mock()
        codec.output_reset_observer = reset_obs
        codec.clear_play_queue(clear_pcm=True, reset_aec=False)
        self.assertEqual(fake_out.flushes, [1])
        self.assertFalse(codec._output_phase_changed)
        codec.aec.note_output_restart.assert_not_called()
        reset_obs.assert_called_once()
        self.assertTrue(codec.is_playback_idle())

        # 4. Contiguous 20ms mouth chunks coalesce into one 60ms observer call
        obs = Mock()
        codec.output_observer = obs
        chunk20 = b'\x10\x01' * 320
        fake_out.mouth_chunks = [(chunk20, 100.04), (chunk20, 100.06), (chunk20, 100.08)]
        codec._drain_native_mouth()
        obs.assert_called_once_with(chunk20 * 3, 16000, 100.04)

        # 5. Telemetry reports native_alsa backend and low latencies
        st = codec.playback_status()
        self.assertEqual(st['audio_backend'], 'native_alsa')
        self.assertEqual(st['output_latency_ms'], 40.0)
        self.assertEqual(st['input_latency_ms'], 20.0)
        self.assertEqual(st['output_hw_delay_ms'], 40.0)
        self.assertEqual(st['max_callback_gap_ms'], 21.2)
        self.assertEqual(st['max_input_callback_ms'], 0.18)

        codec.close()
        self.assertTrue(fake_in.closed)
        self.assertTrue(fake_out.closed)

    def test_native_capture_drains_far_and_enforces_after_playback(self):
        codec = self._make_codec()
        fake_out = FakeNativeOut()
        fake_in = FakeNativeIn(linked_out=fake_out)
        codec._native_out = fake_out
        codec.output_stream = fake_out
        codec._native_in = fake_in
        codec.input_stream = fake_in
        codec._running = True
        codec.aec_enabled = True
        codec.opus_encoder = Mock()
        codec.opus_encoder.encode.return_value = b'opus-frame'
        sent = []
        codec.on_audio_frame = sent.append

        now_ns = time.monotonic_ns()
        fake_out.st.audible_until_ns = now_ns + 50_000_000
        codec.set_capture_enabled(True, after_playback=now_ns / 1e9)
        self.assertGreaterEqual(codec._capture_after, (now_ns + 50_000_000) / 1e9 - 1e-6)

        raw = array.array('h', [500] * 960).tobytes()
        far_pcm = array.array('h', [300] * 320).tobytes()
        # Frame recorded BEFORE audible_until is dropped, while far reference still drains
        fake_out.far_chunks = [far_pcm]
        meta_early = InMeta(far_seq=3, adc_start_ns=now_ns + 10_000_000,
                            captured_ns=now_ns + 30_000_000, overruns=0, seq=1)
        fake_in.items.append((raw, meta_early))
        codec._capture_step_native(fake_in)
        self.assertEqual(sent, [])
        codec.aec.push_reference.assert_called_once_with(far_pcm)

        # Frame recorded AFTER audible_until passes AEC and encodes to Opus
        meta_ok = InMeta(far_seq=5, adc_start_ns=now_ns + 60_000_000,
                         captured_ns=now_ns + 80_000_000, overruns=0, seq=2)
        fake_in.items.append((raw, meta_ok))
        codec._capture_step_native(fake_in)
        self.assertEqual(sent, [b'opus-frame'])
        self.assertEqual(codec._aec_frames, 1)
        codec.close()

    def test_adaptive_prebuffer_bumps_on_starvation_and_decays_after_clean_turns(self):
        codec = self._make_codec()
        fake_out = FakeNativeOut()
        codec._native_out = fake_out
        codec.output_stream = fake_out
        codec._running = True
        self.assertEqual(codec.prebuffer_frames, 2)  # 120ms

        # Turn 1 suffers starvation -> bumps from 2 (120ms) to 3 (180ms)
        codec.write_opus(b'p1')
        codec.write_opus(b'p2')
        self.assertEqual(fake_out.opus_fed_calls[-1], True)
        fake_out.st.pcm_starvations = 1
        fake_out.st.last_starvation_ms = 95.0
        codec.stop_plc()
        self.assertEqual(codec.prebuffer_frames, 3)

        # Clean turn 2 -> stays at 3 (needs 2 consecutive clean turns)
        codec.clear_play_queue(clear_pcm=False, reset_aec=False)
        for _ in range(3):
            codec.write_opus(b'p')
        codec.stop_plc()
        self.assertEqual(codec.prebuffer_frames, 3)

        # Clean turn 3 -> decays back to 2 (120ms)
        codec.clear_play_queue(clear_pcm=False, reset_aec=False)
        for _ in range(3):
            codec.write_opus(b'p')
        codec.stop_plc()
        self.assertEqual(codec.prebuffer_frames, 2)

        # Native mode PLC threshold is 1 frame (60ms), NOT 2 frames (120ms):
        # 100ms queued after releasing a 2-frame prebuffer must NOT falsely trigger PLC.
        codec.clear_play_queue(clear_pcm=False, reset_aec=False)
        codec.opus_decoder = Mock()
        codec.opus_decoder.decode.return_value = b'\x00\x00' * 960
        codec.write_opus(b'p1')
        codec.write_opus(b'p2')
        fake_out.st.queued_samples = 1600  # 100ms @ 16kHz
        codec._maybe_plc_pad()
        codec.opus_decoder.decode.assert_not_called()
        self.assertFalse(codec._turn_starved)
        # Dropping below 60ms (e.g. 40ms = 640 samples) DOES trigger PLC.
        fake_out.st.queued_samples = 640
        codec._maybe_plc_pad()
        codec.opus_decoder.decode.assert_called_once_with(b'', 960)
        self.assertTrue(codec._turn_starved)
        codec.close()

    def test_restart_output_stream_detaches_and_relinks_input_safely(self):
        codec = self._make_codec()
        out1 = FakeNativeOut()
        out2 = FakeNativeOut(app_rate=24000)
        inp = FakeNativeIn(linked_out=out1)
        codec._native_out = out1
        codec.output_stream = out1
        codec._native_in = inp
        codec.input_stream = inp
        events = []
        orig_link = inp.set_linked_out
        def track_link(o):
            events.append(('link', o))
            orig_link(o)
        inp.set_linked_out = track_link
        orig_close = out1.close
        def track_close():
            events.append(('close_old', None))
            orig_close()
        out1.close = track_close

        def fake_open():
            events.append(('open_new', out2))
            return out2

        with patch.object(codec, '_open_native_output', side_effect=fake_open):
            codec._restart_output_stream()

        # Must detach before closing old (no UAF), and close old before opening new (no EBUSY).
        self.assertEqual(events, [('link', None), ('close_old', None), ('open_new', out2), ('link', out2)])
        self.assertIs(codec._native_out, out2)
        self.assertIs(inp.linked_out, out2)
        codec.close()

    def test_low_latency_dtln_aec_delay_bounds_vs_legacy(self):
        with patch('libs.dtln_aec.DtlnAecEngine'), \
             patch('libs.dtln_aec.GccPhatDelayTracker') as tracker:
            self.ac.LocalAEC(sample_rate=16000, frame_ms=60, ref_delay_ms=100)
            kw_low = tracker.call_args.kwargs
            self.assertEqual(kw_low['initial_delay_ms'], 100)
            self.assertEqual(kw_low['min_lag_ms'], 20.0)
            self.assertEqual(kw_low['max_lag_ms'], 1000.0)
            self.assertEqual(kw_low['safe_reset_cap_ms'], 100.0)

            self.ac.LocalAEC(sample_rate=16000, frame_ms=60, ref_delay_ms=600)
            kw_legacy = tracker.call_args.kwargs
            self.assertAlmostEqual(kw_legacy['min_lag_ms'], 456.0)
            self.assertEqual(kw_legacy['max_lag_ms'], 1000.0)
            self.assertEqual(kw_legacy['safe_reset_cap_ms'], 600.0)


class LowLatencySpeechMouthTest(unittest.TestCase):
    def test_low_latency_40ms_dac_lead_still_animates_jaw(self):
        now = 100.0
        sent = []
        pub = SpeechMouthPublisher(lambda body: (sent.append(body), {'ok': True})[1], clock=lambda: now)
        pub.begin(101)
        pcm = _sine_i16(300.0, 16000, 960, amp=15000.0).tobytes()
        # Native ALSA DAC lead is only 40 ms (< MOUTH_ADVANCE_S = 100 ms).
        pub.observe(pcm, 16000, now + 0.04)
        pub.process_once()
        self.assertEqual(len(sent), 1)
        pts = sent[0]['points']
        self.assertEqual(len(pts), 3)
        self.assertTrue(all(t >= now for t, _ in pts))
        self.assertGreater(pts[-1][1], MIN_DEGREES)

        # Simulate 15 ms HTTP IPC transit before SpeechMouthMotion receives points.
        controller = SimpleNamespace(mode='policy', mouth=MIN_DEGREES, pick_active=False, roulade_until=0)
        motion_now = [now + 0.015]
        motion = SpeechMouthMotion(controller, lambda s: True, clock=lambda: motion_now[0])
        res = motion.submit(101, 1, 1, pts)
        self.assertTrue(res['ok'])
        self.assertGreater(res['queued_points'], 0)
        status = {'enabled': True, 'fault_hold': False, 'recovery': {'phase': 'walk'},
                  'imu_ok': True, 'feedback_age_ms': 5.0, 'missing_joint_ids': []}
        motion_now[0] = now + 0.025
        motion.tick(status)
        self.assertGreater(controller.mouth, MIN_DEGREES)


if __name__ == '__main__':
    unittest.main()
