"""Original media HTTP contract, hosted as threads in the chat process."""
import asyncio
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import wave
from app_paths import ROOT, PRIVATE
from audio_devices import prepare_capture, select_audio, usb_audio_cards
from duck_sound import KINDS, sound_pcm
from robot_profile import load_robot_profile
from speech_mouth import duck_call_mouth_points

BENCH_DIR = ROOT / 'tools/device-test'
sys.path.insert(0, str(BENCH_DIR))
spec = importlib.util.spec_from_file_location('duck_media_bench', BENCH_DIR / 'server.py')
legacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(legacy)
DUCK_CALL_SOURCES = {f'duck-{kind}': kind for kind in KINDS}


class AudioGate:
    """Legacy audio has priority; wait for chat to release ALSA before opening it."""
    def __init__(self, runtime):
        self.runtime = runtime
        self.lock = threading.Lock()
        self.tokens = set()

    def acquire(self, timeout=10):
        token = object()
        with self.lock:
            self.tokens.add(token)
        future = asyncio.run_coroutine_threadsafe(self.runtime.pause_for_media(), self.runtime.loop)
        try:
            future.result(timeout=timeout)
        except Exception:
            future.cancel()
            self.release(token)
            raise ValueError('Chat is releasing audio; please retry.') from None
        return token

    def release(self, token):
        with self.lock:
            self.tokens.discard(token)

    def busy(self):
        with self.lock:
            return bool(self.tokens)


class MediaBench(legacy.Bench):
    def __init__(self, config, volume, gate, *, duck_call_mouth=None):
        self.config, self.product_volume, self.gate = config, volume, gate
        self.duck_call_mouth = duck_call_mouth
        self.audio_tokens = {}
        self._duck_call_mouth_lock = threading.Lock()
        self._duck_call_mouth_gens = {}
        self._duck_call_mouth_seq = 0
        super().__init__()

    def camera_path(self):
        selected = self.config.get()['camera_device']
        return selected if selected and Path(selected).exists() else super().camera_path() if not selected else None

    def camera_flipped(self):
        value = self.config.get().get('camera_flip')
        if value is None:
            return load_robot_profile() == 'bd'
        return bool(value)

    def set_camera_flip(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('camera flip must be true or false')
        self.config.update({'camera_flip': enabled})
        return super().set_camera_flip(enabled)

    def audio_card(self):
        return select_audio(usb_audio_cards(), 'output', self.config.get()['output_device'])['card']

    def read_volume(self, card):
        self.volume = self.config.get()['volume']
        return self.volume

    def set_volume(self, volume):
        self.product_volume.apply(volume)
        with self.lock:
            self.volume, self.volume_error = volume, ''

    def playback_file(self, path):
        if self.product_volume.software_gain == 100:
            return path
        with wave.open(str(path), 'rb') as src:
            params = src.getparams()
            data = self.product_volume.pcm(src.readframes(src.getnframes()))
        output = self.dir / 'gain-playback.wav'
        with wave.open(str(output), 'wb') as dest:
            dest.setparams(params)
            dest.writeframes(data)
        return output

    def audio_start(self, kind, volume=None, seconds=5, source='music', cancel=None, *, warning=False):
        token = self.gate.acquire(timeout=1.5) if warning else self.gate.acquire()
        duck_call_pcm = None
        duck_call_gen = None
        # Never hold the Bench lock across chat shutdown.
        try:
            with self.lock:
                if self.closed or (cancel is not None and cancel.is_set()):
                    raise legacy.doubao.Cancelled()
                if warning:
                    self.tts_cancel.set()
                    self.halt(self.audio, self.audio_kind == 'recording')
                elif self.audio or self.tts_busy:
                    raise ValueError('Audio is busy. Stop playback or recording first.')
                direction = 'input' if kind in ('recording', 'listening') else 'output'
                selected = select_audio(usb_audio_cards(), direction, self.config.get()[direction + '_device'])
                card = selected['card']
                if direction == 'input':
                    prepare_capture(selected, self.config.get().get('input_auto_gain'))
                if kind == 'listening':
                    cmd = ['arecord', '-q', '-D', f'plughw:{card},0', '-t', 'raw', '-f', 'S16_LE',
                           '-r', '24000', '-c', '1', '--buffer-time=80000', '--period-time=20000', '-']
                elif kind == 'recording':
                    seconds = int(seconds)
                    if not 1 <= seconds <= 30:
                        raise ValueError('Recording duration must be 1 to 30 seconds.')
                    self.recording = None
                    cmd = ['arecord', '-D', f'plughw:{card},0', '-f', 'S16_LE', '-r', '48000',
                           '-c', '1', '-d', str(seconds), str(self.dir / 'recording.wav')]
                elif kind == 'playing':
                    settings = self.config.get()
                    names = {'music': 'music.wav', 'upload': 'upload.wav', 'recording': 'recording.wav', 'tts': 'tts.wav'}
                    sources = {name: self.dir / filename for name, filename in names.items()}
                    sources['duck'] = ROOT / 'python/assets/speaker-test.wav'
                    if warning:
                        language = settings['language']
                        for cue in ('low-battery', 'charge-reminder'):
                            sources[cue] = ROOT / f'python/assets/{cue}-{language}.wav'
                    path = sources.get(source)
                    if source in DUCK_CALL_SOURCES:
                        rate = 24000
                        identity = os.environ.get('DUCK_DEVICE_ID', 'XGO-Duck')
                        pcm = sound_pcm(DUCK_CALL_SOURCES[source], identity, 0, rate, settings['output_gain_db'])
                        duck_call_pcm = (pcm, rate)
                        path = self.dir / 'duck-call.wav'
                        with wave.open(str(path), 'wb') as audio:
                            audio.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
                            audio.writeframes(pcm)
                    if path is None or not path.is_file():
                        raise ValueError('The selected audio source is not available.')
                    self.set_volume(settings['volume'] if volume is None else volume)
                    cmd = ['aplay', '-D', f'plughw:{card},0', str(self.playback_file(path))]
                else:
                    raise ValueError('Unknown audio operation.')
                log = tempfile.TemporaryFile()
                try:
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE if kind == 'listening' else subprocess.DEVNULL,
                                            stderr=log, bufsize=0)
                except Exception:
                    log.close()
                    raise
                self.audio, self.audio_kind, self.audio_error = proc, kind, ''
                self.audio_started = time.monotonic()
                self.audio_tokens[proc] = token
                if duck_call_pcm is not None:
                    with self._duck_call_mouth_lock:
                        self._duck_call_mouth_seq += 1
                        duck_call_gen = self._duck_call_mouth_seq
                        self._duck_call_mouth_gens[proc] = duck_call_gen
                threading.Thread(target=self.finish_audio, args=(proc, kind, log), daemon=True).start()
        except Exception:
            self.gate.release(token)
            raise
        if duck_call_pcm is not None and self.duck_call_mouth is not None:
            self._start_duck_call_mouth(duck_call_gen, *duck_call_pcm)
        return proc

    def _start_duck_call_mouth(self, gen, pcm, rate):
        points = duck_call_mouth_points(pcm, rate)
        if not points:
            return
        with self._duck_call_mouth_lock:
            if gen != self._duck_call_mouth_seq:
                return
            try:
                self.duck_call_mouth(points)
            except (OSError, ValueError):
                pass

    def play_battery_warning(self, reminder=False):
        cue = 'charge-reminder' if reminder else 'low-battery'
        proc = self.audio_start('playing', source=cue, warning=True)
        try:
            if proc.wait(timeout=9) != 0:
                raise ValueError('Low battery announcement playback failed.')
        except subprocess.TimeoutExpired:
            proc.terminate()
            raise ValueError('Low battery announcement playback timed out.') from None

    def finish_audio(self, proc, kind, log):
        try:
            super().finish_audio(proc, kind, log)
        finally:
            with self.lock:
                token = self.audio_tokens.pop(proc, None)
            with self._duck_call_mouth_lock:
                gen = self._duck_call_mouth_gens.pop(proc, None)
                stopped_or_failed = bool(getattr(proc, 'duck_stopping', False) or proc.returncode != 0)
                if gen is not None and stopped_or_failed and gen == self._duck_call_mouth_seq:
                    self._duck_call_mouth_seq += 1
                    if self.duck_call_mouth is not None:
                        try:
                            self.duck_call_mouth([])
                        except (OSError, ValueError):
                            pass
            if token is not None:
                self.gate.release(token)

    def tts_worker(self, text, volume, cancel):
        # Keep the original synthesis API, but do not hold its mutex while
        # requesting the chat process's asynchronous audio handoff.
        try:
            data = legacy.doubao.synthesize(self.tts_config, text, cancel)
            info = legacy.wav_info(data)
            with self.lock:
                if cancel.is_set() or self.closed:
                    return
                (self.dir / 'tts.wav').write_bytes(data)
                self.tts_audio = dict(info, version=time.time_ns())
                self.tts_busy = False
            self.audio_start('playing', volume=volume, source='tts', cancel=cancel)
        except legacy.doubao.Cancelled:
            pass
        except Exception as exc:
            with self.lock:
                self.tts_error = str(exc).replace(self.tts_config.get('api_key', '\0'), '[redacted]')[:400]
        finally:
            with self.lock:
                self.tts_busy = False


