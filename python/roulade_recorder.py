"""Record full roulade, sitstand, and walk trajectories for sim-to-real calibration.

Read-only: never changes targets, modes or timing.  The control loop only appends
references to immutable/fresh objects; JSON encoding and disk I/O happen on a
background thread.  Samples are streamed to disk in small chunks with fsync, so
a recording survives a brownout/reboot in the middle of an action.

Each roll, sitstand, or walk session produces one JSONL file under DATA/roulade-rec/:
  line 1  : header (column meaning)
  line 2..: one sample per 50 Hz control step, from PRE_S before the action starts
            until POST_S after the action window ends (covers walk handoff / getup / stop).
  last    : {"kind":"end", ...} when the recording finished normally.
"""
import json
import os
import queue
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

CONTROL_DT = 0.02

COLUMNS = dict(
    t='s relative to first active step',
    sitstand='sitstand phase (idle/sit/stand)',
    walking='bool: active walk/roller velocity command',
    twist='effective [vx,vy,wz] fed into policy obs 48:51 (post heading-hold)',
    drive_twist='raw commanded [vx,vy,wz] before heading-hold',
    head_cmd='head command (4) fed into policy obs 51:55',
    grav='filtered projected gravity (policy obs 3:6)',
    gyro='filtered gyro rad/s (policy obs 0:3)',
    q='filtered joint angles deg, policy order (14)',
    qd='filtered joint velocities deg/s, policy order (14)',
    acc_raw='raw IMU acc from MCU', gyro_raw='raw IMU gyro from MCU',
    ang_raw='raw servo angles deg, motor order (15)',
    vel_raw='raw servo velocities deg/s, motor order (15)',
    tgt_mcu='targets echoed by MCU, motor order (15)',
    raw_action='raw pre-EMA policy output (14, rad rel. home, obs 34:48) or null',
    action='filtered policy output (14, rad rel. home) or null',
    target='targets sent this step, motor order (15)',
    vbus='servo bus mV (diagnostics)', vbus_age='s', vservo='per-servo V (15)',
    mask='servo reply bitmask', err='per-servo error bytes')


def _r(values, nd=4):
    if values is None:
        return None
    try:
        return [None if v is None else round(float(v), nd) for v in values]
    except TypeError:
        return None


def _row(s, t0):
    (now, rolling, pending, sitstand_phase, walking, twist, drive_twist, head_cmd,
     mode, phase, policy_file, fb, filt, raw_action, action, target,
     vmv, vage, vservo, tstate) = s
    row = dict(t=round(now - t0, 4), rolling=bool(rolling), pending=bool(pending),
               sitstand=sitstand_phase, walking=bool(walking),
               twist=_r(twist, 4), drive_twist=_r(drive_twist, 4), head_cmd=_r(head_cmd, 4),
               mode=mode, phase=phase, policy=policy_file, timing=tstate,
               vbus=vmv, vbus_age=None if vage is None else round(vage, 3),
               vservo=list(vservo) if vservo is not None else None,
               raw_action=_r(raw_action, 5), action=_r(action, 5), target=_r(target, 2))
    if filt:
        row.update(grav=_r(filt.get('grav'), 5), gyro=_r(filt.get('gyro_rad'), 5),
                   q=_r(filt.get('angles_deg'), 2), qd=_r(filt.get('vels_deg'), 1))
    if fb is not None:
        row.update(seq=fb.seq, sample_us=fb.sample_us, imu_us=fb.imu_us, enabled=fb.enabled,
                   imu_ok=fb.imu_ok, mask=fb.mask, acc_raw=_r(fb.acc, 4), gyro_raw=_r(fb.gyro, 4),
                   ang_raw=_r(fb.angles, 2), vel_raw=_r(fb.velocities, 1), tgt_mcu=_r(fb.targets, 2),
                   err=list(fb.servo_errors) if fb.servo_errors is not None else None)
    return row


