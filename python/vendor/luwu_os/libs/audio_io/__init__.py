"""Pure-C zero-GIL low-latency ALSA audio I/O engine wrapper."""
import ctypes
from pathlib import Path
import platform
import threading

_LIB_LOCK = threading.Lock()
_LIB_CACHE = None


class OutStats(ctypes.Structure):
    _fields_ = [
        ("hw_rate", ctypes.c_int32),
        ("hw_channels", ctypes.c_int32),
        ("period_frames", ctypes.c_int32),
        ("buffer_frames", ctypes.c_int32),
        ("hw_delay_frames", ctypes.c_int32),
        ("queued_samples", ctypes.c_int32),
        ("callbacks", ctypes.c_uint64),
        ("underruns", ctypes.c_uint64),
        ("pcm_starvations", ctypes.c_uint64),
        ("far_drops", ctypes.c_uint64),
        ("last_cb_ns", ctypes.c_uint64),
        ("audible_until_ns", ctypes.c_uint64),
        ("far_seq", ctypes.c_uint64),
        ("max_gap_ms", ctypes.c_double),
        ("last_starvation_ms", ctypes.c_double),
        ("active", ctypes.c_int32),
        ("has_data", ctypes.c_int32),
    ]


class InStats(ctypes.Structure):
    _fields_ = [
        ("hw_rate", ctypes.c_int32),
        ("hw_channels", ctypes.c_int32),
        ("period_frames", ctypes.c_int32),
        ("buffer_frames", ctypes.c_int32),
        ("hw_delay_frames", ctypes.c_int32),
        ("queued_frames", ctypes.c_int32),
        ("callbacks", ctypes.c_uint64),
        ("overruns", ctypes.c_uint64),
        ("ring_drops", ctypes.c_uint64),
        ("last_cb_ns", ctypes.c_uint64),
        ("max_gap_ms", ctypes.c_double),
        ("max_work_ms", ctypes.c_double),
        ("active", ctypes.c_int32),
    ]


class InMeta(ctypes.Structure):
    _fields_ = [
        ("far_seq", ctypes.c_uint64),
        ("adc_start_ns", ctypes.c_uint64),
        ("captured_ns", ctypes.c_uint64),
        ("overruns", ctypes.c_uint64),
        ("seq", ctypes.c_uint64),
    ]


def _resolve_library_path() -> Path:
    current_dir = Path(__file__).resolve().parent
    system = platform.system().lower()
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64"):
        arch = "x64"
    else:
        arch = machine
    if system == "linux":
        path = current_dir / "linux" / arch / "libaudio_io.so"
    elif system == "darwin":
        path = current_dir / "macos" / arch / "libaudio_io.dylib"
    else:
        raise OSError(f"Unsupported platform for libaudio_io: {system}/{arch}")
    if not path.is_file():
        raise FileNotFoundError(f"libaudio_io binary not found: {path}")
    return path


