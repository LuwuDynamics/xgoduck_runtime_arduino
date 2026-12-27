"""Unit tests for RouladeRecorder walk / sitstand / roll blackbox logging."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from roulade_recorder import RouladeRecorder  # noqa: E402


def _fake_fb(seq=1):
    return SimpleNamespace(
        seq=seq,
        sample_us=seq * 10000,
        imu_us=seq * 10000,
        enabled=True,
        imu_ok=True,
        mask=0x7FFF,
        acc=[0.0, 0.0, -9.81],
        gyro=[0.0, 0.0, 0.0],
        angles=[0.0] * 15,
        velocities=[0.0] * 15,
        targets=[0.0] * 15,
        servo_errors=[0] * 15,
    )


def _fake_filt():
    return dict(
        grav=[0.0, 0.0, -1.0],
        gyro_rad=[0.0, 0.0, 0.0],
        angles_deg=[0.0] * 14,
        vels_deg=[0.0] * 14,
    )


def _wait_saved(rec, expected, timeout=2.0):
    t0 = time.monotonic()
    while rec.saved < expected and time.monotonic() - t0 < timeout:
        time.sleep(0.01)
    return rec.saved


class TestRouladeRecorder(unittest.TestCase):
    def test_idle_walk_does_not_create_file(self):
        with tempfile.TemporaryDirectory() as td:
            rec = RouladeRecorder(td)
            for i in range(40):
                rec.sample(
                    i * 0.02,
                    rolling=False,
                    pending=False,
                    mode="policy",
                    phase="walk",
                    policy_file="bd_models/xgoduck_walk.onnx",
                    fb=_fake_fb(i),
                    filt=_fake_filt(),
                    action=[0.0] * 14,
                    target=[0.0] * 15,
                    voltage_mv=7800,
                    voltage_age_s=0.1,
                    servo_volts=[7.8] * 15,
                    timing_state=None,
                    sitstand_phase="idle",
                    walking=False,
                    twist=(0.0, 0.0, 0.0),
                    drive_twist=(0.0, 0.0, 0.0),
                    head_cmd=(0.0, 0.0, 0.0, 0.0),
                    raw_action=[0.0] * 14,
                )
            time.sleep(0.05)
            self.assertEqual(rec.saved, 0)
            self.assertEqual(list(Path(td).glob("*.jsonl")), [])

    def test_walk_triggers_and_logs_full_obs_and_actions(self):
        with tempfile.TemporaryDirectory() as td:
            rec = RouladeRecorder(td)
            rec.POST_S = 0.08
            # 5 pre-walk stand samples + 10 walk samples + 8 post-walk stand samples
            for i in range(23):
                is_walk = 5 <= i < 15
                tw = (0.15, 0.0, 0.02) if is_walk else (0.0, 0.0, 0.0)
                dtw = (0.15, 0.0, 0.0) if is_walk else (0.0, 0.0, 0.0)
                rec.sample(
                    i * 0.02,
                    rolling=False,
                    pending=False,
                    mode="policy",
                    phase="walk",
                    policy_file="bd_models/xgoduck_walk.onnx",
                    fb=_fake_fb(i),
                    filt=_fake_filt(),
                    action=[0.1] * 14,
                    raw_action=[0.25] * 14,
                    target=[1.0] * 15,
                    voltage_mv=7700,
                    voltage_age_s=0.05,
                    servo_volts=[7.7] * 15,
                    timing_state=None,
                    sitstand_phase="idle",
                    walking=is_walk,
                    twist=tw,
                    drive_twist=dtw,
                    head_cmd=(0.0, 0.0, 0.0, 0.0),
                )
            self.assertEqual(_wait_saved(rec, 1), 1)
            files = list(Path(td).glob("*_walk.jsonl"))
            self.assertEqual(len(files), 1)
            rows = [json.loads(l) for l in files[0].read_text().splitlines()]
            self.assertEqual(rows[0]["kind"], "header")
            self.assertEqual(rows[0]["action"], "walk")
            self.assertEqual(rows[0]["version"], 4)
            self.assertEqual(rows[-1]["kind"], "end")
            data_rows = rows[1:-1]
            # Includes pre-walk stand (t < 0), walk (walking=True), and post-walk stand
            self.assertTrue(any(r["t"] < 0 and not r["walking"] for r in data_rows))
            walk_rows = [r for r in data_rows if r["walking"]]
            self.assertEqual(len(walk_rows), 10)
            self.assertEqual(walk_rows[0]["twist"], [0.15, 0.0, 0.02])
            self.assertEqual(walk_rows[0]["drive_twist"], [0.15, 0.0, 0.0])
            self.assertEqual(walk_rows[0]["raw_action"], [0.25] * 14)
            self.assertEqual(walk_rows[0]["action"], [0.1] * 14)

    def test_legacy_sitstand_call_signature_still_works(self):
        with tempfile.TemporaryDirectory() as td:
            rec = RouladeRecorder(td)
            rec.POST_S = 0.04
            for i in range(10):
                ss = "sit" if 2 <= i < 5 else "idle"
                rec.sample(
                    i * 0.02,
                    rolling=False,
                    pending=False,
                    mode="policy",
                    phase="walk",
                    policy_file="bd_models/xgoduck_sitstand.onnx",
                    fb=_fake_fb(i),
                    filt=_fake_filt(),
                    action=[0.0] * 14,
                    target=[0.0] * 15,
                    voltage_mv=7800,
                    voltage_age_s=0.1,
                    servo_volts=[7.8] * 15,
                    timing_state=None,
                    sitstand_phase=ss,
                )
            self.assertEqual(_wait_saved(rec, 1), 1)
            self.assertEqual(len(list(Path(td).glob("*_sitstand.jsonl"))), 1)


if __name__ == "__main__":
    unittest.main()
