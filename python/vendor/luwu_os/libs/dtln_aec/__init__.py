"""Pure-C NEON DTLN-AEC 128 wrapper and GCC-PHAT reference delay tracker."""
import ctypes
import os
from pathlib import Path
import platform
import threading

import numpy as np

MODE_FP32 = 0
MODE_W8A32 = 1
MODE_W8A8 = 2
MODE_HYBRID = 3

MODE_NAMES = {
    "fp32": MODE_FP32,
    "w8a32": MODE_W8A32,
    "w8a8": MODE_W8A8,
    "hybrid": MODE_HYBRID,
}

_LIB_LOCK = threading.Lock()
_LIB_CACHE = None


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
        path = current_dir / "linux" / arch / "libdtln_aec.so"
    elif system == "darwin":
        path = current_dir / "macos" / arch / "libdtln_aec.dylib"
    else:
        raise OSError(f"Unsupported platform for libdtln_aec: {system}/{arch}")
    if not path.is_file():
        raise FileNotFoundError(f"libdtln_aec binary not found: {path}")
    return path


def load_library() -> ctypes.CDLL:
    global _LIB_CACHE
    with _LIB_LOCK:
        if _LIB_CACHE is not None:
            return _LIB_CACHE
        lib_path = _resolve_library_path()
        lib = ctypes.CDLL(str(lib_path))
        lib.dtln_create.argtypes = [ctypes.c_char_p, ctypes.c_int]
        lib.dtln_create.restype = ctypes.c_void_p
        lib.dtln_destroy.argtypes = [ctypes.c_void_p]
        lib.dtln_destroy.restype = None
        lib.dtln_reset.argtypes = [ctypes.c_void_p]
        lib.dtln_reset.restype = None
        lib.dtln_has_neon.argtypes = []
        lib.dtln_has_neon.restype = ctypes.c_int
        lib.dtln_process_frames.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
            ctypes.c_int,
        ]
        lib.dtln_process_frames.restype = None
        lib.dtln_process_samples.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
        ]
        lib.dtln_process_samples.restype = None
        _LIB_CACHE = lib
        return lib


def default_weights_path() -> Path:
    return Path(__file__).resolve().parent / "dtln_aec_128_int8.bin"


def resolve_mode(mode=None) -> int:
    if mode is None:
        env_mode = os.environ.get("XIAOZHI_DTLN_MODE", "w8a8").strip().lower()
        return MODE_NAMES.get(env_mode, MODE_W8A8)
    if isinstance(mode, str):
        key = mode.strip().lower()
        if key not in MODE_NAMES:
            raise ValueError(f"Unknown DTLN mode: {mode!r}")
        return MODE_NAMES[key]
    if mode not in (MODE_FP32, MODE_W8A32, MODE_W8A8, MODE_HYBRID):
        raise ValueError(f"Unknown DTLN mode: {mode!r}")
    return int(mode)


