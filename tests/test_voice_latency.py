"""Unit tests for VoiceLatencyTracker, protocol/app hooks, Wi-Fi RSSI, and /ping."""
import asyncio
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'python/vendor/luwu_os'
for path in (ROOT / 'python', VENDOR, VENDOR / 'apps/voice_chat', VENDOR / 'apps/ai'):
    s = str(path)
    if s not in sys.path:
        sys.path.insert(0, s)

from voice_latency import VoiceLatencyTracker


class VoiceLatencyTrackerTest(unittest.TestCase):
    def test_idle_baseline_and_normal_turn_breakdown(self):
        tracker = VoiceLatencyTracker(max_turns=5)
        tracker.on_mqtt_connect(41.2)
        snap0 = tracker.snapshot(
            enabled=True, audio_ready=True, cloud_connected=True, region='cn',
            playback={'audio_backend': 'native_alsa', 'output_hw_delay_ms': 55.0, 'prebuffer_ms': 120},
            wifi={'iface': 'wlan0', 'rssi_dbm': -54, 'quality': 'good'},
        )
        self.assertEqual(snap0['diagnosis']['code'], 'idle')
        self.assertEqual(snap0['device_baseline_ms'], 95.0)
        self.assertIsNone(snap0['last_turn'])
        self.assertEqual(snap0['mqtt_connect_ms'], 41.2)

        tracker.on_hello_rtt(36.8, session_id='sess-abc')
        tracker.on_stt(session_id='sess-abc', now=100.0, wall_time='14:00:01')
        tracker.on_first_audio_packet(now=100.820)
        tracker.on_prebuffer_released(frames=2, hw_delay_ms=55.0, now=100.862)
        tracker.on_turn_end()

        snap1 = tracker.snapshot(
            enabled=True, audio_ready=True, cloud_connected=True, region='cn',
            playback={'audio_backend': 'native_alsa', 'output_hw_delay_ms': 55.0, 'prebuffer_ms': 120},
            wifi={'iface': 'wlan0', 'rssi_dbm': -54, 'quality': 'good'},
        )
        self.assertEqual(snap1['diagnosis']['code'], 'ok')
        turn = snap1['last_turn']
        self.assertEqual(turn['session_id'], 'sess-abc')
        self.assertEqual(turn['cloud_ms'], 820.0)
        self.assertEqual(turn['prebuf_wait_ms'], 42.0)
        self.assertEqual(turn['hw_delay_ms'], 55.0)
        self.assertEqual(turn['device_ms'], 97.0)
        self.assertEqual(turn['total_ms'], 917.0)
        # Privacy: no transcript field exists in turn payload.
        self.assertNotIn('text', turn)
        self.assertNotIn('user', turn)

    def test_root_cause_classification_for_cloud_mcp_stall_jitter_wifi_and_fallback(self):
        pb_ok = {'audio_backend': 'native_alsa', 'output_hw_delay_ms': 55.0, 'prebuffer_ms': 120}
        wifi_ok = {'iface': 'wlan0', 'rssi_dbm': -52, 'quality': 'good'}

        # 1. Slow cloud (no MCP)
        t = VoiceLatencyTracker()
        t.on_stt('s1', now=10.0)
        t.on_first_audio_packet(now=12.4)
        t.on_prebuffer_released(2, 55.0, now=12.44)
        self.assertEqual(t.snapshot(cloud_connected=True, playback=pb_ok, wifi=wifi_ok)['diagnosis']['code'], 'slow_cloud')

        # 2. Slow turn caused by local MCP tool (camera/action) -> severity 'ok', code 'slow_mcp'
        t2 = VoiceLatencyTracker()
        t2.on_stt('s2', now=20.0)
        t2.on_mcp_call('self.camera.take_photo', 1600.0)
        t2.on_first_audio_packet(now=22.2)
        t2.on_prebuffer_released(2, 55.0, now=22.24)
        d2 = t2.snapshot(cloud_connected=True, playback=pb_ok, wifi=wifi_ok)['diagnosis']
        self.assertEqual(d2, {'code': 'slow_mcp', 'severity': 'ok'})

        # 3. Server stall vs network jitter
        t3 = VoiceLatencyTracker()
        t3.on_stt('s3', now=30.0)
        t3.on_first_audio_packet(now=30.9)
        t3.on_prebuffer_released(2, 55.0, now=30.94)
        t3.on_packet_gap('server_stall', 500, 480)
        s3 = t3.snapshot(cloud_connected=True, playback=pb_ok, wifi=wifi_ok)
        self.assertEqual(s3['diagnosis']['code'], 'server_stall')
        self.assertEqual(s3['server_stalls'], 1)
        t3.on_packet_gap('network_jitter', 420, 60)
        s3b = t3.snapshot(cloud_connected=True, playback=pb_ok, wifi=wifi_ok)
        self.assertEqual(s3b['diagnosis']['code'], 'network_jitter')
        self.assertEqual(s3b['network_jitters'], 1)

        # 4. PortAudio fallback & weak Wi-Fi & future optional server metrics
        t4 = VoiceLatencyTracker()
        t4.on_stt('s4', now=40.0)
        t4.on_tts_sentence({'metrics': {'asr_ms': 180, 'llm_ms': 310, 'tts_ms': 240}})
        t4.on_first_audio_packet(now=40.8)
        t4.on_prebuffer_released(2, 540.0, now=40.85)
        s4 = t4.snapshot(cloud_connected=True, playback={'audio_backend': 'portaudio', 'output_latency_ms': 540.0}, wifi=wifi_ok)
        self.assertEqual(s4['diagnosis']['code'], 'device_fallback')
        self.assertEqual(s4['last_turn']['cloud_metrics'], {'asr_ms': 180.0, 'llm_ms': 310.0, 'tts_ms': 240.0})

        t5 = VoiceLatencyTracker()
        s5 = t5.snapshot(cloud_connected=True, playback=pb_ok, wifi={'iface': 'wlan0', 'rssi_dbm': -82, 'quality': 'poor'})
        self.assertEqual(s5['diagnosis']['code'], 'wifi_weak')

    def test_ring_buffer_caps_at_ten_newest_first(self):
        t = VoiceLatencyTracker(max_turns=10)
        for i in range(15):
            base = float(i * 10)
            t.on_stt(f's{i}', now=base, wall_time=f'14:00:{i:02d}')
            t.on_first_audio_packet(now=base + 0.5)
            t.on_prebuffer_released(2, 55.0, now=base + 0.54)
            t.on_turn_end()
        snap = t.snapshot(cloud_connected=True)
        self.assertEqual(len(snap['recent_turns']), 10)
        self.assertEqual(snap['recent_turns'][0]['turn'], 15)
        self.assertEqual(snap['recent_turns'][-1]['turn'], 6)

    def test_full_server_metrics_and_late_tcp_arrival(self):
        pb = {'audio_backend': 'native_alsa', 'output_hw_delay_ms': 55.0, 'input_latency_ms': 20.0, 'prebuffer_ms': 120}
        t = VoiceLatencyTracker()
        t.on_hello_rtt(40.0, session_id='sess-full')
        t.on_stt('sess-full', now=100.0, wall_time='15:00:00')
        # Simulate UDP first audio + prebuffer release arriving BEFORE TCP tts:start(metrics)
        t.on_first_audio_packet(now=101.050)
        t.on_prebuffer_released(2, 55.0, now=101.092)
        t.on_tts_sentence({
            'type': 'tts',
            'state': 'start',
            'session_id': 'sess-full',
            'metrics': {
                'asr_mode': 'local_vad',
                'vad_ms': 240.0,
                'asr_ms': 210.0,
                'voiceprint_ms': 55.0,
                'pre_chat_ms': 45.0,
                'llm_ms': 580.0,
                'llm_ttft_ms': 550.0,
                'tool_ms': 0.0,
                'tts_ms': 320.0,
                'tts_pad_ms': 0.0,
                'server_total_ms': 1395.0,
                'providers': {'asr': 'doubao_stream', 'llm': 'qwen-plus', 'tts': 'alibl_stream'},
            },
        })
        snap = t.snapshot(cloud_connected=True, playback=pb)
        turn = snap['last_turn']
        self.assertEqual(turn['net_est_ms'], 60.0)  # 20ms mic + 40ms hello RTT
        self.assertEqual(turn['e2e_total_ms'], 1552.0)  # 1395 + 97 + 60
        self.assertEqual(turn['cloud_metrics']['providers']['llm'], 'qwen-plus')
        self.assertEqual(turn['cloud_metrics']['asr_mode'], 'local_vad')
        self.assertEqual(snap['diagnosis']['code'], 'ok')

        # Server-side tool_ms should classify slow turn as slow_mcp (not slow_cloud)
        t2 = VoiceLatencyTracker()
        t2.on_stt('sess-tool', now=200.0)
        t2.on_tts_sentence({
            'session_id': 'sess-tool',
            'metrics': {
                'vad_ms': 200.0, 'asr_ms': 200.0, 'pre_chat_ms': 30.0,
                'llm_ms': 500.0, 'tool_ms': 1400.0, 'tts_ms': 280.0,
                'tts_pad_ms': 0.0, 'server_total_ms': 2610.0,
                'tools': ['weather_lookup'],
            },
        })
        t2.on_first_audio_packet(now=202.3)
        t2.on_prebuffer_released(2, 55.0, now=202.34)
        d2 = t2.snapshot(cloud_connected=True, playback=pb)['diagnosis']
        self.assertEqual(d2, {'code': 'slow_mcp', 'severity': 'ok'})

        # High network RTT pushing E2E >= 2.4s while cloud is normal -> slow_network (warn)
        t3 = VoiceLatencyTracker()
        t3.on_hello_rtt(655.0, session_id='sess-net')
        t3.on_stt('sess-net', now=300.0)
        t3.on_tts_sentence({
            'session_id': 'sess-net',
            'metrics': {
                'asr_ms': 600.0, 'pre_chat_ms': 250.0, 'llm_ms': 950.0,
                'tts_ms': 200.0, 'tts_pad_ms': 0.0, 'server_total_ms': 2000.0,
            },
        })
        t3.on_first_audio_packet(now=301.4)
        t3.on_prebuffer_released(2, 55.0, now=301.44)
        d3 = t3.snapshot(cloud_connected=True, playback=pb)['diagnosis']
        self.assertEqual(d3, {'code': 'slow_network', 'severity': 'warn'})