def load_library() -> ctypes.CDLL:
    global _LIB_CACHE
    with _LIB_LOCK:
        if _LIB_CACHE is not None:
            return _LIB_CACHE
        lib_path = _resolve_library_path()
        lib = ctypes.CDLL(str(lib_path))

        lib.audio_io_alsa_available.argtypes = []
        lib.audio_io_alsa_available.restype = ctypes.c_int

        lib.audio_io_apply_gain_i16.argtypes = [
            ctypes.POINTER(ctypes.c_int16),
            ctypes.POINTER(ctypes.c_int16),
            ctypes.c_int,
            ctypes.c_float,
        ]
        lib.audio_io_apply_gain_i16.restype = None

        lib.audio_io_dsp_decim3_test.argtypes = [
            ctypes.POINTER(ctypes.c_int16),
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int16),
        ]
        lib.audio_io_dsp_decim3_test.restype = ctypes.c_int

        lib.audio_io_dsp_upsamp3_test.argtypes = [
            ctypes.POINTER(ctypes.c_int16),
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int16),
        ]
        lib.audio_io_dsp_upsamp3_test.restype = ctypes.c_int

        if platform.system().lower() == "linux":
            lib.audio_io_out_open.argtypes = [
                ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_char_p, ctypes.c_int,
            ]
            lib.audio_io_out_open.restype = ctypes.c_void_p

            lib.audio_io_out_write.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16),
                ctypes.c_int, ctypes.c_int, ctypes.c_uint32,
            ]
            lib.audio_io_out_write.restype = ctypes.c_int

            lib.audio_io_out_flush.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            lib.audio_io_out_flush.restype = None

            lib.audio_io_out_set_gain.argtypes = [ctypes.c_void_p, ctypes.c_float]
            lib.audio_io_out_set_gain.restype = None

            lib.audio_io_out_set_opus_fed.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.audio_io_out_set_opus_fed.restype = None

            lib.audio_io_out_set_track_far_drops.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.audio_io_out_set_track_far_drops.restype = None

            lib.audio_io_out_reset_ref.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            lib.audio_io_out_reset_ref.restype = None

            lib.audio_io_out_drain_far.argtypes = [
                ctypes.c_void_p, ctypes.c_uint64,
                ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
            ]
            lib.audio_io_out_drain_far.restype = ctypes.c_int

            lib.audio_io_out_drain_mouth.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16),
                ctypes.c_int, ctypes.POINTER(ctypes.c_double),
            ]
            lib.audio_io_out_drain_mouth.restype = ctypes.c_int

            lib.audio_io_out_get_stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(OutStats)]
            lib.audio_io_out_get_stats.restype = None

            lib.audio_io_out_close.argtypes = [ctypes.c_void_p]
            lib.audio_io_out_close.restype = None

            lib.audio_io_in_open.argtypes = [
                ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                ctypes.c_char_p, ctypes.c_int,
            ]
            lib.audio_io_in_open.restype = ctypes.c_void_p

            lib.audio_io_in_set_linked_out.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            lib.audio_io_in_set_linked_out.restype = None

            lib.audio_io_in_clear.argtypes = [ctypes.c_void_p]
            lib.audio_io_in_clear.restype = None

            lib.audio_io_in_read.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16),
                ctypes.c_int, ctypes.c_int, ctypes.POINTER(InMeta),
            ]
            lib.audio_io_in_read.restype = ctypes.c_int

            lib.audio_io_in_get_stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(InStats)]
            lib.audio_io_in_get_stats.restype = None

            lib.audio_io_in_close.argtypes = [ctypes.c_void_p]
            lib.audio_io_in_close.restype = None

        _LIB_CACHE = lib
        return lib


def alsa_available() -> bool:
    try:
        return bool(load_library().audio_io_alsa_available())
    except (OSError, FileNotFoundError, AttributeError):
        return False


