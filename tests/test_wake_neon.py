"""Unit tests for the zero-dependency pure-C ARMv8 NEON WakeWord engine."""
import importlib.util
import os
from pathlib import Path
import platform
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'python/vendor/luwu_os'
XIAOYA = ROOT / 'python/models/xiaoya.onnx'
HEY_DUCKY = ROOT / 'python/models/hey_ducky.onnx'
XIAOLU = VENDOR / 'model/xiaolu_classmate.onnx'


def _load_wakeword_module():
    spec = importlib.util.spec_from_file_location('wake_neon_mgr_test', VENDOR / 'apps/ai/wakeword_manager.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, LUWU_ROOT=str(VENDOR)):
        spec.loader.exec_module(module)
    return module


def _native_lib_supported():
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    return (sys_name in ('linux', 'darwin')) and (mach in ('arm64', 'aarch64'))


@unittest.skipUnless(importlib.util.find_spec('numpy') and _native_lib_supported(),
                     'Pure-C NEON wakeword tests require numpy on ARM64 Linux/macOS')
class WakeNeonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(VENDOR) not in sys.path:
            sys.path.insert(0, str(VENDOR))
        cls.mgr_module = _load_wakeword_module()
        cls.WakeWordManager = cls.mgr_module.WakeWordManager

    def test_zero_onnxruntime_import_for_xiaoya_and_hey_ducky(self):
        script = f"""
import importlib.util, os, sys
from pathlib import Path
import numpy as np

class BlockORT:
    def find_spec(self, fullname, path, target=None):
        if fullname == 'onnxruntime' or fullname.startswith('onnxruntime.'):
            raise ImportError('onnxruntime must not be imported in pure-C wake_neon mode')
        return None

sys.meta_path.insert(0, BlockORT())
os.environ['LUWU_ROOT'] = {str(VENDOR)!r}
spec = importlib.util.spec_from_file_location('ww_mod', {str(VENDOR / 'apps/ai/wakeword_manager.py')!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

audio = np.random.default_rng(123).normal(0, 0.05, 32000).astype(np.float32)
for model_path in ({str(XIAOYA)!r}, {str(HEY_DUCKY)!r}):
    m = mod.WakeWordManager(
        model_path=model_path,
        input_scale=1.,
        stride_duration=.08,
        cooldown_sec=2.,
        backend='auto',
    )
    assert m.is_available(), model_path
    assert m._load_model(), model_path
    assert m._active_backend == 'wake_neon', m._active_backend
    assert m._capture_stats['backend'] == 'wake_neon'
    score = m._predict(audio)
    assert 0.0 <= score <= 1.0, score
    m.cleanup()
assert 'onnxruntime' not in sys.modules
"""
        r = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_incremental_mel_and_embeddings_match_full_graph(self):
        import numpy as np
        from libs.wake_neon import NeonWakeEngine, WAKE_MODE_W8A8, WAKE_MODE_W8A32

        rng = np.random.default_rng(74)
        stream = rng.normal(0, 0.04, 32000 + 15 * 1280).astype(np.float32)
        t = np.arange(len(stream), dtype=np.float32) / 16000.0
        stream += (0.12 * np.sin(2 * np.pi * 440.0 * t) + 0.06 * np.sin(2 * np.pi * 1120.0 * t)).astype(np.float32)
        stream[38000:] *= 2.5  # gain jump

        for mode in (WAKE_MODE_W8A8, WAKE_MODE_W8A32):
            with self.subTest(mode=mode):
                eng_inc = NeonWakeEngine(XIAOYA, mode=mode)
                eng_ref = NeonWakeEngine(XIAOYA, mode=mode)
                try:
                    self.assertTrue(eng_inc.has_neon)
                    mel0_inc = eng_inc.mel_full(stream[:32000])
                    mel0_ref = eng_ref.mel_full(stream[:32000])
                    np.testing.assert_allclose(mel0_inc, mel0_ref, atol=1e-6)
                    for step in range(1, 16):
                        start = step * 1280
                        mel_inc = eng_inc.mel_step80(stream[start + 32000 - 1280 : start + 32000])
                        mel_ref = eng_ref.mel_full(stream[start : start + 32000])
                        max_err = float(np.max(np.abs(mel_inc - mel_ref)))
                        self.assertLess(max_err, 5e-5, f'step={step} max_err={max_err}')
                finally:
                    eng_inc.close()
                    eng_ref.close()

    @unittest.skipUnless(importlib.util.find_spec('onnxruntime'),
                         'onnxruntime needed for cross-backend numerical accuracy check')
    def test_neon_matches_onnxruntime_for_xiaoya_and_hey_ducky(self):
        import numpy as np

        rng = np.random.default_rng(2026)
        t = np.arange(32000, dtype=np.float32) / 16000.0
        waveforms = [
            np.zeros(32000, dtype=np.float32),
            (0.08 * np.sin(2 * np.pi * 260 * t) + 0.04 * np.sin(2 * np.pi * 890 * t)).astype(np.float32),
            rng.normal(0, 0.05, 32000).astype(np.float32),
        ]

        for model_path in (XIAOYA, HEY_DUCKY):
            with self.subTest(model=model_path.name):
                m_neon = self.WakeWordManager(
                    model_path=str(model_path), input_scale=1., stride_duration=.08,
                    cooldown_sec=2., backend='neon',
                )
                m_onnx = self.WakeWordManager(
                    model_path=str(model_path), input_scale=1., stride_duration=.08,
                    cooldown_sec=2., backend='onnx',
                )
                try:
                    self.assertTrue(m_neon._load_model())
                    self.assertTrue(m_onnx._load_model())
                    for idx, wav in enumerate(waveforms):
                        mel_neon = m_neon._compute_mel(wav)
                        mel_onnx = m_onnx._compute_mel(wav)
                        self.assertLess(float(np.max(np.abs(mel_neon - mel_onnx))), 5e-4, f'mel idx={idx}')

                        emb_neon = m_neon._compute_embeddings(mel_neon)
                        emb_onnx = m_onnx._compute_embeddings(mel_onnx)
                        cos = np.sum(emb_neon * emb_onnx, axis=1) / (
                            np.linalg.norm(emb_neon, axis=1) * np.linalg.norm(emb_onnx, axis=1) + 1e-8
                        )
                        min_cos = 0.995
                        self.assertGreater(float(np.mean(cos)), min_cos, f'emb cos idx={idx}')

                        score_neon = m_neon._predict(wav)
                        score_onnx = m_onnx._predict(wav)
                        self.assertLess(abs(score_neon - score_onnx), 0.02,
                                        f'score idx={idx}: neon={score_neon} onnx={score_onnx}')
                finally:
                    m_neon.cleanup()
                    m_onnx.cleanup()

    @unittest.skipUnless(importlib.util.find_spec('onnxruntime'),
                         'onnxruntime needed to verify legacy ONNX fallback')
    def test_auto_backend_falls_back_to_onnx_for_legacy_models(self):
        m = self.WakeWordManager(model_path=str(XIAOLU), backend='auto')
        try:
            self.assertTrue(m.is_available())
            self.assertTrue(m._load_model())
            self.assertEqual(m._active_backend, 'onnxruntime')
            self.assertEqual(m._capture_stats['backend'], 'onnxruntime')
        finally:
            m.cleanup()

    def test_listen_loop_incremental_sync_across_pause_and_reset(self):
        import numpy as np

        rng = np.random.default_rng(99)
        chunks = [rng.normal(0, 0.04, 1280).astype(np.float32) for _ in range(62)]
        # Pause detection on chunks 28..30 (e.g. LISTENING), then inject reset at 35.
        scored = []
        chunk_idx = {'i': 0}

        def context():
            i = chunk_idx['i']
            return None if 28 <= i <= 30 else ('idle', 0)

        m = self.WakeWordManager(
            model_path=str(XIAOYA), input_scale=1., threshold=2.0,
            stride_duration=.08, cooldown_sec=2., shared_input=True,
            detection_context=context, backend='neon',
        )
        ref = self.WakeWordManager(
            model_path=str(XIAOYA), input_scale=1., threshold=2.0,
            stride_duration=.08, cooldown_sec=2., backend='neon',
        )
        self.assertTrue(ref._load_model())
        orig_predict = m._predict

        def feed_range(start_idx, end_idx, seq_offset=0):
            for idx in range(start_idx, end_idx + 1):
                arr = chunks[idx - 1]
                pcm = np.clip(np.round(arr * 32768.0), -32768, 32767).astype('<i2').tobytes()
                m.feed_pcm(pcm, 0.0, 0, idx + seq_offset)

        def tracking_predict(window):
            s = orig_predict(window)
            cur = chunk_idx['i']
            scored.append((cur, s, window.copy()))
            if cur == 25:
                feed_range(26, 34, seq_offset=0)
            elif cur == 34:
                # Sequence gap forces discontinuity reset, then 28 chunks re-warm + score
                feed_range(35, 62, seq_offset=5)
            return s

        m._predict = tracking_predict
        orig_chunks = m._capture_chunks

        def counted_chunks(q):
            for item in orig_chunks(q):
                chunk_idx['i'] += 1
                yield item

        m._capture_chunks = counted_chunks
        m._max_embeds_per_step = None  # Verify immediate bit-exact scoring on chunk 25/59.
        m._on_ready = lambda: feed_range(1, 25, seq_offset=0)
        m._running = True
        try:
            with patch('time.monotonic', return_value=0.0), \
                 patch('time.sleep', side_effect=lambda _: setattr(m, '_running', False)):
                m._listen_loop()
            scored_ids = [idx for idx, _, _ in scored]
            self.assertEqual(scored_ids, [25, 26, 27, 31, 32, 33, 34, 59, 60, 61, 62])
            self.assertEqual(m._capture_stats['queue_drops'], 0)
            self.assertEqual(m._capture_stats['discontinuities'], 1)
            # Every scored window must match fresh mel_full+embed+classify within float rounding
            for idx, score, win in scored:
                expected = ref._predict(win)
                self.assertAlmostEqual(score, expected, places=4, msg=f'chunk {idx}')
            # Because mel_step80 keeps running during the 3-chunk pause (28..30),
            # resuming on chunk 31 reuses 12/16 cached embeddings instead of missing all 16!
            # Expected misses: 16 (chunk 25) + 1+1 (26,27) + 4 (chunk 31 after 3 skipped)
            #                  + 1+1+1 (32,33,34) + 16 (chunk 59 after reset) + 1+1+1 (60,61,62) = 44
            self.assertLessEqual(m._embedding_cache_misses, 44)
            self.assertGreater(m._embedding_cache_hits, 100)
        finally:
            m.cleanup()
            ref.cleanup()

    def test_invalid_backend_and_neon_constraints(self):
        with self.assertRaises(ValueError):
            self.WakeWordManager(backend='unknown')
        m = self.WakeWordManager(model_path=str(XIAOLU), backend='neon')
        self.assertFalse(m.is_available())
        self.assertFalse(m._load_model())


if __name__ == '__main__':
    unittest.main()