class VoiceProcessDiagnosticsTest(unittest.TestCase):
    def test_wifi_rssi_parser_and_cloud_ping_on_local_socket(self):
        from voice_config import VoiceConfig
        from voice_process import Runtime

        with tempfile.TemporaryDirectory() as tmp:
            cfg = VoiceConfig(Path(tmp) / 'voice.json')
            rt = Runtime('tok', 0, config=cfg, onboarding=Mock(snapshot=lambda: {}))
            try:
                fake_wireless = (
                    'Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n'
                    ' face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n'
                    ' wlan0: 0000   58.  -57.  -256        0      0      0      0      0        0\n'
                )
                with patch.object(Path, 'read_text', return_value=fake_wireless):
                    rt._wifi_cache = (0.0, None)
                    wifi = rt._read_wifi_rssi()
                self.assertEqual(wifi, {'iface': 'wlan0', 'rssi_dbm': -57, 'quality': 'good'})

                # Measure real TCP RTT against an ephemeral loopback TCP listener.
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.bind(('127.0.0.1', 0))
                srv.listen(1)
                port = srv.getsockname()[1]
                try:
                    from types import SimpleNamespace
                    rt.app = SimpleNamespace(
                        protocol=SimpleNamespace(mqtt_endpoint=('127.0.0.1', port), _mqtt_connected=True),
                        audio=None, duck_sounds=None, wakeword=None,
                    )
                    res = rt.ping_cloud()
                    self.assertTrue(res['ok'])
                    self.assertEqual(res['host'], '127.0.0.1')
                    self.assertEqual(res['port'], port)
                    self.assertLess(res['rtt_ms'], 200.0)
                    st = rt.status()
                    self.assertEqual(st['latency']['ping']['rtt_ms'], res['rtt_ms'])
                finally:
                    srv.close()
            finally:
                rt.mouth_sender.close()

    def test_auto_ping_runs_when_idle_and_skips_while_speaking(self):
        from voice_config import VoiceConfig
        from voice_process import Runtime
        with tempfile.TemporaryDirectory() as tmp:
            cfg = VoiceConfig(Path(tmp) / 'voice.json')
            rt = Runtime('tok', 0, config=cfg, onboarding=Mock(snapshot=lambda: {}))
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.bind(('127.0.0.1', 0))
                srv.listen(2)
                port = srv.getsockname()[1]
                try:
                    rt.app = type('A', (), {
                        'state': 'speaking',
                        'protocol': type('P', (), {'mqtt_endpoint': ('127.0.0.1', port)})(),
                    })()

                    async def run_check():
                        # Speaking state must NOT trigger background ping
                        rt._maybe_auto_ping(True)
                        self.assertIsNone(rt._auto_ping_task)
                        # Idle state triggers background ping and caches ok result
                        rt.app.state = 'idle'
                        rt._maybe_auto_ping(True)
                        self.assertIsNotNone(rt._auto_ping_task)
                        await rt._auto_ping_task
                        self.assertTrue(rt._last_ping['ok'])
                        self.assertEqual(rt._last_ping['port'], port)
                        # Calling again immediately (<60s) does not spawn another task
                        first_task = rt._auto_ping_task
                        rt._maybe_auto_ping(True)
                        self.assertIs(rt._auto_ping_task, first_task)

                    asyncio.run(run_check())
                finally:
                    srv.close()
            finally:
                rt.mouth_sender.close()