class NativeAlsaOutput:
    """Zero-GIL C ALSA playback engine with sample-synced far reference."""

    def __init__(self, device: str, app_rate: int = 16000, period_ms: int = 20, buffer_ms: int = 60):
        self._lib = load_library()
        self._lock = threading.Lock()
        self.device = device
        self.app_rate = int(app_rate)
        err = ctypes.create_string_buffer(256)
        handle = self._lib.audio_io_out_open(
            device.encode("utf-8"), int(app_rate), int(period_ms), int(buffer_ms), err, len(err)
        )
        if not handle:
            msg = err.value.decode("utf-8", errors="replace") or f"failed to open ALSA output {device}"
            raise RuntimeError(msg)
        self._handle = handle
        self._far_buf = (ctypes.c_int16 * max(4096, self.app_rate))()
        self._mouth_buf = (ctypes.c_int16 * max(1024, self.app_rate // 10))()
        self._stats = OutStats()
        st = self.stats()
        self.hw_rate = int(st.hw_rate)
        self.hw_channels = int(st.hw_channels)
        self.period_frames = int(st.period_frames)
        self.buffer_frames = int(st.buffer_frames)

    @property
    def handle(self):
        return self._handle

    @property
    def active(self) -> bool:
        if not self._handle:
            return False
        return bool(self.stats().active)

    @property
    def latency(self) -> float:
        if not self._handle:
            return 0.0
        st = self.stats()
        if st.hw_rate <= 0:
            return 0.0
        # Report actual negotiated steady-state ALSA queue depth (buffer - period),
        # matching PortAudio's stream.latency semantics.
        frames = max(st.period_frames, st.buffer_frames - st.period_frames)
        return frames / float(st.hw_rate)

    def write(self, pcm: bytes, *, is_speech: bool = True, generation: int = 0) -> int:
        if not self._handle or not pcm:
            return 0
        n_samples = len(pcm) // 2
        if n_samples <= 0:
            return 0
        raw = pcm if isinstance(pcm, bytes) else bytes(pcm)
        ptr = ctypes.cast(ctypes.c_char_p(raw), ctypes.POINTER(ctypes.c_int16))
        return int(self._lib.audio_io_out_write(
            self._handle, ptr, n_samples, 1 if is_speech else 0, int(generation) & 0xFFFFFFFF
        ))

    def flush(self, new_generation: int):
        if self._handle:
            self._lib.audio_io_out_flush(self._handle, int(new_generation) & 0xFFFFFFFF)

    def set_gain(self, gain: float):
        if self._handle:
            self._lib.audio_io_out_set_gain(self._handle, float(gain))

    def set_opus_fed(self, fed: bool):
        if self._handle:
            self._lib.audio_io_out_set_opus_fed(self._handle, 1 if fed else 0)

    def set_track_far_drops(self, enabled: bool):
        if self._handle:
            self._lib.audio_io_out_set_track_far_drops(self._handle, 1 if enabled else 0)

    def reset_ref(self, new_ref_gen: int):
        if self._handle:
            self._lib.audio_io_out_reset_ref(self._handle, int(new_ref_gen) & 0xFFFFFFFF)

    def drain_far(self, through_seq: int = 0) -> bytes:
        if not self._handle:
            return b""
        n = int(self._lib.audio_io_out_drain_far(
            self._handle, int(through_seq), self._far_buf, len(self._far_buf)
        ))
        if n <= 0:
            return b""
        return ctypes.string_at(self._far_buf, n * 2)

    def drain_mouth(self):
        """Return (pcm_bytes, dac_time_s) or None when empty."""
        if not self._handle:
            return None
        dac_time = ctypes.c_double(0.0)
        n = int(self._lib.audio_io_out_drain_mouth(
            self._handle, self._mouth_buf, len(self._mouth_buf), ctypes.byref(dac_time)
        ))
        if n <= 0:
            return None
        return ctypes.string_at(self._mouth_buf, n * 2), float(dac_time.value)

    def stats(self) -> OutStats:
        st = OutStats()
        if self._handle:
            self._lib.audio_io_out_get_stats(self._handle, ctypes.byref(st))
        return st

    def close(self):
        with self._lock:
            h, self._handle = self._handle, None
        if h:
            self._lib.audio_io_out_close(h)


class NativeAlsaInput:
    """Zero-GIL C ALSA capture engine with anti-aliasing 3:1 FIR decimation."""

    def __init__(
        self,
        device: str,
        app_rate: int = 16000,
        hw_rate_hint: int = 0,
        channels: int = 1,
        period_ms: int = 20,
        buffer_ms: int = 80,
        linked_out: NativeAlsaOutput = None,
    ):
        self._lib = load_library()
        self._lock = threading.Lock()
        self.device = device
        self.app_rate = int(app_rate)
        self.channels = int(channels)
        err = ctypes.create_string_buffer(256)
        out_ptr = linked_out.handle if linked_out is not None else None
        handle = self._lib.audio_io_in_open(
            device.encode("utf-8"),
            int(app_rate),
            int(hw_rate_hint or 0),
            int(channels),
            int(period_ms),
            int(buffer_ms),
            out_ptr,
            err,
            len(err),
        )
        if not handle:
            msg = err.value.decode("utf-8", errors="replace") or f"failed to open ALSA input {device}"
            raise RuntimeError(msg)
        self._handle = handle
        self._read_buf = None
        self._read_buf_samples = 0
        st = self.stats()
        self.hw_rate = int(st.hw_rate)
        self.hw_channels = int(st.hw_channels)
        self.period_frames = int(st.period_frames)
        self.buffer_frames = int(st.buffer_frames)

    @property
    def active(self) -> bool:
        if not self._handle:
            return False
        return bool(self.stats().active)

    @property
    def latency(self) -> float:
        if not self._handle:
            return 0.0
        st = self.stats()
        if st.hw_rate <= 0:
            return 0.0
        return st.period_frames / float(st.hw_rate)

    def set_linked_out(self, linked_out: NativeAlsaOutput):
        if self._handle:
            out_ptr = linked_out.handle if linked_out is not None else None
            self._lib.audio_io_in_set_linked_out(self._handle, out_ptr)

    def clear(self):
        if self._handle:
            self._lib.audio_io_in_clear(self._handle)

    def read(self, req_frames: int, timeout_ms: int = 50):
        """Read req_frames (interleaved app_rate int16).

        Returns (pcm_bytes, InMeta) on success, None on timeout, or False when closed.
        """
        h = self._handle
        if not h:
            return False
        need_samples = int(req_frames) * self.channels
        if self._read_buf is None or self._read_buf_samples < need_samples:
            self._read_buf = (ctypes.c_int16 * need_samples)()
            self._read_buf_samples = need_samples
        meta = InMeta()
        rc = int(self._lib.audio_io_in_read(
            h, self._read_buf, int(req_frames), int(timeout_ms), ctypes.byref(meta)
        ))
        if rc < 0:
            return False
        if rc == 0:
            return None
        return ctypes.string_at(self._read_buf, rc * self.channels * 2), meta

    def stats(self) -> InStats:
        st = InStats()
        if self._handle:
            self._lib.audio_io_in_get_stats(self._handle, ctypes.byref(st))
        return st

    def close(self):
        with self._lock:
            h, self._handle = self._handle, None
        if h:
            self._lib.audio_io_in_close(h)