def start_media(bench, port=9528):
    server = legacy.ThreadingHTTPServer(('0.0.0.0', port), legacy.Handler)
    server.daemon_threads = True
    server.bench = bench
    thread = threading.Thread(target=server.serve_forever, name='legacy-media-http', daemon=True)
    thread.start()
    return server, thread


def vision_type():
    from vision import VisionClient
    from PIL import Image
    import io

    class USBVision(VisionClient):
        def __init__(self, device_id, client_id, bench):
            # OTA signs lowercase device IDs; the saved factory MAC stays intact.
            self.device_id, self.client_id, self.bench = device_id.lower(), client_id, bench
            self.explain_url = self.explain_token = ''

        @property
        def camera_available(self):
            return bool(self.bench.camera_path())

        def capture(self):
            with self.bench.frame_ready:
                self.bench.camera_start()
                proc, before = self.bench.camera, self.bench.frames
                ok = self.bench.frame_ready.wait_for(
                    lambda: self.bench.camera is not proc or proc.poll() is not None or self.bench.frames > before,
                    timeout=5)
                if self.bench.camera is not proc:
                    raise ValueError('Camera capture was stopped.')
                if not ok or proc.poll() is not None or not self.bench.jpeg:
                    raise ValueError('USB camera did not produce a fresh frame.')
                jpeg, seq = self.bench.jpeg, self.bench.frames
            jpeg = self.bench.orient_jpeg(jpeg, seq)
            return jpeg, Image.open(io.BytesIO(jpeg)).convert('RGB')
    return USBVision