class WebUIVoiceLatencyMarkupTest(unittest.TestCase):
    def test_diagnosis_distinguishes_onboarding_states_from_missing_usb(self):
        cases = [
            ('awaiting_binding', False, False, 'awaiting_binding', 'warn'),
            ('awaiting_network', None, False, 'awaiting_network', 'warn'),
            ('media', True, False, 'media_busy', 'muted'),
            ('starting', None, False, 'starting', 'idle'),
            ('connecting', True, False, 'starting', 'idle'),
            ('checking_binding', None, False, 'starting', 'idle'),
            ('unconfigured', False, False, 'awaiting_binding', 'warn'),
            ('unconfigured', True, False, 'unconfigured', 'bad'),
            ('waiting_audio', True, False, 'audio_unavailable', 'bad'),
            ('idle', True, False, 'audio_unavailable', 'bad'),
        ]
        for vstate, bound, audio_ready, exp_code, exp_sev in cases:
            diag = VoiceLatencyTracker.diagnose(
                enabled=True, audio_ready=audio_ready, cloud_connected=False,
                playback={}, wifi=None, last_turn=None,
                server_stalls=0, network_jitters=0,
                voice_state=vstate, bound=bound,
            )
            self.assertEqual(diag, {'code': exp_code, 'severity': exp_sev}, f'state={vstate} bound={bound}')

    def test_index_html_has_voice_latency_card_and_dialog(self):
        html = (ROOT / 'assets/index.html').read_text(encoding='utf-8')
        js = (ROOT / 'assets/app.js').read_text(encoding='utf-8')
        for marker in ('id="voice-latency"', 'id="voice-latency-sub"', 'id="voice-latency-help"',
                       'id="voice-latency-dialog"', 'id="vdiag-banner"', 'id="vdiag-turns"',
                       'id="vdiag-turns-head"', 'id="vdiag-stages"', 'id="vdiag-providers"',
                       'id="vdiag-guide-btn"', 'id="vdiag-guide"',
                       'id="voice-ping-btn"', 'id="voice-copy-btn"'):
            self.assertIn(marker, html)
        for api in ('/api/voice/status', '/api/voice/ping', 'renderVoiceLatency', 'pollVoiceStatus', 'awaiting_binding', 'bindingPageUrl'):
            self.assertIn(api, js)
        binding_js = (ROOT / 'assets/mobile-binding.js').read_text(encoding='utf-8')
        self.assertIn("params.get('binding')==='1'", binding_js)


if __name__ == '__main__':
    unittest.main()