def estimate_gcc_phat_delay_ms(
    near_seg: np.ndarray,
    ref_hist: np.ndarray,
    sample_rate: int = 16000,
    decimation: int = 4,
    min_lag_ms: float = 0.0,
    max_lag_ms: float = 1500.0,
    min_rms: float = 0.004,
    ref_seg_min_rms: float = 0.004,
):
    """Estimate causal echo lag (ms) where near_seg matches ref_hist tail - lag.

    Returns (delay_ms, psr) or (None, 0.0) when energy is too low or invalid.
    ``ref_seg_min_rms`` rejects peaks whose aligned reference segment is near-silent:
    PHAT whitening otherwise turns cue tails / dither into confident-looking peaks.
    """
    n_n = (len(near_seg) // decimation) * decimation
    n_r = (len(ref_hist) // decimation) * decimation
    if n_n < decimation * 64 or n_r <= n_n:
        return None, 0.0
    x = near_seg[-n_n:].reshape(-1, decimation).mean(axis=1).astype(np.float32)
    y = ref_hist[-n_r:].reshape(-1, decimation).mean(axis=1).astype(np.float32)
    x = x - float(x.mean())
    y = y - float(y.mean())
    if float(np.sqrt(np.mean(x * x))) < min_rms or float(np.sqrt(np.mean(y * y))) < min_rms:
        return None, 0.0

    nfft = 1 << int(np.ceil(np.log2(len(x) + len(y))))
    gx = np.fft.rfft(x, n=nfft)
    gy = np.fft.rfft(y, n=nfft)
    cross = gx * np.conj(gy)
    cross /= np.abs(cross) + 1e-8
    cc = np.fft.irfft(cross, n=nfft)

    sr_d = sample_rate // decimation
    min_d = max(0, int(min_lag_ms * sr_d / 1000.0))
    max_d = min(len(y) - len(x), int(max_lag_ms * sr_d / 1000.0))
    if max_d <= min_d:
        return None, 0.0
    base = len(y) - len(x)
    idxs = (np.arange(min_d, max_d + 1) - base) % nfft
    vals = cc[idxs]
    best_idx = int(np.argmax(vals))
    best_d = min_d + best_idx
    peak = float(vals[best_idx])

    guard = max(1, int(0.012 * sr_d))
    mask = np.ones(len(vals), dtype=bool)
    mask[max(0, best_idx - guard) : min(len(vals), best_idx + guard + 1)] = False
    bg = vals[mask]
    if bg.size < 8:
        return None, 0.0
    psr = (peak - float(bg.mean())) / (float(bg.std()) + 1e-9)
    if ref_seg_min_rms > 0.0:
        end = len(y) - best_d
        seg = y[max(0, end - len(x)):end]
        if seg.size < len(x) // 2 or float(np.sqrt(np.mean(seg * seg))) < ref_seg_min_rms:
            return None, 0.0
    return best_d * 1000.0 / sr_d, psr


class GccPhatDelayTracker:
    """Lightweight causal delay tracker feeding DTLN-AEC with an optimal lead."""

    def __init__(
        self,
        sample_rate: int = 16000,
        initial_delay_ms: float = 550.0,
        causal_lead_ms: float = 40.0,
        min_lag_ms: float = 0.0,
        max_lag_ms: float = 1500.0,
        near_window_ms: float = 420.0,
        check_interval_ms: float = 240.0,
        psr_lock: float = 10.0,
        psr_fast_lock: float = 19.0,
        psr_track: float = 14.5,
        psr_fast_relock: float = 18.0,
        fast_relock_jump_ms: float = 130.0,
        consistency_ms: float = 20.0,
        drift_step_ms: float = 35.0,
        track_confirmations: int = 4,
        safe_reset_cap_ms: float = 560.0,
    ):
        self.sample_rate = int(sample_rate)
        self.causal_lead_ms = float(causal_lead_ms)
        self.min_lag_ms = max(0.0, float(min_lag_ms))
        self.max_lag_ms = float(max_lag_ms)
        self.psr_lock = float(psr_lock)
        self.psr_fast_lock = float(psr_fast_lock)
        self.psr_track = float(psr_track)
        self.psr_fast_relock = float(psr_fast_relock)
        self.fast_relock_jump_ms = float(fast_relock_jump_ms)
        self.consistency_ms = float(consistency_ms)
        self.drift_step_ms = float(drift_step_ms)
        self.track_confirmations = max(2, int(track_confirmations))
        self.safe_reset_cap_ms = float(safe_reset_cap_ms)

        self.estimated_delay_ms = max(0.0, min(self.max_lag_ms, float(initial_delay_ms)))
        self.locked = False
        self.last_psr = 0.0

        self._near_len = max(1600, int(round(near_window_ms * self.sample_rate / 1000.0)))
        self._near_hist = np.zeros(self._near_len, dtype=np.float32)
        self._check_interval_samples = max(1600, int(round(check_interval_ms * self.sample_rate / 1000.0)))
        self._unlocked_check_interval_samples = max(1600, self._check_interval_samples // 2)
        self._samples_since_check = 0
        self._pending_delay_ms = None
        self._pending_count = 0

    @property
    def effective_delay_samples(self) -> int:
        effective_ms = max(0.0, self.estimated_delay_ms - self.causal_lead_ms)
        return int(round(effective_ms * self.sample_rate / 1000.0))

    def reset_window(self, *, keep_lock: bool = False):
        self._near_hist.fill(0.0)
        self._samples_since_check = 0
        self._pending_delay_ms = None
        self._pending_count = 0
        if not keep_lock:
            self.locked = False
            # Keep pre-lock delay conservatively low so ALSA phase restarts
            # never start non-causal (late reference ruins DTLN-AEC).
            if self.estimated_delay_ms > self.safe_reset_cap_ms:
                self.estimated_delay_ms = self.safe_reset_cap_ms

    def push_near(self, near_f32: np.ndarray) -> bool:
        """Append near samples; returns True when ready for a periodic GCC-PHAT check."""
        n = len(near_f32)
        if n <= 0:
            return False
        if n >= self._near_len:
            self._near_hist[:] = near_f32[-self._near_len :]
        else:
            self._near_hist[:-n] = self._near_hist[n:]
            self._near_hist[-n:] = near_f32
        self._samples_since_check += n
        interval = self._check_interval_samples if self.locked else self._unlocked_check_interval_samples
        if self._samples_since_check >= interval:
            self._samples_since_check = 0
            return True
        return False

    def estimate(self, near_hist_f32: np.ndarray, ref_hist_f32: np.ndarray):
        """Pure read-only GCC-PHAT estimate so callers can run FFT without holding locks."""
        return estimate_gcc_phat_delay_ms(
            near_hist_f32,
            ref_hist_f32,
            sample_rate=self.sample_rate,
            min_lag_ms=self.min_lag_ms,
            max_lag_ms=self.max_lag_ms,
        )

    def apply_measurement(self, delay_ms, psr: float):
        """Apply one GCC-PHAT measurement to tracker state.

        Returns (updated, delay_ms, psr).
        """
        self.last_psr = psr
        if delay_ms is None:
            return False, self.estimated_delay_ms, 0.0

        threshold = self.psr_track if self.locked else self.psr_lock
        if psr < threshold:
            return False, self.estimated_delay_ms, psr

        # Strong unambiguous echo peak locks immediately on startup or after a major ALSA jump.
        if not self.locked and psr >= self.psr_fast_lock:
            self.estimated_delay_ms = delay_ms
            self.locked = True
            self._pending_delay_ms = None
            self._pending_count = 0
            return True, self.estimated_delay_ms, psr
        if (
            self.locked
            and psr >= self.psr_fast_relock
            and (
                abs(delay_ms - self.estimated_delay_ms) >= self.fast_relock_jump_ms
                or (self.estimated_delay_ms - delay_ms) >= 55.0
            )
        ):
            self.estimated_delay_ms = delay_ms
            self._pending_delay_ms = None
            self._pending_count = 0
            return True, self.estimated_delay_ms, psr

        if self.locked and abs(delay_ms - self.estimated_delay_ms) < self.drift_step_ms:
            self._pending_delay_ms = None
            self._pending_count = 0
            return False, self.estimated_delay_ms, psr

        needed = self.track_confirmations if self.locked else 2
        if self._pending_delay_ms is not None and abs(delay_ms - self._pending_delay_ms) <= self.consistency_ms:
            self._pending_count += 1
            # Running average of consistent candidate checks.
            self._pending_delay_ms = (
                self._pending_delay_ms * (self._pending_count - 1) + delay_ms
            ) / self._pending_count
            if self._pending_count >= needed:
                candidate = self._pending_delay_ms
                self._pending_delay_ms = None
                self._pending_count = 0
                if not self.locked or abs(candidate - self.estimated_delay_ms) >= self.drift_step_ms:
                    self.estimated_delay_ms = candidate
                    self.locked = True
                    return True, self.estimated_delay_ms, psr
            return False, self.estimated_delay_ms, psr

        self._pending_delay_ms = delay_ms
        self._pending_count = 1
        return False, self.estimated_delay_ms, psr

    def apply_residual(self, err_ms, abs_delay_ms, psr: float):
        """Apply one burst-invariant residual error measurement against the steady read cursor.

        err_ms = desired_read_pos - current_read_pos (in ms):
          > 0 means read cursor lags behind (non-causal risk; advance read_pos forward)
          < 0 means read cursor leads too far (step read_pos backward)

        Returns (updated, correction_ms, psr).
        """
        self.last_psr = psr
        if abs_delay_ms is None or err_ms is None:
            return False, 0.0, 0.0

        threshold = self.psr_track if self.locked else self.psr_lock
        if psr < threshold:
            return False, 0.0, psr

        # Initial lock (startup or post-ALSA-restart): lock immediately on strong peak.
        if not self.locked and psr >= self.psr_fast_lock:
            self.estimated_delay_ms = float(abs_delay_ms)
            self.locked = True
            self._pending_delay_ms = None
            self._pending_count = 0
            return True, float(err_ms), psr

        # Once locked, err_ms is invariant to PortAudio output/input burst jitter:
        # steady-state |err_ms| stays near 0 ms, so a 20 ms deadband prevents jitter.
        if self.locked and abs(err_ms) < 20.0:
            self._pending_delay_ms = None
            self._pending_count = 0
            return False, 0.0, psr

        # Fast rescue ONLY if genuinely non-causal (err_ms >= +35 ms -> lead dropped < 5 ms)
        # with a very clear echo peak. Large negative err_ms spikes (e.g. harmonic peaks
        # at longer lags) must go through multi-check confirmation so a single spurious
        # peak never hijacks a locked cursor.
        if (
            self.locked
            and psr >= max(self.psr_fast_relock, 20.0)
            and err_ms >= 35.0
        ):
            self.estimated_delay_ms = float(abs_delay_ms)
            self._pending_delay_ms = None
            self._pending_count = 0
            return True, float(err_ms), psr

        needed = 3 if (self.locked or psr < 15.0) else 2
        if self._pending_delay_ms is not None and abs(err_ms - self._pending_delay_ms) <= self.consistency_ms:
            self._pending_count += 1
            self._pending_delay_ms = (
                self._pending_delay_ms * (self._pending_count - 1) + err_ms
            ) / self._pending_count
            if self._pending_count >= needed:
                correction = float(self._pending_delay_ms)
                self._pending_delay_ms = None
                self._pending_count = 0
                if not self.locked or abs(correction) >= 20.0:
                    self.estimated_delay_ms = float(abs_delay_ms)
                    self.locked = True
                    return True, correction, psr
            return False, 0.0, psr

        self._pending_delay_ms = float(err_ms)
        self._pending_count = 1
        return False, 0.0, psr

    def check(self, ref_hist_f32: np.ndarray):
        """Run one GCC-PHAT check against ref_hist_f32.

        Returns (updated, delay_ms, psr).
        """
        delay_ms, psr = self.estimate(self._near_hist, ref_hist_f32)
        return self.apply_measurement(delay_ms, psr)


class DtlnAecEngine:
    """Streaming pure-C DTLN-AEC 128 processor with silence-hangover auto-bypass."""

    FAR_ACTIVE_PEAK = 16  # PCM16 threshold (~-66 dBFS)

    def __init__(
        self,
        sample_rate: int = 16000,
        weights_path=None,
        mode=None,
        hangover_ms: float = 1200.0,
    ):
        if sample_rate != 16000:
            raise ValueError(f"DTLN-AEC 128 requires 16000 Hz audio, got {sample_rate}")
        self.sample_rate = sample_rate
        self.mode = resolve_mode(mode)
        self._lib = load_library()
        wpath = Path(weights_path) if weights_path is not None else default_weights_path()
        if not wpath.is_file():
            raise FileNotFoundError(f"DTLN-AEC weights not found: {wpath}")
        self.weights_path = wpath
        self._handle = self._lib.dtln_create(str(wpath).encode("utf-8"), self.mode)
        if not self._handle:
            raise RuntimeError(f"dtln_create failed for {wpath} (mode={self.mode})")
        self._lock = threading.Lock()
        self._hangover_max = max(0, int(round(hangover_ms * sample_rate / 1000.0)))
        self._hangover_rem = 0
        self._active = False
        self._fade_samples = min(160, int(round(0.010 * sample_rate)))

    @property
    def has_neon(self) -> bool:
        return bool(self._lib.dtln_has_neon())

    @property
    def active(self) -> bool:
        return self._active

    def reset(self, *, keep_hangover: bool = False):
        with self._lock:
            if self._handle:
                self._lib.dtln_reset(self._handle)
            if not keep_hangover:
                self._hangover_rem = 0
                self._active = False

    def process_pcm16(self, near: bytes, far: bytes) -> bytes:
        """Process one mono 16 kHz PCM16 near/far block and return cleaned PCM16 bytes."""
        n_bytes = min(len(near), len(far)) & ~1
        if n_bytes <= 0:
            return near
        with self._lock:
            if not self._handle:
                return near
            near_i16 = np.frombuffer(near[:n_bytes], dtype="<i2")
            far_i16 = np.frombuffer(far[:n_bytes], dtype="<i2")
            n_samp = near_i16.size

            far_has_signal = int(np.max(np.abs(far_i16.astype(np.int32)))) > self.FAR_ACTIVE_PEAK
            exiting = False
            if far_has_signal:
                self._hangover_rem = self._hangover_max
                self._active = True
            elif self._hangover_rem > 0:
                self._hangover_rem = max(0, self._hangover_rem - n_samp)
                if self._hangover_rem == 0:
                    exiting = True
            else:
                # Idle / silent far-end beyond hangover: zero-CPU raw pass-through.
                return near

            near_f32 = np.ascontiguousarray(near_i16, dtype=np.float32) * (1.0 / 32768.0)
            far_f32 = np.ascontiguousarray(far_i16, dtype=np.float32) * (1.0 / 32768.0)
            out_f32 = np.empty(n_samp, dtype=np.float32)

            self._lib.dtln_process_samples(
                self._handle,
                near_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                far_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                out_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                n_samp,
            )

            # Anti-blowup energy guard: valid echo cancellation cannot legitimately
            # output louder energy than near itself. Cap unstable/clipped sub-blocks
            # (e.g. heavy mic saturation or transient delay slip) to near_rms.
            sub = 320  # 20 ms at 16 kHz
            for off in range(0, n_samp, sub):
                end = min(n_samp, off + sub)
                n_blk = near_f32[off:end]
                o_blk = out_f32[off:end]
                o_e = float(np.dot(o_blk, o_blk))
                n_e = float(np.dot(n_blk, n_blk))
                if o_e > n_e * 1.1025 and o_e > 1e-5 * (end - off):
                    scale = float(np.sqrt((n_e + 1e-12) / (o_e + 1e-12)))
                    out_f32[off:end] = o_blk * scale

            if exiting:
                fade = min(self._fade_samples, n_samp)
                if fade > 0:
                    alpha = np.linspace(0.0, 1.0, fade, dtype=np.float32)
                    out_f32[-fade:] = out_f32[-fade:] * (1.0 - alpha) + near_f32[-fade:] * alpha
                self._lib.dtln_reset(self._handle)
                self._active = False

            out_i16 = np.clip(np.rint(out_f32 * 32768.0), -32768.0, 32767.0).astype("<i2")
            if n_bytes == len(near):
                return out_i16.tobytes()
            return out_i16.tobytes() + near[n_bytes:]

    def close(self):
        with self._lock:
            handle = self._handle
            self._handle = None
            self._hangover_rem = 0
            self._active = False
            if handle:
                try:
                    self._lib.dtln_destroy(handle)
                except Exception:
                    pass

    def __del__(self):
        self.close()
