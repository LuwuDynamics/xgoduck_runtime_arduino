# -*- coding: utf-8 -*-
"""Zero-dependency pure-C ARMv8 NEON WakeWord engine (incremental FFT Mel + INT8 Conv2d/Classifier)."""

import ctypes
import os
import platform
import threading
from pathlib import Path

import numpy as np

WAKE_MODE_W8A32 = 1
WAKE_MODE_W8A8 = 2

_LIB_LOCK = threading.Lock()
_LIB = None


def _library_path() -> Path:
    here = Path(__file__).resolve().parent
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "linux" and mach in ("aarch64", "arm64"):
        return here / "linux" / "arm64" / "libwake_neon.so"
    if sys_name == "darwin" and mach in ("arm64", "aarch64"):
        return here / "macos" / "arm64" / "libwake_neon.dylib"
    return here / "linux" / "arm64" / "libwake_neon.so"


def default_frontend_path() -> Path:
    return Path(__file__).resolve().parent / "wake_frontend_int8.bin"


def classifier_bin_for_model(model_path) -> Path:
    """Resolve companion '<stem>_int8.bin' beside a classifier '.onnx' path."""
    p = Path(model_path)
    if p.suffix == ".bin":
        return p
    return p.with_name(p.stem + "_int8.bin")


def load_library():
    global _LIB
    with _LIB_LOCK:
        if _LIB is not None:
            return _LIB
        lib_path = _library_path()
        if not lib_path.is_file():
            raise FileNotFoundError(f"libwake_neon not found at {lib_path}")
        lib = ctypes.CDLL(str(lib_path))
        f32_p = ctypes.POINTER(ctypes.c_float)
        lib.wake_create.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        lib.wake_create.restype = ctypes.c_void_p
        lib.wake_destroy.argtypes = [ctypes.c_void_p]
        lib.wake_destroy.restype = None
        lib.wake_has_neon.argtypes = []
        lib.wake_has_neon.restype = ctypes.c_int
        lib.wake_reset_mel.argtypes = [ctypes.c_void_p]
        lib.wake_reset_mel.restype = None
        lib.wake_mel_full.argtypes = [ctypes.c_void_p, f32_p, f32_p]
        lib.wake_mel_full.restype = None
        lib.wake_mel_step80.argtypes = [ctypes.c_void_p, f32_p, f32_p]
        lib.wake_mel_step80.restype = ctypes.c_int
        lib.wake_embed_window.argtypes = [ctypes.c_void_p, f32_p, f32_p]
        lib.wake_embed_window.restype = None
        lib.wake_classify.argtypes = [ctypes.c_void_p, f32_p]
        lib.wake_classify.restype = ctypes.c_float
        _LIB = lib
        return _LIB


class NeonWakeEngine:
    """Pure-C NEON wakeword engine for 16 kHz normalized audio (xiaoya / hey_ducky)."""

    def __init__(self, classifier_path, frontend_path=None, mode=None):
        if mode is None:
            env_mode = os.environ.get("XIAOZHI_WAKE_MODE", "w8a8").strip().lower()
            mode = WAKE_MODE_W8A32 if env_mode == "w8a32" else WAKE_MODE_W8A8
        self.mode = int(mode)
        self._lib = load_library()
        fe = Path(frontend_path) if frontend_path is not None else default_frontend_path()
        cl = classifier_bin_for_model(classifier_path)
        if not fe.is_file():
            raise FileNotFoundError(f"Wake frontend weights not found: {fe}")
        if not cl.is_file():
            raise FileNotFoundError(f"Wake classifier weights not found: {cl}")
        self.frontend_path = fe
        self.classifier_path = cl
        self._handle = self._lib.wake_create(str(fe).encode("utf-8"), str(cl).encode("utf-8"), self.mode)
        if not self._handle:
            raise RuntimeError(f"wake_create failed for fe={fe} cls={cl}")
        self._lock = threading.Lock()
        self._mel_out = np.zeros((197, 32), dtype=np.float32)
        self._emb_out = np.zeros(96, dtype=np.float32)

    @property
    def has_neon(self) -> bool:
        return bool(self._lib.wake_has_neon())

    def reset_mel(self):
        with self._lock:
            if self._handle:
                self._lib.wake_reset_mel(self._handle)

    def mel_full(self, audio32000: np.ndarray) -> np.ndarray:
        arr = np.ascontiguousarray(audio32000.reshape(-1), dtype=np.float32)
        if arr.size != 32000:
            raise ValueError(f"Expected 32000 samples, got {arr.size}")
        with self._lock:
            if not self._handle:
                return np.zeros((197, 32), dtype=np.float32)
            self._lib.wake_mel_full(
                self._handle,
                arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._mel_out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            )
            return self._mel_out.copy()

    def mel_step80(self, audio1280: np.ndarray, full_fallback: np.ndarray = None) -> np.ndarray:
        arr = np.ascontiguousarray(audio1280.reshape(-1), dtype=np.float32)
        if arr.size != 1280:
            if full_fallback is not None:
                return self.mel_full(full_fallback)
            raise ValueError(f"Expected 1280 samples, got {arr.size}")
        with self._lock:
            if not self._handle:
                return np.zeros((197, 32), dtype=np.float32)
            rc = self._lib.wake_mel_step80(
                self._handle,
                arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._mel_out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            )
            if rc != 0:
                if full_fallback is None:
                    raise RuntimeError("mel_step80 called before mel_full")
                fb = np.ascontiguousarray(full_fallback.reshape(-1), dtype=np.float32)
                self._lib.wake_mel_full(
                    self._handle,
                    fb.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    self._mel_out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                )
            return self._mel_out.copy()

    def embed_window(self, win_76x32: np.ndarray) -> np.ndarray:
        arr = np.ascontiguousarray(win_76x32, dtype=np.float32)
        if arr.shape != (76, 32):
            raise ValueError(f"Expected (76, 32) mel window, got {arr.shape}")
        with self._lock:
            if not self._handle:
                return np.zeros(96, dtype=np.float32)
            self._lib.wake_embed_window(
                self._handle,
                arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._emb_out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            )
            return self._emb_out.copy()

    def classify(self, emb_16x96: np.ndarray) -> float:
        arr = np.ascontiguousarray(emb_16x96, dtype=np.float32)
        if arr.shape != (16, 96):
            raise ValueError(f"Expected (16, 96) embeddings, got {arr.shape}")
        with self._lock:
            if not self._handle:
                return 0.0
            return float(
                self._lib.wake_classify(
                    self._handle,
                    arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                )
            )

    def close(self):
        with self._lock:
            if self._handle:
                self._lib.wake_destroy(self._handle)
                self._handle = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