class RouladeRecorder:
    PRE_S = 0.6
    POST_S = 3.0
    CHUNK = 10            # samples per fsync'd chunk (0.2 s)
    MAX_SAMPLES = 3000    # up to 60 s (covers long sit holds + stand + post-walk)
    KEEP_FILES = 60

    def __init__(self, directory):
        self.dir = Path(directory)
        self.ring = deque(maxlen=int(self.PRE_S / CONTROL_DT) + 2)
        self.recording = False
        self.pending_chunk = []
        self.count = 0
        self.ended_at = None
        self.jobs = queue.Queue(maxsize=256)
        self.dropped = 0
        self.saved = 0
        self.last_file = None
        self.writer = threading.Thread(target=self._write_loop, name='roulade-recorder', daemon=True)
        self.writer.start()

    # ---- control-loop side (must stay cheap and never raise) -------------
    def _put(self, job):
        try:
            self.jobs.put_nowait(job)
        except queue.Full:
            self.dropped += 1

    def sample(self, now, *, rolling, pending, mode, phase, policy_file, fb, filt, action,
               target, voltage_mv, voltage_age_s, servo_volts, timing_state, sitstand_phase='idle',
               walking=False, twist=None, drive_twist=None, head_cmd=None, raw_action=None):
        try:
            active_now = bool(rolling or pending
                              or (sitstand_phase and sitstand_phase != 'idle')
                              or walking)
            s = (now, rolling, pending, sitstand_phase or 'idle', bool(walking),
                 None if twist is None else tuple(twist),
                 None if drive_twist is None else tuple(drive_twist),
                 None if head_cmd is None else tuple(head_cmd),
                 mode, phase, policy_file, fb, filt, raw_action, action,
                 None if target is None else tuple(target), voltage_mv, voltage_age_s,
                 None if servo_volts is None else tuple(servo_volts), timing_state)
            if not self.recording:
                self.ring.append(s)
                if active_now:
                    if rolling or pending:
                        tag = 'roll'
                    elif sitstand_phase and sitstand_phase != 'idle':
                        tag = 'sitstand'
                    elif policy_file and 'roller' in str(policy_file):
                        tag = 'roller'
                    else:
                        tag = 'walk'
                    self.recording = True
                    self.ended_at = None
                    self.count = len(self.ring)
                    self._put(('open', now, tag, list(self.ring)))
                    self.ring.clear()
                return
            self.pending_chunk.append(s)
            self.count += 1
            if len(self.pending_chunk) >= self.CHUNK:
                self._put(('append', self.pending_chunk))
                self.pending_chunk = []
            if active_now and self.count < self.MAX_SAMPLES:
                self.ended_at = None
            elif self.ended_at is None:
                self.ended_at = now
            elif now - self.ended_at >= self.POST_S or self.count >= self.MAX_SAMPLES:
                self._put(('close', self.pending_chunk))
                self.pending_chunk = []
                self.recording = False
        except Exception:
            self.recording = False
            self.pending_chunk = []

    def status(self):
        return dict(recording=self.recording, saved=self.saved, dropped=self.dropped,
                    last_file=self.last_file, directory=str(self.dir))

    # ---- background side --------------------------------------------------
    def _write_loop(self):
        f = None
        t0 = 0.0
        n = 0
        path = None
        while True:
            kind, *args = self.jobs.get()
            try:
                if kind == 'open':
                    if f is not None:
                        f.close()
                    t0, tag, samples = args
                    self.dir.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')[:-3]
                    path = self.dir / f'{stamp}_{tag}.jsonl'
                    f = open(path, 'w', encoding='utf-8')
                    header = dict(kind='header', version=4, action=tag,
                                  started_utc=datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                                  control_dt=CONTROL_DT, columns=COLUMNS)
                    f.write(json.dumps(header, separators=(',', ':')) + '\n')
                    n = 0
                    self.last_file = path.name
                    self._prune()
                if f is None:
                    continue
                samples = args[-1] if kind in ('append', 'close') else samples
                for s in samples:
                    f.write(json.dumps(_row(s, t0), separators=(',', ':')) + '\n')
                n += len(samples)
                if kind == 'close':
                    f.write(json.dumps(dict(kind='end', samples=n, dropped_jobs=self.dropped)) + '\n')
                f.flush()
                os.fsync(f.fileno())
                if kind == 'close':
                    f.close()
                    f = None
                    self.saved += 1
                    print(f'[roulade_recorder] saved {path.name} ({n} samples)', flush=True)
            except Exception as exc:  # never kill the thread
                print(f'[roulade_recorder] write failed: {exc}', flush=True)

    def _prune(self):
        files = sorted(self.dir.glob('*.jsonl'))
        for old in files[:-self.KEEP_FILES]:
            try:
                old.unlink()
            except OSError:
                pass
