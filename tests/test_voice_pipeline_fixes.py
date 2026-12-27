import asyncio
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import time
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / "python"
VENDOR = PYTHON / "vendor" / "luwu_os"
VOICE_CHAT = VENDOR / "apps" / "voice_chat"
_TEST_STATE_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("LUWU_ROOT", str(VENDOR))
os.environ.setdefault("DUCK_VOICE_STATE_DIR", _TEST_STATE_DIR.name)
for p in (PYTHON, VENDOR, VOICE_CHAT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _ensure_stubs():
    """Install lightweight stubs only for optional native/network deps absent on host."""
    if "opuslib" not in sys.modules:
        mod = types.ModuleType("opuslib")
        mod.APPLICATION_VOIP = 2048
        mod.APPLICATION_AUDIO = 2049

        class OpusError(Exception):
            pass

        class _Enc:
            def __init__(self, *a, **kw):
                pass

            def encode(self, pcm, frames):
                return b"\x01\x02"

        class _Dec:
            def __init__(self, *a, **kw):
                pass

            def decode(self, data, frames):
                return bytes(frames * 2)

        mod.OpusError = OpusError
        mod.Encoder = _Enc
        mod.Decoder = _Dec
        sys.modules["opuslib"] = mod
    if "sounddevice" not in sys.modules:
        sd = types.ModuleType("sounddevice")
        sd.RawInputStream = Mock
        sd.RawOutputStream = Mock
        sd.query_devices = Mock(return_value=[])
        sys.modules["sounddevice"] = sd
    if "paho" not in sys.modules:
        paho = types.ModuleType("paho")
        paho_mqtt = types.ModuleType("paho.mqtt")
        paho_client = types.ModuleType("paho.mqtt.client")
        paho_client.MQTT_ERR_SUCCESS = 0
        paho_client.Client = Mock
        paho_mqtt.client = paho_client
        paho.mqtt = paho_mqtt
        sys.modules["paho"] = paho
        sys.modules["paho.mqtt"] = paho_mqtt
        sys.modules["paho.mqtt.client"] = paho_client
    if "Crypto" not in sys.modules:
        crypto = types.ModuleType("Crypto")
        cipher = types.ModuleType("Crypto.Cipher")
        util = types.ModuleType("Crypto.Util")
        aes = types.ModuleType("Crypto.Cipher.AES")
        aes.MODE_CTR = 6
        aes.new = Mock()
        counter = types.ModuleType("Crypto.Util.Counter")
        counter.new = Mock()
        cipher.AES = aes
        util.Counter = counter
        crypto.Cipher = cipher
        crypto.Util = util
        sys.modules["Crypto"] = crypto
        sys.modules["Crypto.Cipher"] = cipher
        sys.modules["Crypto.Cipher.AES"] = aes
        sys.modules["Crypto.Util"] = util
        sys.modules["Crypto.Util.Counter"] = counter


def _make_app(config=None):
    _ensure_stubs()
    from application import Application, DeviceState

    cfg = {
        "enable_wakeword": True,
        "enable_robot": False,
        "enable_camera": False,
        "enable_aec": True,
        "ambient_sound": {"enabled": False},
        "wakeword": {"shared_capture": True, "interrupt_playback": True},
        "speaking_no_audio_timeout_s": 0.15,
    }
    if config:
        cfg.update(config)
    app = Application(cfg)
    app.loop = asyncio.get_running_loop()
    app.audio = Mock(
        aec_enabled=bool(cfg.get("enable_aec", True)),
        wake_echo_cancel=False,
        on_idle_audio=None,
        on_chat_wake_audio=None,
        aec=SimpleNamespace(available=True, backend="dtln_aec", supports_wake_aec=False),
    )
    app.audio.is_playback_idle.return_value = True
    app.wakeword = Mock(_running=True)
    app.protocol = Mock(session_id="chan-session-1")
    app.protocol.is_audio_channel_opened.return_value = True
    app.protocol.send_start_listening = AsyncMock(return_value=True)
    app.protocol.send_stop_listening = AsyncMock(return_value=True)
    app.protocol.close_audio_channel = AsyncMock(return_value=None)
    app.keep_listening = True
    return app, DeviceState


class SpeakingWatchdogAndStateTest(unittest.IsolatedAsyncioTestCase):
    async def test_speaking_no_audio_watchdog_recovers_to_listening(self):
        app, DeviceState = _make_app({"speaking_no_audio_timeout_s": 0.12})
        try:
            app._set_state(DeviceState.LISTENING)
            app._handle_tts({"state": "start"})
            self.assertEqual(app.state, DeviceState.SPEAKING)
            # Zero incoming audio and playback stays idle -> should auto-recover.
            await asyncio.sleep(0.32)
            self.assertEqual(app.state, DeviceState.LISTENING)
            app.protocol.send_start_listening.assert_awaited()
        finally:
            app._cancel_listen_timeout()
            app._cancel_speaking_timeout()

    async def test_speaking_watchdog_waits_during_active_playback_and_mcp(self):
        app, DeviceState = _make_app({"speaking_no_audio_timeout_s": 0.12})
        try:
            app._set_state(DeviceState.LISTENING)
            app.audio.is_playback_idle.return_value = False
            app._handle_tts({"state": "start"})
            await asyncio.sleep(0.26)
            self.assertEqual(app.state, DeviceState.SPEAKING)

            # Playback becomes idle, but an MCP tool is in flight -> still must not fire.
            app.audio.is_playback_idle.return_value = True
            app._mcp_inflight = 1
            await asyncio.sleep(0.26)
            self.assertEqual(app.state, DeviceState.SPEAKING)

            # Once MCP finishes and playback stays idle with no audio -> recovers cleanly.
            app._mcp_inflight = 0
            app._last_tts_audio_at = time.monotonic()
            await asyncio.sleep(0.28)
            self.assertEqual(app.state, DeviceState.LISTENING)
        finally:
            app._cancel_listen_timeout()
            app._cancel_speaking_timeout()

    async def test_full_duplex_barge_in_preserves_dtln_aec_reference(self):
        app, DeviceState = _make_app({"speaking_no_audio_timeout_s": 0})
        try:
            app._set_state(DeviceState.SPEAKING)
            app.audio.clear_play_queue.reset_mock()

            # Server abort packet while DTLN-AEC active -> must keep echo tail (reset_aec=False).
            app._stop_tts_from_server()
            self.assertEqual(app.state, DeviceState.LISTENING)
            for call in app.audio.clear_play_queue.call_args_list:
                self.assertEqual(call.kwargs.get("reset_aec"), False)

            # STT during SPEAKING with DTLN-AEC -> also reset_aec=False.
            app.aborted = False
            app._set_state(DeviceState.SPEAKING)
            app.audio.clear_play_queue.reset_mock()
            app._on_incoming_json({"type": "stt", "text": "停一下"})
            app.audio.clear_play_queue.assert_called_once_with(reset_aec=False)

            # Legacy non-DTLN AEC -> preserves legacy reset_aec=True on barge-in.
            app.audio.aec = SimpleNamespace(available=True, backend="webrtc_aec3", supports_wake_aec=False)
            app.audio.clear_play_queue.reset_mock()
            app._on_incoming_json({"type": "stt", "text": "换一首"})
            app.audio.clear_play_queue.assert_called_once_with(reset_aec=True)
        finally:
            app._cancel_listen_timeout()
            app._cancel_speaking_timeout()

    async def test_status_callback_updates_on_connecting_listening_and_speaking(self):
        app, DeviceState = _make_app({"speaking_no_audio_timeout_s": 0})
        events = []
        app.status_callback = lambda state, text: events.append((state, text))
        try:
            app._set_state(DeviceState.CONNECTING)
            app._set_state(DeviceState.LISTENING)
            app._set_state(DeviceState.SPEAKING)
            self.assertEqual(
                events,
                [
                    (DeviceState.CONNECTING, "连接中"),
                    (DeviceState.LISTENING, "聆听中"),
                    (DeviceState.SPEAKING, "播报中"),
                ],
            )
        finally:
            app._cancel_listen_timeout()
            app._cancel_speaking_timeout()

    async def test_concurrent_start_chat_does_not_reattach_idle_wakeword(self):
        app, DeviceState = _make_app({"speaking_no_audio_timeout_s": 0})
        app.audio.on_idle_audio = None
        async with app._chat_start_lock:
            await app.start_chat(wake_word="小鸭")
            self.assertIsNone(app.audio.on_idle_audio)

    async def test_goodbye_channel_close_drains_farewell_tts_before_idle(self):
        import threading
        app, DeviceState = _make_app({"speaking_no_audio_timeout_s": 0})
        app.protocol.is_audio_channel_opened.return_value = True
        app.protocol.session_id = "chan-1"
        drain_release = threading.Event()
        idle_flag = [False]
        app.audio.is_playback_idle = Mock(side_effect=lambda: idle_flag[0])

        def wait_done(timeout=30.0):
            drain_release.wait(2.0)
            idle_flag[0] = True
            return True

        app.audio.wait_playback_done = Mock(side_effect=wait_done)
        try:
            app._set_state(DeviceState.SPEAKING)
            app._tts_generation = 10
            app.audio.clear_play_queue.reset_mock()

            # Server sends tts:stop followed 12ms later by goodbye (channel close)
            # while ~1s of farewell TTS audio is still draining in the playback ring.
            app._handle_tts({"state": "stop", "session_id": "chan-1"})
            app.protocol.is_audio_channel_opened.return_value = False
            await app._on_audio_channel_closed()

            # Must NOT cut off the farewell or clear_play_queue immediately!
            self.assertEqual(app.state, DeviceState.SPEAKING)
            app.audio.clear_play_queue.assert_not_called()
            app.audio.set_capture_enabled.assert_called_with(False)
            await asyncio.sleep(0.02)
            self.assertEqual(app.audio.wait_playback_done.call_count, 1)

            # Once playback finishes draining, app cleanly transitions to IDLE.
            drain_release.set()
            for _ in range(50):
                if app.state == DeviceState.IDLE:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(app.state, DeviceState.IDLE)
            self.assertEqual(app.audio.clear_play_queue.call_count, 1)
        finally:
            drain_release.set()
            app._cancel_listen_timeout()
            app._cancel_speaking_timeout()


class ProtocolIdleTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_is_audio_channel_opened_schedules_close_and_notifies_app(self):
        _ensure_stubs()
        from mqtt_udp_protocol import CHANNEL_IDLE_TIMEOUT_S, MqttUdpProtocol

        loop = asyncio.get_running_loop()
        proto = MqttUdpProtocol({}, loop)
        proto._udp_channel_open = True
        transport = Mock()
        proto._transport = transport
        proto._last_incoming_time = time.time() - (CHANNEL_IDLE_TIMEOUT_S + 5.0)
        closed = AsyncMock()
        proto.on_audio_channel_closed = closed

        self.assertFalse(proto.is_audio_channel_opened())
        # Second call before coroutine runs must not schedule a duplicate close.
        self.assertFalse(proto.is_audio_channel_opened())
        await asyncio.sleep(0.05)

        transport.close.assert_called_once()
        self.assertIsNone(proto._transport)
        closed.assert_awaited_once()
        self.assertFalse(proto._udp_channel_open)


class AudioCodecAndAecRaceTest(unittest.TestCase):
    def test_dtln_clear_racing_with_delay_estimate_discards_stale_lock(self):
        _ensure_stubs()
        from audio_codec import LocalAEC
        from libs.dtln_aec import GccPhatDelayTracker

        aec = LocalAEC.__new__(LocalAEC)
        aec.sample_rate = 16000
        aec.frame_ms = 60
        aec.ref_delay_ms = 560
        aec.frame_size = 960
        aec.sub_frame_size = 160
        aec._ref_lock = __import__("threading").Lock()
        aec._delay_lock = __import__("threading").Lock()
        aec._delay_generation = 0
        aec._destroyed = False
        aec._backend = "dtln_aec"
        aec._dtln_ref_ring = np.ones(16000, dtype=np.int16) * 500
        aec._dtln_write_pos = 16000
        aec._dtln_read_pos = 0
        aec._dtln_in_pos = 0
        aec._dtln_delta_hist = __import__("collections").deque(maxlen=16)
        aec._dtln_delta_skip = 0
        aec._dtln_read_anchored = True
        aec._dtln_engine = Mock()
        aec._dtln_engine.process_pcm16.side_effect = lambda near, far: near
        tracker = GccPhatDelayTracker(sample_rate=16000, initial_delay_ms=520.0, check_interval_ms=100.0)
        tracker._samples_since_check = tracker._check_interval_samples - 960

        # Simulate another thread calling aec.clear() while estimate() is in progress!
        def racy_estimate(near_snap, ref_f32):
            aec.clear()
            return 740.0, 22.0

        tracker.estimate = racy_estimate
        aec._dtln_delay = tracker

        near = (np.ones(960, dtype="<i2") * 100).tobytes()
        far = (np.ones(960, dtype="<i2") * 100).tobytes()
        aec.process(near, far)

        # Because clear() incremented _delay_generation during estimate(),
        # the stale 740 ms lock MUST NOT be applied.
        self.assertFalse(tracker.locked)
        self.assertAlmostEqual(tracker.estimated_delay_ms, 520.0, delta=0.1)

    def test_clear_play_queue_completes_cleanup_when_output_abort_raises(self):
        _ensure_stubs()
        from audio_codec import AudioCodec

        fake_aec = Mock(available=False, backend=None, sub_frame_size=160)
        with patch("audio_codec.LocalAEC", return_value=fake_aec):
            codec = AudioCodec()
        try:
            codec._running = True
            codec._audible_until = time.monotonic() + 5.0
            codec._opus_fed = True
            codec._prebuf = [b"x"]
            codec._plc_count = 3
            codec.output_stream = Mock()
            codec.output_stream.abort.side_effect = RuntimeError("PortAudio transient error")

            # Must not raise, and must still reset all playback state.
            codec.clear_play_queue()
            self.assertEqual(codec._audible_until, 0.0)
            self.assertFalse(codec._opus_fed)
            self.assertIsNone(codec._prebuf)
            self.assertEqual(codec._plc_count, 0)
            self.assertTrue(codec.is_playback_idle())
        finally:
            codec.close()

    def test_clear_play_queue_disarms_plc_during_output_abort_sleep(self):
        _ensure_stubs()
        from audio_codec import AudioCodec

        fake_aec = Mock(available=False, backend=None, sub_frame_size=160)
        with patch("audio_codec.LocalAEC", return_value=fake_aec):
            codec = AudioCodec()
        try:
            codec._running = True
            codec._opus_fed = True
            codec._audible_until = time.monotonic() + 5.0
            codec._prebuf = None
            codec._plc_stopped = False
            codec._plc_count = 0

            # Simulate _play_loop waking up and running _maybe_plc_pad() RIGHT
            # inside output_stream.abort() / sleep(0.03) during an interrupt!
            def abort_while_plc_runs():
                codec._maybe_plc_pad()

            codec.output_stream = Mock()
            codec.output_stream.abort.side_effect = abort_while_plc_runs

            codec.clear_play_queue(reset_aec=False)
            # Ghost PLC must NOT have been injected, and playback MUST be idle.
            self.assertEqual(len(codec._play_pcm_buf), 0)
            self.assertTrue(codec.is_playback_idle())
        finally:
            codec.close()

    def test_gcc_phat_fast_downward_relock_rescues_noncausal_drop(self):
        from libs.dtln_aec import GccPhatDelayTracker

        tracker = GccPhatDelayTracker(sample_rate=16000, initial_delay_ms=560.0)
        # Lock at 680 ms first.
        updated, delay, _ = tracker.apply_measurement(680.0, 22.0)
        self.assertTrue(updated)
        self.assertTrue(tracker.locked)
        self.assertAlmostEqual(delay, 680.0, delta=0.1)

        # True delay drops by 80 ms to 600 ms (non-causal risk!) with strong PSR -> must relock in 1 check!
        updated, delay, _ = tracker.apply_measurement(600.0, 20.0)
        self.assertTrue(updated)
        self.assertAlmostEqual(delay, 600.0, delta=0.1)

        # Upward 80 ms jump with same PSR (< 130 ms fast_relock_jump_ms) must NOT single-shot jump!
        updated, delay, _ = tracker.apply_measurement(680.0, 20.0)
        self.assertFalse(updated)
        self.assertAlmostEqual(delay, 600.0, delta=0.1)

    def test_wakeword_progressive_warmup_bounds_embeds_per_step(self):
        sys.path.insert(0, str(VENDOR / "apps" / "ai"))
        from wakeword_manager import WakeWordManager

        m = WakeWordManager.__new__(WakeWordManager)
        m._embedding_cache = {}
        m._embedding_cache_hits = 0
        m._embedding_cache_misses = 0
        m._max_embeds_per_step = 2
        calls = []

        class FakeNeon:
            def embed_window(self, w):
                calls.append(float(w[0, 0]))
                return np.ones(96, dtype=np.float32)

        m._neon_engine = FakeNeon()
        # Simulate 10 consecutive 80 ms strides (mel shifts by 8 frames each stride).
        base_mel = np.arange(300 * 32, dtype=np.float32).reshape(300, 32)
        scored_step = None
        for step in range(10):
            mel = base_mel[step * 8 : step * 8 + 196]  # 16 windows of 76 frames, stride 8
            before = len(calls)
            emb = m._compute_embeddings(mel)
            step_calls = len(calls) - before
            self.assertLessEqual(step_calls, 2)
            if emb.shape[0] == 16 and scored_step is None:
                scored_step = step
        # Should finish warming in 8 steps (step index 7) with <= 2 embeds/step!
        self.assertEqual(scored_step, 7)

    def test_dtln_energy_guard_prevents_blowup_louder_than_near(self):
        from libs.dtln_aec import DtlnAecEngine

        # Test directly with real DTLN-AEC engine on heavy clipped + misaligned burst:
        # output sub-block RMS must never exceed near RMS * 1.15.
        sr = 16000
        t = np.arange(sr, dtype=np.float32) / sr
        far = (0.8 * np.sin(2 * np.pi * 440 * t) * ((t > 0.2) & (t < 0.5))).astype(np.float32)
        near = np.zeros_like(far)
        near[:-1600] = np.clip(2.5 * far[1600:], -1.0, 1.0)  # intentionally non-causal & clipped
        eng = DtlnAecEngine(sample_rate=sr, mode=2)
        try:
            out = np.frombuffer(
                eng.process_pcm16(
                    np.clip(near * 32767, -32768, 32767).astype("<i2").tobytes(),
                    np.clip(far * 32767, -32768, 32767).astype("<i2").tobytes(),
                ),
                dtype="<i2",
            ).astype(np.float32) / 32768.0
        finally:
            eng.close()
        for off in range(0, sr, 320):
            n_rms = float(np.sqrt(np.mean(near[off : off + 320] ** 2)))
            o_rms = float(np.sqrt(np.mean(out[off : off + 320] ** 2)))
            if o_rms > 0.01:
                self.assertLessEqual(o_rms, n_rms * 1.15 + 0.005)

    def test_dtln_bursty_portaudio_callbacks_stay_locked_without_60ms_jumps(self):
        """Simulate UNO Q 180-300 ms PortAudio output/input bursts (3-5 x 60 ms blocks).

        The steady read cursor + burst-invariant residual GCC-PHAT tracker must
        lock ONCE to the true 630 ms echo and never jump by +-60/120/180 ms,
        maintaining high ERLE across the entire bursty stream.
        """
        _ensure_stubs()
        from audio_codec import LocalAEC

        sr = 16000
        frame = 960  # 60 ms
        # 10 pre-seeded output blocks (600 ms ALSA output latency) + 90 ms acoustic/ADC delay
        # => 690 ms mean total delay (fluctuating 510-930 ms under 60-300 ms bursts),
        # while initial prior is 420 ms so initial lock must jump > 250 ms cleanly.
        preseed_frames = 10
        acoustic_delay_samp = int(0.090 * sr)
        rng = np.random.default_rng(2026)
        n_frames = 100  # 6.0 s
        total = (n_frames + 20) * frame
        # Speech-like bandlimited modulated far-end signal
        raw = rng.normal(0.0, 0.25, total).astype(np.float32)
        raw = np.convolve(raw, np.ones(7, dtype=np.float32) / 7.0, mode="same")
        t = np.arange(total, dtype=np.float32) / sr
        env = 0.5 + 0.5 * np.sin(2 * np.pi * 3.1 * t)
        far_all = np.clip(raw * env * 32767.0, -32768, 32767).astype("<i2")
        near_all = np.zeros(total, dtype="<i2")
        near_all[acoustic_delay_samp:] = np.clip(
            far_all[:-acoustic_delay_samp].astype(np.float32) * 0.65, -32768, 32767
        ).astype("<i2")

        aec = LocalAEC(sample_rate=sr, frame_ms=60, ref_delay_ms=420)
        self.assertEqual(aec.backend, "dtln_aec")
        try:
            relocks = []
            orig_apply = aec._dtln_delay.apply_residual

            def spy_apply(err_ms, abs_delay_ms, psr):
                was_locked = aec._dtln_delay.locked
                res = orig_apply(err_ms, abs_delay_ms, psr)
                if res[0] and was_locked:
                    relocks.append((err_ms, abs_delay_ms, psr))
                return res

            aec._dtln_delay.apply_residual = spy_apply

            # Alternating burst sizes (1..5 blocks = 60..300 ms) out of phase between output & input!
            out_bursts = [3, 1, 5, 2, 4, 1, 5, 3, 2, 4]
            in_bursts = [1, 4, 2, 5, 1, 3, 2, 4, 5, 3]
            out_idx = 0
            in_idx = 0
            bi = 0
            near_steady = []
            out_steady = []

            # Pre-seed 10 frames (600 ms) of output so write_pos starts ahead like real ALSA.
            for _ in range(preseed_frames):
                aec.push_reference(far_all[out_idx * frame : (out_idx + 1) * frame].tobytes())
                out_idx += 1

            while in_idx < n_frames:
                ob = out_bursts[bi % len(out_bursts)]
                ib = in_bursts[bi % len(in_bursts)]
                bi += 1
                # Output bursts ob blocks (up to 300 ms at once)
                for _ in range(ob):
                    if out_idx < n_frames + 15:
                        aec.push_reference(far_all[out_idx * frame : (out_idx + 1) * frame].tobytes())
                        out_idx += 1
                # Input bursts ib blocks (up to 300 ms at once)
                for _ in range(ib):
                    if in_idx >= n_frames:
                        break
                    # Physical near frame corresponds to timeline index `in_idx`
                    n_pcm = near_all[in_idx * frame : (in_idx + 1) * frame].tobytes()
                    f_pcm = aec.pop_reference(6)
                    cleaned = aec.process(n_pcm, f_pcm)
                    if in_idx >= 30:  # After initial 1.8 s lock-in
                        near_steady.append(np.frombuffer(n_pcm, dtype="<i2").astype(np.float32))
                        out_steady.append(np.frombuffer(cleaned, dtype="<i2").astype(np.float32))
                    in_idx += 1

            self.assertTrue(aec.delay_locked, "DTLN-AEC failed to lock under PortAudio bursts")
            self.assertEqual(relocks, [], f"Spurious burst-induced relocks occurred: {relocks}")
            n_cat = np.concatenate(near_steady)
            o_cat = np.concatenate(out_steady)
            erle_db = 20.0 * np.log10(
                (float(np.sqrt(np.mean(n_cat ** 2))) + 1e-7)
                / (float(np.sqrt(np.mean(o_cat ** 2))) + 1e-7)
            )
            self.assertGreater(erle_db, 25.0, f"ERLE degraded under PortAudio bursts: {erle_db:.1f} dB")

            # Also verify locked tracker rejects single spurious negative harmonic spike
            # while still fast-rescuing genuine positive non-causal slip.
            upd_neg, _, _ = orig_apply(-337.5, 1140.5, 22.0)
            self.assertFalse(upd_neg)
            upd_pos, corr_pos, _ = orig_apply(60.0, 630.0, 22.0)
            self.assertTrue(upd_pos)
            self.assertAlmostEqual(corr_pos, 60.0, delta=0.1)
        finally:
            aec.close()

    def test_dtln_post_interrupt_reanchor_ignores_burst_peak_and_rejects_low_psr_short_lag(self):
        """After interrupt abort/start, re-anchoring must use burst-smoothed median write_pos
        and reject single-frame low-PSR short-lag false locks (e.g. 197.8/346.2 ms @ PSR 14.3)."""
        _ensure_stubs()
        from audio_codec import LocalAEC

        sr = 16000
        frame = 960  # 60 ms
        aec = LocalAEC(sample_rate=sr, frame_ms=60, ref_delay_ms=600)
        self.assertEqual(aec.backend, "dtln_aec")
        try:
            # Verify short-lag search floor blocks 197.8 / 346.2 / 450.2 ms false peaks.
            self.assertGreaterEqual(aec._dtln_delay.min_lag_ms, 455.0)
            self.assertGreaterEqual(aec._dtln_delay.psr_fast_lock, 19.0)
            self.assertAlmostEqual(aec._dtln_delay.safe_reset_cap_ms, 600.0, delta=0.1)

            # Weak-PSR (< 15.0) must NOT lock in 1 OR 2 overlapping checks (requires 3).
            self.assertFalse(aec._dtln_delay.apply_residual(205.4, 450.2, 12.0)[0])
            self.assertFalse(aec._dtln_delay.apply_residual(205.4, 450.2, 12.0)[0])
            self.assertFalse(aec.delay_locked)
            # Clear pending candidate before re-anchor test.
            aec._dtln_delay.reset_window(keep_lock=False)

            # Simulate post-interrupt ALSA refill + 12 steady bursty idle frames
            # averaging write_pos - in_pos = 640 ms, then unlock_delay() RIGHT on a +180 ms burst peak!
            silence = bytes(frame * 2)
            aec.note_output_restart()
            # Pre-fill 11 blocks (660 ms) of ALSA ring
            for _ in range(11):
                aec.push_reference(silence)
            # Run 12 alternating burst cycles so delta_hist records steady post-restart median (~640-700 ms)
            for ob, ib in [(1, 1), (2, 2), (1, 1), (3, 3), (1, 1), (2, 2), (1, 1), (2, 2)]:
                for _ in range(ob):
                    aec.push_reference(silence)
                for _ in range(ib):
                    aec.pop_reference(6)
            steady_write_before_peak = aec._dtln_write_pos
            steady_in_before_peak = aec._dtln_in_pos
            steady_delta_ms = (steady_write_before_peak - steady_in_before_peak) * 1000.0 / sr

            # Inject a +180 ms (3-block) output burst peak right before unlock_delay()!
            for _ in range(3):
                aec.push_reference(silence)
            aec.unlock_delay()
            aec.pop_reference(6)

            # Relative to steady_write_pos (without the +180 ms burst spike), the anchored
            # cursor offset should match effective_delay (~560 ms), NOT drop to 380-440 ms!
            steady_write_now = aec._dtln_in_pos + int(round(steady_delta_ms * sr / 1000.0))
            anchored_offset_ms = (steady_write_now - aec._dtln_read_pos) * 1000.0 / sr
            self.assertAlmostEqual(anchored_offset_ms, 560.0, delta=35.0)

            # Let input catch up the remaining 2 blocks of that burst before Duck.Quack test.
            aec.pop_reference(6)
            aec.pop_reference(6)
            # Simulate Duck.Quack pause (track_idle_input for 0.6s, then burst peak + calibrate(clear_history=False)):
            for _ in range(10):
                aec.push_reference(silence)
                aec.track_idle_input(frame)
            for _ in range(3):
                aec.push_reference(silence)
            aec.calibrate(clear_history=False)
            aec.pop_reference(6)
            steady_write_quack = aec._dtln_in_pos + int(round(steady_delta_ms * sr / 1000.0))
            quack_offset_ms = (steady_write_quack - aec._dtln_read_pos) * 1000.0 / sr
            self.assertAlmostEqual(quack_offset_ms, 560.0, delta=35.0)
        finally:
            aec.close()


    def test_dtln_rejects_phat_artifacts_on_silent_reference_ring_and_long_lags(self):
        """Log 09:22/09:25: listening-phase false locks 1418 ms (PSR 14.2) / 1193.8 ms (PSR 10.6)
        came from PHAT-whitened dither on a near-silent reference ring."""
        _ensure_stubs()
        from audio_codec import LocalAEC
        from libs.dtln_aec import estimate_gcc_phat_delay_ms

        sr = 16000
        rng = np.random.default_rng(31)
        aec = LocalAEC(sample_rate=sr, frame_ms=60, ref_delay_ms=600)
        try:
            self.assertEqual(aec.backend, "dtln_aec")
            self.assertAlmostEqual(aec._dtln_delay.max_lag_ms, 1000.0, delta=0.1)

            # Ring = 0.5 s of old TTS-like tail followed by silence + dither; near = user speech.
            ring_n = int(2.2 * sr)
            tail = rng.normal(0, 0.15, int(0.5 * sr)).astype(np.float32)
            ring = np.concatenate([tail, rng.normal(0, 0.0004, ring_n - tail.size).astype(np.float32)])
            near = rng.normal(0, 0.1, int(0.42 * sr)).astype(np.float32)
            false_hits = 0
            for _ in range(200):
                near = rng.normal(0, 0.1, int(0.42 * sr)).astype(np.float32)
                d, p = estimate_gcc_phat_delay_ms(near, ring, sr, min_lag_ms=456.0, max_lag_ms=1500.0)
                if d is not None and p >= 10.0:
                    false_hits += 1
            self.assertEqual(false_hits, 0, "silent-ring PHAT artifacts must be rejected by the ref-segment gate")

            # A genuine echo with an active aligned reference segment still locks.
            speech = rng.normal(0, 0.2, ring_n).astype(np.float32)
            speech = np.convolve(speech, np.ones(5, dtype=np.float32) / 5.0, mode="same")
            lag = int(0.650 * sr)
            near_echo = (0.6 * speech[ring_n - lag - int(0.42 * sr): ring_n - lag]).astype(np.float32)
            d, p = estimate_gcc_phat_delay_ms(near_echo, speech, sr, min_lag_ms=456.0, max_lag_ms=1000.0)
            self.assertIsNotNone(d)
            self.assertAlmostEqual(d, 650.0, delta=5.0)
            self.assertGreater(p, 19.0)
        finally:
            aec.close()

    def test_dtln_rejects_weak_psr_locks_pauses_after_abort_and_preserves_lstm_on_causal_slides(self):
        """Log 22:30-22:31:
        - Weak PSR 10.9-11.7 locks must be rejected (psr_lock >= 13.0).
        - After output_stream.abort() (note_output_restart), GCC-PHAT must pause until
          the next turn calls unlock_delay(), preventing mid-LISTENING -123 ms jumps.
        - Modest negative (already-causal) cursor slides (-65..-110 ms) must NOT wipe
          the LSTM hidden state, avoiding a ~18 dB double-talk speech dip; genuine
          non-causal (+60 ms) or extreme (<= -160 ms) shifts still reset cleanly.
        """
        _ensure_stubs()
        from audio_codec import LocalAEC

        sr = 16000
        frame = 960
        aec = LocalAEC(sample_rate=sr, frame_ms=60, ref_delay_ms=600)
        try:
            self.assertEqual(aec.backend, "dtln_aec")
            self.assertGreaterEqual(aec._dtln_delay.psr_lock, 13.0)

            # 1) Weak PSR (10.9 / 11.7 / 12.5) must never lock even across 5 checks.
            for _ in range(5):
                upd, _, _ = aec._dtln_delay.apply_residual(-111.6, 718.8, 10.9)
                self.assertFalse(upd)
            self.assertFalse(aec.delay_locked)

            # 2) Post-abort holdoff: note_output_restart() pauses GCC-PHAT until unlock_delay().
            silence = bytes(frame * 2)
            for _ in range(12):
                aec.push_reference(silence)
            aec.pop_reference(6)
            aec.note_output_restart()
            with patch.object(aec._dtln_delay, "estimate", return_value=(547.2, 25.0)) as est:
                for _ in range(6):
                    aec.process(silence, silence)
                est.assert_not_called()
            self.assertFalse(aec.delay_locked)

            # unlock_delay() resumes GCC-PHAT on the next turn.
            aec.unlock_delay()
            aec.pop_reference(6)

            # 3) Modest negative causal slide (-76 ms) must NOT reset LSTM;
            #    genuine non-causal (+70 ms) and extreme (-180 ms) shifts DO reset.
            aec._dtln_engine = Mock(wraps=aec._dtln_engine)
            with patch.object(aec._dtln_delay, "push_near", return_value=True), \
                 patch.object(aec._dtln_delay, "estimate", return_value=(676.0, 22.0)), \
                 patch.object(aec._dtln_delay, "apply_residual", return_value=(True, -76.0, 22.0)):
                aec.process(silence, silence)
            aec._dtln_engine.reset.assert_not_called()

            with patch.object(aec._dtln_delay, "push_near", return_value=True), \
                 patch.object(aec._dtln_delay, "estimate", return_value=(540.0, 22.0)), \
                 patch.object(aec._dtln_delay, "apply_residual", return_value=(True, 70.0, 22.0)):
                aec.process(silence, silence)
            aec._dtln_engine.reset.assert_called_once_with(keep_hangover=True)

            aec._dtln_engine.reset.reset_mock()
            with patch.object(aec._dtln_delay, "push_near", return_value=True), \
                 patch.object(aec._dtln_delay, "estimate", return_value=(780.0, 22.0)), \
                 patch.object(aec._dtln_delay, "apply_residual", return_value=(True, -180.0, 22.0)):
                aec.process(silence, silence)
            aec._dtln_engine.reset.assert_called_once_with(keep_hangover=True)
        finally:
            aec.close()


class SharedWakeDuckSoundTest(unittest.IsolatedAsyncioTestCase):
    async def test_shared_capture_duck_sound_pauses_feed_without_restarting_wake(self):
        from voice_application import application_type

        class FakeAudio:
            output_rate = 16000

            def __init__(self):
                self._capture_enabled = False
                self.on_idle_audio = None
                self.on_chat_wake_audio = None
                self.idle = True
                self.gen = 0

            def is_playback_idle(self):
                return self.idle

            def set_capture_enabled(self, enabled):
                self._capture_enabled = bool(enabled)

            def queue_local_pcm(self, pcm):
                self.idle = False
                self.gen += 1
                return self.gen

            def local_pcm_current(self, ticket):
                return ticket == self.gen

            def clear_play_queue(self):
                self.idle = True

        class FakeSDK:
            def __init__(self, config):
                self.config, self._closing = config, False
                self.state = "idle"
                self.audio = FakeAudio()
                self.wakeword = Mock(_running=True)
                self.wakeword.feed_pcm = Mock()
                self._shared_wake_capture = True
                self._wake_interrupt_enabled = True
                self.audio.on_idle_audio = self.wakeword.feed_pcm
                self.loop = asyncio.get_running_loop()

            def _set_state(self, state):
                self.state = state

            def _handle_tts(self, data):
                pass

            def _on_incoming_audio(self, payload, timestamp):
                pass

            def _on_incoming_json(self, data):
                pass

            async def abort_speaking(self):
                pass

            async def shutdown(self):
                self._closing = True

        runtime = Mock()
        runtime.config.get.return_value = {"output_gain_db": 0}
        app = application_type(FakeSDK, runtime)({"audio_available": True})
        app.duck_sounds.render = Mock(return_value=b"\x00\x01" * 1600)

        task = asyncio.create_task(app.duck_sounds.play("greet"))
        for _ in range(200):
            if app.duck_sounds.playing:
                break
            await asyncio.sleep(0.002)
        self.assertTrue(app.duck_sounds.playing)
        # Feed is paused while quacking, and wake thread is NOT killed.
        self.assertIsNone(app.audio.on_idle_audio)
        app.wakeword.stop.assert_not_called()

        app.audio.idle = True
        result = await task
        self.assertEqual(result["sound"]["state"], "completed")
        self.assertIs(app.audio.on_idle_audio, app.wakeword.feed_pcm)
        app.wakeword.stop.assert_not_called()
        app.wakeword.start.assert_not_called()


class LiveAecToggleRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_toggling_enable_aec_updates_live_without_restarting_session(self):
        from local_ipc import JsonServer
        from voice_config import VoiceConfig
        from voice_process import Runtime
        import voice_media

        def free_port():
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                return s.getsockname()[1]

        class ReadyOnboarding:
            def __init__(self):
                self.ready, self.bound, self.generation = True, True, 0
                self.mqtt = {"endpoint": "mock"}
                self.url = ""
                self.stop = asyncio.Event()

            def ready_for(self, url):
                return self.ready and self.url == url

            def snapshot(self):
                return dict(state="ready", ready=True, bound=True)

            async def run(self):
                await self.stop.wait()

        with tempfile.TemporaryDirectory() as tmp:
            config = VoiceConfig(Path(tmp) / "voice.json")
            onboarding = ReadyOnboarding()
            runtime = Runtime("aec-hot-test", 0, config, onboarding=onboarding)
            cards = [
                dict(card="2", id="Mic", key="usb:mic", input=True, output=False),
                dict(card="3", id="Speaker", key="usb:speaker", input=False, output=True),
            ]
            ipc = JsonServer(0, "aec-hot-test", lambda m, p, b: {"ok": True})
            ipc.start()
            runtime.motion_port = ipc.server.server_port
            runtime.volume.cards = lambda: cards
            runtime.volume.run = Mock()
            signals = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}

            instances = []
            applied = []

            class FakeChat:
                def __init__(self, cfg):
                    self._duck_session = time.monotonic_ns()
                    self._closing, self.bound = False, True
                    self.aec_enabled = bool(cfg["enable_aec"])
                    instances.append(self)

                async def start(self):
                    return True

                async def shutdown(self):
                    self._closing = True

                def apply_aec_enabled(self, want):
                    self.aec_enabled = bool(want)
                    applied.append(bool(want))

            patches = [
                patch.dict(os.environ, DUCK_MEDIA_PORT=str(free_port()), DUCK_VOICE_PORT=str(free_port())),
                patch("voice_process.usb_audio_cards", side_effect=lambda: cards),
                patch("voice_media.usb_audio_cards", side_effect=lambda: cards),
                patch.object(runtime, "build_application", side_effect=lambda c, cfg: FakeChat(cfg)),
                patch.object(voice_media.legacy.doubao, "load_config", return_value={}),
            ]
            for p in patches:
                p.start()
            task = asyncio.create_task(runtime.run())
            try:
                for _ in range(200):
                    if runtime.app is not None:
                        break
                    await asyncio.sleep(0.02)
                first_app = runtime.app
                self.assertIsNotNone(first_app)
                self.assertTrue(first_app.aec_enabled)

                # Web UI toggles enable_aec -> False: must hot-apply without restarting session!
                config.update({"enable_aec": False})
                for _ in range(100):
                    if applied == [False]:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(applied, [False])
                self.assertIs(runtime.app, first_app)
                self.assertEqual(len(instances), 1)
                self.assertFalse(first_app.aec_enabled)

                # MCP toggles enable_aec -> True directly on app + updates config: must not restart or double-apply!
                first_app.aec_enabled = True
                config.update({"enable_aec": True})
                await asyncio.sleep(0.35)
                self.assertIs(runtime.app, first_app)
                self.assertEqual(len(instances), 1)
                self.assertEqual(applied, [False])
            finally:
                runtime.stop.set()
                try:
                    await asyncio.wait_for(task, 5)
                finally:
                    for p in reversed(patches):
                        p.stop()
                    for sig, handler in signals.items():
                        asyncio.get_running_loop().remove_signal_handler(sig)
                        signal.signal(sig, handler)
                    await asyncio.to_thread(ipc.close)


if __name__ == "__main__":
    unittest.main()
