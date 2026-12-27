# -*- coding: utf-8 -*-
"""Per-turn voice latency tracker and plain-language root-cause diagnostics.

Measures device-observable timing segments without requiring cloud changes,
while optionally surfacing server-supplied `metrics` if present in the future.
Never stores user transcript text (privacy-safe for support screenshots).
"""

from collections import deque
import threading
import time


class VoiceLatencyTracker:
    """Thread-safe ring buffer of recent dialogue turns and network/audio health."""

    def __init__(self, max_turns: int = 10):
        self._lock = threading.Lock()
        self._turns = deque(maxlen=max(1, int(max_turns)))
        self._current = None
        self._turn_seq = 0
        self._session_id = ""
        self._hello_rtt_ms = None
        self._mqtt_connect_ms = None
        self._last_interrupt_ms = None
        self._server_stalls = 0
        self._network_jitters = 0
        self._last_gap = None
        self._last_speech_at = None
        self._noise_floor = 0.01

    # ---------- Passive protocol & audio hooks ----------
    def on_mqtt_connect(self, rtt_ms: float):
        if rtt_ms is None or rtt_ms < 0:
            return
        with self._lock:
            self._mqtt_connect_ms = round(float(rtt_ms), 1)

    def on_hello_rtt(self, rtt_ms: float, session_id: str = ""):
        with self._lock:
            if rtt_ms is not None and rtt_ms >= 0:
                self._hello_rtt_ms = round(float(rtt_ms), 1)
            if session_id:
                self._session_id = str(session_id)

    def on_capture_rms(self, rms: float, now: float = None):
        """Track the latest speech-active frame during LISTENING for rough STT lag."""
        if rms is None or rms < 0:
            return
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            # Slow exponential noise floor tracking; trigger speech above floor + margin.
            threshold = max(0.025, self._noise_floor * 2.5)
            if rms > threshold:
                self._last_speech_at = now
                self._noise_floor = self._noise_floor * 0.995 + rms * 0.005
            else:
                self._noise_floor = self._noise_floor * 0.95 + rms * 0.05

    def on_stt(self, session_id: str = "", now: float = None, wall_time: str = None):
        now = time.monotonic() if now is None else float(now)
        wall_time = wall_time or time.strftime("%H:%M:%S")
        with self._lock:
            if self._current is not None and not self._current.get("_committed"):
                self._commit_current_locked()
            self._turn_seq += 1
            sid = str(session_id or self._session_id or "")
            if sid:
                self._session_id = sid
            speech_est = None
            if self._last_speech_at is not None:
                delta = (now - self._last_speech_at) * 1000.0
                if 20.0 <= delta <= 8000.0:
                    speech_est = round(delta, 0)
            self._last_speech_at = None
            self._current = {
                "turn": self._turn_seq,
                "at": wall_time,
                "at_ts": round(time.time(), 3),
                "session_id": sid,
                "t_stt": now,
                "t_first_audio": None,
                "speech_to_stt_est_ms": speech_est,
                "cloud_ms": None,
                "prebuf_wait_ms": None,
                "hw_delay_ms": None,
                "device_ms": None,
                "total_ms": None,
                "prebuf_frames": None,
                "mcp_ms": 0.0,
                "mcp_tools": [],
                "server_stalls": 0,
                "network_jitters": 0,
                "interrupted": False,
                "cloud_metrics": None,
                "_committed": False,
            }

    def on_mcp_call(self, tool_name: str, duration_ms: float):
        if duration_ms is None or duration_ms < 0:
            return
        with self._lock:
            cur = self._current
            if cur is None:
                return
            # Only attribute MCP time that happened before first audio (or during the turn).
            if cur["t_first_audio"] is None:
                cur["mcp_ms"] = round(cur["mcp_ms"] + float(duration_ms), 1)
                if tool_name and tool_name not in cur["mcp_tools"] and len(cur["mcp_tools"]) < 4:
                    cur["mcp_tools"].append(str(tool_name))

    def on_tts_sentence(self, data: dict):
        """Capture server-side per-turn metrics (vad/asr/pre_chat/llm/tool/tts/pad/providers)."""
        if not isinstance(data, dict):
            return
        metrics = data.get("metrics")
        if not isinstance(metrics, dict):
            return
        cleaned = {}
        for key in (
            "vad_ms", "asr_ms", "voiceprint_ms", "pre_chat_ms",
            "llm_ms", "llm_ttft_ms", "tool_ms", "tts_ms",
            "tts_pad_ms", "server_total_ms",
        ):
            val = metrics.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                cleaned[key] = round(float(val), 1)
        asr_mode = metrics.get("asr_mode")
        if isinstance(asr_mode, str) and asr_mode.strip():
            cleaned["asr_mode"] = asr_mode.strip()[:32]
        tools = metrics.get("tools")
        if isinstance(tools, list):
            clean_tools = [str(x).strip()[:48] for x in tools if isinstance(x, str) and x.strip()][:4]
            if clean_tools:
                cleaned["tools"] = clean_tools
        providers = metrics.get("providers")
        if isinstance(providers, dict):
            clean_prov = {}
            for pk in ("asr", "llm", "tts"):
                pv = providers.get(pk)
                if isinstance(pv, str) and pv.strip():
                    clean_prov[pk] = pv.strip()[:48]
            if clean_prov:
                cleaned["providers"] = clean_prov
        if not cleaned:
            return
        sid = str(data.get("session_id") or "")
        with self._lock:
            target = None
            if self._current is not None and self._current["cloud_metrics"] is None:
                target = self._current
            elif (self._turns and self._turns[0].get("cloud_metrics") is None
                  and (not sid or not self._turns[0].get("session_id")
                       or self._turns[0].get("session_id") == sid)):
                # Handle TCP(tts:start) arriving slightly after UDP first audio/prebuffer release.
                target = self._turns[0]
            if target is not None:
                target["cloud_metrics"] = cleaned
                if target is self._current and self._current.get("_committed"):
                    self._commit_current_locked()

    def on_first_audio_packet(self, now: float = None):
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            cur = self._current
            if cur is None or cur["t_first_audio"] is not None:
                return
            cur["t_first_audio"] = now
            cur["cloud_ms"] = round(max(0.0, (now - cur["t_stt"]) * 1000.0), 1)

    def on_prebuffer_released(self, frames: int, hw_delay_ms: float, now: float = None):
        now = time.monotonic() if now is None else float(now)
        with self._lock:
            cur = self._current
            if cur is None or cur["t_first_audio"] is None or cur["device_ms"] is not None:
                return
            prebuf_wait = max(0.0, (now - cur["t_first_audio"]) * 1000.0)
            hw_ms = max(0.0, float(hw_delay_ms or 0.0))
            device_ms = prebuf_wait + hw_ms
            cur["prebuf_frames"] = int(frames)
            cur["prebuf_wait_ms"] = round(prebuf_wait, 1)
            cur["hw_delay_ms"] = round(hw_ms, 1)
            cur["device_ms"] = round(device_ms, 1)
            cur["total_ms"] = round((cur["cloud_ms"] or 0.0) + device_ms, 1)
            self._commit_current_locked()

    def on_packet_gap(self, kind: str, arrival_ms: int, packet_ms: int):
        with self._lock:
            if kind == "network_jitter":
                self._network_jitters += 1
            else:
                self._server_stalls += 1
            self._last_gap = {
                "at": time.strftime("%H:%M:%S"),
                "at_ts": round(time.time(), 3),
                "kind": kind,
                "arrival_ms": int(arrival_ms),
                "packet_ms": int(packet_ms),
            }
            target = self._current or (self._turns[0] if self._turns else None)
            if target is not None:
                if kind == "network_jitter":
                    target["network_jitters"] = target.get("network_jitters", 0) + 1
                else:
                    target["server_stalls"] = target.get("server_stalls", 0) + 1
                if target is self._current and self._current.get("_committed"):
                    self._commit_current_locked()

    def on_interrupt(self, local_ms: float):
        with self._lock:
            self._last_interrupt_ms = round(max(0.0, float(local_ms)), 1)
            target = self._current or (self._turns[0] if self._turns else None)
            if target is not None:
                target["interrupted"] = True
                if target is self._current and self._current.get("_committed"):
                    self._commit_current_locked()

    def on_turn_end(self):
        with self._lock:
            if self._current is not None and not self._current.get("_committed"):
                if self._current["cloud_ms"] is not None:
                    self._commit_current_locked()
            self._current = None

    def _commit_current_locked(self):
        cur = self._current
        if cur is None:
            return
        cur["_committed"] = True
        public = {k: v for k, v in cur.items() if not k.startswith("_") and k not in ("t_stt", "t_first_audio")}
        if self._turns and self._turns[0].get("turn") == public["turn"]:
            self._turns[0] = public
        else:
            self._turns.appendleft(public)

    # ---------- Diagnostics & snapshot ----------
    @staticmethod
    def diagnose(*, enabled: bool, audio_ready: bool, cloud_connected: bool,
                 playback: dict, wifi: dict, last_turn: dict,
                 server_stalls: int, network_jitters: int,
                 voice_state: str = None, bound=None) -> dict:
        if not enabled or voice_state == "disabled":
            return {"code": "voice_disabled", "severity": "muted"}
        if voice_state == "awaiting_binding" or (bound is False and not cloud_connected):
            return {"code": "awaiting_binding", "severity": "warn"}
        if voice_state == "awaiting_network":
            return {"code": "awaiting_network", "severity": "warn"}
        if voice_state == "media":
            return {"code": "media_busy", "severity": "muted"}
        if voice_state in ("starting", "connecting", "checking_binding", "ready") and not audio_ready:
            return {"code": "starting", "severity": "idle"}
        if voice_state in ("unconfigured", "hardware_error"):
            return {"code": "unconfigured", "severity": "bad"}
        if not audio_ready:
            return {"code": "audio_unavailable", "severity": "bad"}
        if not cloud_connected:
            return {"code": "cloud_disconnected", "severity": "bad"}

        backend = (playback or {}).get("audio_backend")
        out_lat = (playback or {}).get("output_latency_ms")
        underflows = int((playback or {}).get("output_underflows") or 0)
        starvations = int((playback or {}).get("pcm_starvations") or 0)
        rssi = (wifi or {}).get("rssi_dbm")

        if backend == "portaudio" or (isinstance(out_lat, (int, float)) and out_lat >= 200):
            return {"code": "device_fallback", "severity": "warn"}
        if last_turn is not None:
            if last_turn.get("network_jitters", 0) > 0:
                return {"code": "network_jitter", "severity": "warn"}
            if last_turn.get("server_stalls", 0) > 0:
                return {"code": "server_stall", "severity": "warn"}
            cloud_ms = last_turn.get("cloud_ms") or 0.0
            device_ms = last_turn.get("device_ms") or 0.0
            cm = last_turn.get("cloud_metrics") or {}
            server_total = cm.get("server_total_ms")
            net_est = last_turn.get("net_est_ms") or 0.0
            e2e_total = last_turn.get("e2e_total_ms") or 0.0
            mcp_ms = max(last_turn.get("mcp_ms") or 0.0, cm.get("tool_ms") or 0.0)
            cloud_slow = cloud_ms >= 1800.0 or (isinstance(server_total, (int, float)) and server_total >= 2600.0)
            if device_ms >= 350.0:
                return {"code": "device_slow", "severity": "warn"}
            if cloud_slow and mcp_ms >= 400.0:
                return {"code": "slow_mcp", "severity": "ok"}
            if cloud_slow:
                return {"code": "slow_cloud", "severity": "warn"}
            if net_est >= 350.0 and e2e_total >= 2400.0:
                return {"code": "slow_network", "severity": "warn"}
        if isinstance(rssi, (int, float)) and rssi <= -78:
            return {"code": "wifi_weak", "severity": "warn"}
        if underflows >= 3 or starvations >= 3:
            return {"code": "device_underrun", "severity": "warn"}
        if last_turn is None:
            return {"code": "idle", "severity": "idle"}
        return {"code": "ok", "severity": "ok"}

    def snapshot(self, *, enabled: bool = True, audio_ready: bool = True,
                 cloud_connected: bool = False, region: str = None,
                 playback: dict = None, wifi: dict = None, ping: dict = None,
                 voice_state: str = None, bound=None) -> dict:
        with self._lock:
            turns = [dict(t) for t in self._turns]
            last_turn = turns[0] if turns else None
            hello_rtt = self._hello_rtt_ms
            mqtt_ms = self._mqtt_connect_ms
            interrupt_ms = self._last_interrupt_ms
            session_id = self._session_id
            server_stalls = self._server_stalls
            network_jitters = self._network_jitters
            last_gap = dict(self._last_gap) if self._last_gap else None

        playback = playback or {}
        hw_out = playback.get("output_hw_delay_ms")
        if hw_out is None:
            hw_out = playback.get("output_latency_ms")
        prebuf_ms = playback.get("prebuffer_ms")
        device_baseline_ms = None
        if isinstance(hw_out, (int, float)):
            # Typical 2-frame prebuffer waits ~40 ms wall-clock + ALSA hw delay.
            est_prebuf_wait = 40.0 if (prebuf_ms is not None and prebuf_ms <= 120) else (
                (prebuf_ms * 0.5) if isinstance(prebuf_ms, (int, float)) else 40.0
            )
            device_baseline_ms = round(float(hw_out) + est_prebuf_wait, 0)

        input_hw = playback.get("input_latency_ms")
        input_ms = float(input_hw) if isinstance(input_hw, (int, float)) and input_hw >= 0 else 20.0
        rtt_ms = None
        if isinstance(ping, dict) and ping.get("ok") and isinstance(ping.get("rtt_ms"), (int, float)):
            rtt_ms = float(ping["rtt_ms"])
        elif hello_rtt is not None:
            rtt_ms = float(hello_rtt)
        elif mqtt_ms is not None:
            rtt_ms = float(mqtt_ms)
        net_est_ms = round(input_ms + rtt_ms, 1) if rtt_ms is not None else None

        for turn in turns:
            cm = turn.get("cloud_metrics")
            if (isinstance(cm, dict) and isinstance(cm.get("server_total_ms"), (int, float))
                    and isinstance(turn.get("device_ms"), (int, float))):
                turn["net_est_ms"] = net_est_ms
                turn["e2e_total_ms"] = round(
                    float(cm["server_total_ms"]) + float(turn["device_ms"]) + float(net_est_ms or 0.0), 1
                )
            else:
                turn["net_est_ms"] = None
                turn["e2e_total_ms"] = None
        last_turn = turns[0] if turns else None

        diag = self.diagnose(
            enabled=enabled, audio_ready=audio_ready, cloud_connected=cloud_connected,
            playback=playback, wifi=wifi, last_turn=last_turn,
            server_stalls=server_stalls, network_jitters=network_jitters,
            voice_state=voice_state, bound=bound,
        )
        return {
            "diagnosis": diag,
            "last_turn": last_turn,
            "recent_turns": turns,
            "device_baseline_ms": device_baseline_ms,
            "hello_rtt_ms": hello_rtt,
            "mqtt_connect_ms": mqtt_ms,
            "last_interrupt_ms": interrupt_ms,
            "session_id": session_id,
            "region": region,
            "server_stalls": server_stalls,
            "network_jitters": network_jitters,
            "last_gap": last_gap,
            "wifi": wifi,
            "ping": ping,
        }
