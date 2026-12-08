"""Tests for pure-C NEON DTLN-AEC 128, GCC-PHAT delay alignment, and playback wake routing."""
import importlib.util
import os
from pathlib import Path
import platform
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "python/vendor/luwu_os"
sys.path[:0] = [str(ROOT / "python"), str(VENDOR), str(VENDOR / "apps/voice_chat")]

HAS_DTLN_BIN = (
    (platform.system() == "Linux" and platform.machine() in ("aarch64", "arm64"))
    or (platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"))
)


def _ensure_audio_deps_or_stub():
    """Allow importing audio_codec/application on dev macOS without system libopus."""
    try:
        import opuslib  # noqa: F401
    except Exception:
        fake_opus = SimpleNamespace(
            APPLICATION_AUDIO=2049,
            Encoder=Mock,
            Decoder=Mock,
            OpusError=RuntimeError,
        )
        sys.modules["opuslib"] = fake_opus
    try:
        import sounddevice  # noqa: F401
    except Exception:
        sys.modules["sounddevice"] = SimpleNamespace(
            RawInputStream=Mock,
            RawOutputStream=Mock,
            InputStream=Mock,
            CallbackFlags=Mock,
            default=SimpleNamespace(device=(None, None)),
        )
    try:
        import paho.mqtt.client  # noqa: F401
    except Exception:
        paho = ModuleType("paho")
        mqtt = ModuleType("paho.mqtt")
        client = ModuleType("paho.mqtt.client")
        client.Client = Mock
        client.CallbackAPIVersion = SimpleNamespace(VERSION2=2)
        paho.mqtt = mqtt
        mqtt.client = client
        sys.modules["paho"] = paho
        sys.modules["paho.mqtt"] = mqtt
        sys.modules["paho.mqtt.client"] = client
    try:
        from Crypto.Cipher import AES  # noqa: F401
    except Exception:
        crypto = ModuleType("Crypto")
        cipher = ModuleType("Crypto.Cipher")
        aes = ModuleType("Crypto.Cipher.AES")
        aes.MODE_CTR = 6
        aes.new = Mock
        util = ModuleType("Crypto.Util")
        counter = ModuleType("Crypto.Util.Counter")
        counter.new = Mock
        cipher.AES = aes
        util.Counter = counter
        crypto.Cipher = cipher
        crypto.Util = util
        sys.modules["Crypto"] = crypto
        sys.modules["Crypto.Cipher"] = cipher
        sys.modules["Crypto.Cipher.AES"] = aes
        sys.modules["Crypto.Util"] = util
        sys.modules["Crypto.Util.Counter"] = counter


@unittest.skipUnless(HAS_DTLN_BIN, "Prebuilt libdtln_aec available on Linux/macOS ARM64")
class DtlnAecEngineTest(unittest.TestCase):
    def test_silence_bypass_hangover_and_idempotent_close(self):
        from libs.dtln_aec import DtlnAecEngine, MODE_W8A8

        eng = DtlnAecEngine(sample_rate=16000, mode=MODE_W8A8, hangover_ms=180.0)
        try:
            self.assertTrue(eng.has_neon)
            t = np.arange(960, dtype=np.float32) / 16000.0
            speech = np.rint(np.sin(2 * np.pi * 440 * t) * 8000.0).astype("<i2").tobytes()
            silence = bytes(960 * 2)

            # With zero far-end from startup, engine bypasses with bit-identical pass-through.
            self.assertEqual(eng.process_pcm16(speech, silence), speech)
            self.assertFalse(eng.active)

            # Active far-end activates DTLN-AEC.
            far_tone = np.rint(np.sin(2 * np.pi * 300 * t) * 12000.0).astype("<i2").tobytes()
            out_active = eng.process_pcm16(speech, far_tone)
            self.assertEqual(len(out_active), len(speech))
            self.assertTrue(eng.active)

            # Hangover lasts 180 ms (3 blocks of 60 ms), then cleanly exits and resets.
            for idx in range(3):
                out_h = eng.process_pcm16(speech, silence)
                self.assertEqual(len(out_h), len(speech))
                if idx < 2:
                    self.assertTrue(eng.active)
            self.assertFalse(eng.active)
            # Next silent-far block is pure bit-exact bypass again.
            self.assertEqual(eng.process_pcm16(speech, silence), speech)
        finally:
            eng.close()
            eng.close()  # Idempotent.
        # Post-close calls degrade safely to pass-through without crashing.
        self.assertEqual(eng.process_pcm16(b"\x01\x00" * 16, b"\x02\x00" * 16), b"\x01\x00" * 16)

    def test_gcc_phat_locks_delayed_echo_and_resists_doubletalk(self):
        from libs.dtln_aec import GccPhatDelayTracker

        sr = 16000
        rng = np.random.default_rng(1234)
        # Colored speech-like excitation over 5 seconds.
        raw_far = rng.normal(0.0, 0.2, sr * 5).astype(np.float32)
        raw_far = np.convolve(raw_far, np.ones(5, dtype=np.float32) / 5.0, mode="same")

        for true_delay_ms in (500.0, 880.0):
            with self.subTest(true_delay_ms=true_delay_ms):
                delay_samp = int(round(true_delay_ms * sr / 1000.0))
                near = np.zeros_like(raw_far)
                near[delay_samp:] = 0.6 * raw_far[:-delay_samp]
                # Add uncorrelated near-end disturbance in the second half.
                near[sr * 3 :] += rng.normal(0.0, 0.25, sr * 2).astype(np.float32)

                tracker = GccPhatDelayTracker(sample_rate=sr, initial_delay_ms=300.0)
                ref_ring = np.zeros(int(sr * 2.2), dtype=np.float32)
                chunk = 960
                for pos in range(0, len(raw_far) - chunk, chunk):
                    ref_ring[:-chunk] = ref_ring[chunk:]
                    ref_ring[-chunk:] = raw_far[pos : pos + chunk]
                    if tracker.push_near(near[pos : pos + chunk]):
                        tracker.check(ref_ring)
                self.assertTrue(tracker.locked)
                self.assertAlmostEqual(tracker.estimated_delay_ms, true_delay_ms, delta=3.0)
                expected_eff = int(round((tracker.estimated_delay_ms - tracker.causal_lead_ms) * sr / 1000.0))
                self.assertEqual(tracker.effective_delay_samples, expected_eff)

    def test_local_aec_dtln_ring_alignment_and_echo_cancellation(self):
        _ensure_audio_deps_or_stub()
        from audio_codec import LocalAEC

        sr = 16000
        chunk = 960
        with patch.dict(os.environ, {"XIAOZHI_AEC_BACKEND": "dtln"}):
            aec = LocalAEC(sample_rate=sr, frame_ms=60, ref_delay_ms=200)
        try:
            self.assertTrue(aec.available)
            self.assertEqual(aec.backend, "dtln_aec")
            self.assertFalse(aec.supports_wake_aec)

            # Simulate 600 ms hardware round-trip lag using real repo speech asset.
            with wave.open(str(ROOT / "python/assets/speaker-test.wav"), "rb") as wf:
                raw48 = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
            far_sig = np.concatenate([raw48[::3], raw48[::3]]).astype(np.float32)
            lag_samp = int(0.600 * sr)
            near_sig = np.zeros_like(far_sig)
            near_sig[lag_samp:] = 0.7 * far_sig[:-lag_samp]

            far_i16 = np.clip(np.rint(far_sig * 32767.0), -32768, 32767).astype("<i2")
            near_i16 = np.clip(np.rint(near_sig * 32767.0), -32768, 32767).astype("<i2")

            cleaned_chunks = []
            for pos in range(0, len(far_i16) - chunk, chunk):
                aec.push_reference(far_i16[pos : pos + chunk].tobytes())
                ref_aligned = aec.pop_reference(chunk // aec.sub_frame_size)
                out = aec.process(near_i16[pos : pos + chunk].tobytes(), ref_aligned)
                cleaned_chunks.append(np.frombuffer(out, dtype="<i2").astype(np.float32) / 32768.0)

            self.assertTrue(aec.delay_locked)
            self.assertAlmostEqual(aec.estimated_delay_ms, 600.0, delta=5.0)
            cleaned = np.concatenate(cleaned_chunks)
            sl = slice(int(2.0 * sr), len(cleaned))
            raw_rms = float(np.sqrt(np.mean(near_sig[sl] ** 2)))
            out_rms = float(np.sqrt(np.mean(cleaned[sl] ** 2)))
            att_db = 20.0 * np.log10(raw_rms / max(out_rms, 1e-9))
            self.assertGreater(att_db, 20.0, f"Expected strong echo attenuation after auto-lock, got {att_db:.2f} dB")

            # clear() wipes ring history, resets LSTM states, and unlocks delay capped
            # to a causal-safe prior so an ALSA phase jump on the next turn never starts late.
            aec.clear()
            self.assertFalse(aec.delay_locked)
            self.assertLessEqual(aec.estimated_delay_ms, 560.0)
            self.assertEqual(aec.pop_reference(6), bytes(chunk * 2))
        finally:
            aec.close()

    def test_gcc_phat_fast_relocks_after_clear_and_alsa_phase_jump(self):
        from libs.dtln_aec import GccPhatDelayTracker

        sr = 16000
        rng = np.random.default_rng(2026)
        raw_far = rng.normal(0.0, 0.25, sr * 4).astype(np.float32)
        raw_far = np.convolve(raw_far, np.ones(5, dtype=np.float32) / 5.0, mode="same")

        tracker = GccPhatDelayTracker(sample_rate=sr, initial_delay_ms=560.0)
        # First turn locks at 715 ms (high ALSA phase).
        lag1 = int(round(0.715 * sr))
        near1 = np.zeros_like(raw_far)
        near1[lag1:] = 0.6 * raw_far[:-lag1]
        ring = np.zeros(int(sr * 2.2), dtype=np.float32)
        chunk = 960
        for pos in range(0, int(sr * 2.0), chunk):
            ring[:-chunk] = ring[chunk:]
            ring[-chunk:] = raw_far[pos : pos + chunk]
            if tracker.push_near(near1[pos : pos + chunk]):
                tracker.check(ring)
        self.assertTrue(tracker.locked)
        self.assertAlmostEqual(tracker.estimated_delay_ms, 715.0, delta=3.0)

        # Simulate interrupt -> clear(): unlocks and caps delay to <= 560 ms (causal for 590 ms).
        tracker.reset_window(keep_lock=False)
        self.assertFalse(tracker.locked)
        self.assertLessEqual(tracker.estimated_delay_ms, 560.0)
        self.assertLessEqual(tracker.effective_delay_samples, int(0.520 * sr))

        # Next turn starts with ALSA restarted at a much lower phase (590 ms);
        # must fast-lock within <= 0.48 s after echo arrival.
        lag2 = int(round(0.590 * sr))
        near2 = np.zeros_like(raw_far)
        near2[lag2:] = 0.6 * raw_far[:-lag2]
        ring.fill(0.0)
        locked_at_ms = None
        for pos in range(0, int(sr * 1.6), chunk):
            ring[:-chunk] = ring[chunk:]
            ring[-chunk:] = raw_far[pos : pos + chunk]
            if tracker.push_near(near2[pos : pos + chunk]):
                updated, _, _ = tracker.check(ring)
                if updated and tracker.locked and locked_at_ms is None:
                    locked_at_ms = (pos + chunk) * 1000.0 / sr
        self.assertTrue(tracker.locked)
        self.assertAlmostEqual(tracker.estimated_delay_ms, 590.0, delta=3.0)
        self.assertIsNotNone(locked_at_ms)
        self.assertLessEqual(locked_at_ms - 590.0, 480.0)

        # Mid-session sudden phase jump (590 ms -> 735 ms) also re-locks cleanly.
        lag3 = int(round(0.735 * sr))
        near3 = np.zeros_like(raw_far)
        near3[lag3:] = 0.6 * raw_far[:-lag3]
        ring.fill(0.0)
        for pos in range(0, int(sr * 2.0), chunk):
            ring[:-chunk] = ring[chunk:]
            ring[-chunk:] = raw_far[pos : pos + chunk]
            if tracker.push_near(near3[pos : pos + chunk]):
                tracker.check(ring)
        self.assertAlmostEqual(tracker.estimated_delay_ms, 735.0, delta=3.0)


class DtlnPlaybackRoutingTest(unittest.TestCase):
    def test_dtln_playback_feeds_raw_wake_audio_and_skips_aec_when_barge_in_off(self):
        _ensure_audio_deps_or_stub()
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"LUWU_ROOT": str(VENDOR), "DUCK_VOICE_STATE_DIR": tmpdir}):
            from application import Application, DeviceState
            from audio_codec import AudioCodec

            for auto_interrupt in (False, True):
                with self.subTest(auto_interrupt=auto_interrupt):
                    fake_aec = Mock(
                        available=True,
                        backend="dtln_aec",
                        supports_wake_aec=False,
                        sub_frame_size=160,
                        estimated_delay_ms=520.0,
                    )
                    fake_aec.pop_reference.return_value = bytes(960 * 2)
                    # Mark AEC output by shifting every sample by +100.
                    fake_aec.process.side_effect = lambda near, far: (
                        np.frombuffer(near, dtype="<i2") + 100
                    ).astype("<i2").tobytes()

                    with patch("audio_codec.LocalAEC", return_value=fake_aec), \
                         patch("audio_codec.opuslib.Encoder") as enc_cls, \
                         patch("audio_codec.opuslib.Decoder"):
                        codec = AudioCodec()
                        enc_cls.return_value.encode.side_effect = lambda pcm, n: pcm[:2]
                    try:
                        app = Application(
                            dict(
                                enable_wakeword=True,
                                enable_robot=False,
                                enable_camera=False,
                                enable_aec=auto_interrupt,
                                ambient_sound={"enabled": False},
                                wakeword={"shared_capture": True, "interrupt_playback": True},
                            )
                        )
                        app.audio = codec
                        app.audio.aec_enabled = auto_interrupt
                        app.wakeword = Mock(_running=True)
                        app.audio.open_input = Mock()
                        app.audio.clear_play_queue = Mock()

                        # Enter SPEAKING: non-barge-in never enables wake_echo_cancel or runs DTLN-AEC.
                        app._set_state(DeviceState.SPEAKING)
                        self.assertFalse(codec.wake_echo_cancel)
                        self.assertEqual(app._capture_can_send(), auto_interrupt)

                        # Run one capture frame through AudioCodec._capture_loop.
                        wake_received = []
                        sent_opus = []
                        codec.on_chat_wake_audio = lambda pcm, *_: wake_received.append(
                            int.from_bytes(pcm[:2], "little", signed=True)
                        )
                        codec.on_audio_frame = lambda opus: (
                            sent_opus.append(int.from_bytes(opus, "little", signed=True)),
                            setattr(codec, "_running", False),
                        )
                        codec._running = True
                        codec._capture_enabled = True
                        codec.input_stream = Mock()
                        raw = (50).to_bytes(2, "little", signed=True) * 960
                        codec._input_callback(raw, 960, None, None)
                        codec._capture_loop()

                        # Wake sink ALWAYS receives raw pre-AEC audio (50) so continuous
                        # music/TTS double-talk never erases the local wake word.
                        self.assertEqual(wake_received, [50])
                        if auto_interrupt:
                            fake_aec.process.assert_called_once()
                            self.assertEqual(sent_opus, [150])
                        else:
                            fake_aec.process.assert_not_called()
                            fake_aec.track_idle_input.assert_called_once_with(960)
                            self.assertEqual(sent_opus, [50])

                            # Hot-enabling barge-in mid-playback smoothly calibrates and runs AEC.
                            with patch.object(app, "_save_aec_state"):
                                app.mcp_set_aec(True)
                            codec._running = True
                            codec._input_callback(raw, 960, None, None)
                            codec._capture_loop()
                            fake_aec.calibrate.assert_called_once_with(clear_history=False)
                            fake_aec.process.assert_called_once()
                            self.assertEqual(wake_received, [50, 50])
                            self.assertEqual(sent_opus, [50, 150])

                        self.assertEqual(codec.capture_status()["aec_backend"], "dtln_aec")
                        self.assertEqual(codec.capture_status()["aec_delay_ms"], 520.0)

                        # Return to IDLE: wake_echo_cancel cleared, on_chat_wake_audio detached.
                        app._set_state(DeviceState.IDLE)
                        self.assertFalse(codec.wake_echo_cancel)
                        self.assertIsNone(codec.on_chat_wake_audio)
                    finally:
                        codec.close()

    def test_duck_voice_config_enables_local_aec_by_default_and_persists_user_toggle(self):
        from voice_config import VoiceConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "voice_config.json"
            cfg = VoiceConfig(cfg_path)
            self.assertTrue(cfg.get()["enable_aec"])
            cfg.update({"enable_aec": False})
            self.assertFalse(VoiceConfig(cfg_path).get()["enable_aec"])
            cfg.update({"enable_aec": True})
            self.assertTrue(VoiceConfig(cfg_path).get()["enable_aec"])

    def test_gcc_phat_min_lag_rejects_low_lag_false_peaks_and_resists_single_jitter(self):
        from libs.dtln_aec import GccPhatDelayTracker, estimate_gcc_phat_delay_ms

        sr = 16000
        rng = np.random.default_rng(77)
        raw_far = rng.normal(0.0, 0.25, sr * 3).astype(np.float32)
        raw_far = np.convolve(raw_far, np.ones(5, dtype=np.float32) / 5.0, mode="same")

        # True echo at 650 ms plus a spurious correlated artifact at 20 ms.
        lag_true = int(0.650 * sr)
        lag_false = int(0.020 * sr)
        near = np.zeros_like(raw_far)
        near[lag_true:] += 0.5 * raw_far[:-lag_true]
        near[lag_false:] += 0.9 * raw_far[:-lag_false]

        d_unfiltered, _ = estimate_gcc_phat_delay_ms(near[-int(0.42 * sr) :], raw_far, sr, min_lag_ms=0.0)
        self.assertAlmostEqual(d_unfiltered, 20.0, delta=3.0)

        d_filtered, psr = estimate_gcc_phat_delay_ms(near[-int(0.42 * sr) :], raw_far, sr, min_lag_ms=150.0)
        self.assertAlmostEqual(d_filtered, 650.0, delta=3.0)
        self.assertGreater(psr, 12.0)

        # Once locked at 650 ms, transient ±60 ms USB/music jitter checks must not bounce the lock.
        tracker = GccPhatDelayTracker(sample_rate=sr, initial_delay_ms=560.0, min_lag_ms=150.0)
        tracker.estimated_delay_ms = 650.0
        tracker.locked = True
        # Marginal periodic-music PSR (12.5) never shifts a locked delay.
        for _ in range(5):
            with patch("libs.dtln_aec.estimate_gcc_phat_delay_ms", return_value=(710.0, 12.5)):
                updated, delay_ms, _ = tracker.check(raw_far)
            self.assertFalse(updated)
            self.assertEqual(delay_ms, 650.0)
        # Up to 3 consecutive ±60 ms bursts even at PSR=16.0 do not bounce the lock.
        for _ in range(3):
            with patch("libs.dtln_aec.estimate_gcc_phat_delay_ms", return_value=(590.0, 16.0)):
                updated, delay_ms, _ = tracker.check(raw_far)
            self.assertFalse(updated)
            self.assertEqual(delay_ms, 650.0)
        # A 4th consecutive sustained check at PSR=16.0 tracks smoothly.
        with patch("libs.dtln_aec.estimate_gcc_phat_delay_ms", return_value=(590.0, 16.0)):
            updated, delay_ms, _ = tracker.check(raw_far)
        self.assertTrue(updated)
        self.assertAlmostEqual(delay_ms, 590.0, delta=1.0)

    def test_output_stall_watchdog_triggers_observer_and_avoids_stop_deadlock(self):
        _ensure_audio_deps_or_stub()
        from audio_codec import AudioCodec

        with patch("audio_codec.LocalAEC"), \
             patch("audio_codec.opuslib.Encoder"), \
             patch("audio_codec.opuslib.Decoder"):
            codec = AudioCodec()
        stalls = []
        codec.on_output_stall = stalls.append
        codec.output_stall_timeout_s = 2.5
        codec._running = True
        codec.output_stream = Mock()
        codec._output_started_at = 100.0
        codec._last_output_at = 100.0

        with patch("audio_codec.time.monotonic", return_value=101.0):
            codec._check_output_stall()
            self.assertEqual(stalls, [])
            self.assertFalse(codec.playback_status()["output_stalled"])

        with patch("audio_codec.time.monotonic", return_value=103.0):
            codec._check_output_stall()
            codec._check_output_stall()  # Fires only once while wedged.
            self.assertEqual(len(stalls), 1)
            self.assertGreaterEqual(stalls[0], 2500.0)
            self.assertTrue(codec.playback_status()["output_stalled"])

        # close() must NOT call output_stream.stop() once stalled (PortAudio pthread_join hangs).
        stream = codec.output_stream
        codec.close()
        stream.stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
