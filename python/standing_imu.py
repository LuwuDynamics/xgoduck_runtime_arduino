"""Standing reference: fixed additive accelerometer and gyro offsets."""
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile

CALIBRATION_PATH = Path(__file__).resolve().parents[1] / '.cache' / 'imu-calibration.json'
SAMPLE_SECONDS = 1.5
MIN_SAMPLES = 90
REFERENCE_G = 9.8
FRAME = 'qmi-policy-body-offset-v2'
# Sanity bound only: the offset is subtracted, the QMI8658 range here is +-1024 dps, and field boards
# show 12-30 dps (datasheet initial tolerance is +-10). Stability is judged by MOTION_LIMITS.
MAX_GYRO_ZERO_DPS = 100.0
GYRO_ZERO_ERROR = 'Gyroscope zero offset is too large. Check the IMU and try again.'
# Gyro limits only reject real board motion. The walk policy tolerates far more gyro noise than
# this (simulation: no falls up to 0.8 rad/s white noise), and the calibration mean error is
# std/sqrt(n) (~0.1 deg/s), so noisy-but-stationary QMI8658 units must still pass.
MOTION_LIMITS = dict(acc_std_ms2=.30, gyro_std_dps=3.0, acc_peak_ms2=1.0, gyro_peak_dps=10.0)


MIN_GYRO_SCALE = 0.65
MAX_GYRO_SCALE = 1.55
GYRO_SCALE_ERROR = 'Invalid IMU gyroscope scale'
PITCH_CAL_MIN_ANGLE_DEG = 55.0
PITCH_CAL_MAX_ANGLE_DEG = 135.0
PITCH_CAL_MIN_GYRO_DEG = 35.0
PITCH_CAL_MAX_NET_ROLL_DEG = 35.0
PITCH_CAL_MAX_NET_YAW_DEG = 40.0
PITCH_CAL_MAX_ABS_ROLL_DEG = 45.0
PITCH_CAL_MAX_ABS_YAW_DEG = 55.0
PITCH_CAL_MAX_BACK_FORTH_RATIO = 2.2
PITCH_CAL_MAX_ROLL_SIN = 0.50
PITCH_CAL_MAX_FIT_ERR_DEG = 5.0
PITCH_CAL_START_SECONDS = 0.25
PITCH_CAL_HOLD_SECONDS = 0.60
PITCH_CAL_MAX_ACC_STD = 0.35
PITCH_CAL_MAX_GYRO_STD = 3.5
PITCH_CAL_MAX_GYRO_ABS = 8.0
PITCH_CAL_UPRIGHT_MAX_DEG = 35.0


class ImuMovementError(ValueError):
    def __init__(self, metrics, exceeded):
        super().__init__('Movement detected. Hold the board still and try again.')
        self.metrics = metrics
        self.exceeded = exceeded


def vector(values):
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        raise ValueError('IMU vector must have three values')
    result = [float(v) for v in values]
    if not all(math.isfinite(v) for v in result):
        raise ValueError('IMU contains nonfinite values')
    return result


def check_standing(acc):
    x, y, z = vector(acc)
    norm = math.sqrt(x*x + y*y + z*z)
    if not 7.0 <= norm <= 12.5:
        raise ValueError('Unexpected acceleration. Keep the board still and try again.')
    if -z / norm < math.cos(math.radians(45)):
        raise ValueError('Hold the board upright with the battery connector pointing up.')
    return norm


def validate_cod(cod):
    if cod is None:
        return None
    if not isinstance(cod, dict):
        raise ValueError('Invalid IMU COD record')
    gains = cod.get('gains')
    if (not isinstance(gains, (list, tuple)) or len(gains) != 3 or
            any(type(v) is not int or not 0 <= v <= 0xffff for v in gains)):
        raise ValueError('Invalid IMU COD gyro gains')
    usid = cod.get('usid')
    if usid is not None:
        if not isinstance(usid, str) or len(usid) != 12:
            raise ValueError('Invalid IMU USID')
        try:
            bytes.fromhex(usid)
        except ValueError as exc:
            raise ValueError('Invalid IMU USID') from exc
        usid = usid.lower()
    status = cod.get('status', 0)
    if type(status) is not int or status != 0:
        raise ValueError('Invalid IMU COD status')
    out = dict(gains=[int(v) for v in gains], usid=usid, status=0)
    for key in ('cod_ms', 'rev_id', 'fw_ver'):
        if key in cod and cod[key] is not None:
            out[key] = cod[key]
    return out


def extract_cod(record):
    if not isinstance(record, dict) or record.get('cod') is None:
        return None
    return validate_cod(record['cod'])


def cod_needs_calibration(record, mcu_cod):
    """Determine if a calibrated robot still needs QMI8658A COD gyro sensitivity calibration."""
    if not mcu_cod or not record:
        return False, None
    saved = extract_cod(record)
    if saved is None:
        return True, 'missing'
    hw_usid = (mcu_cod.get('usid') or '').lower()
    saved_usid = (saved.get('usid') or '').lower()
    if hw_usid and hw_usid != '000000000000' and saved_usid and saved_usid != hw_usid:
        return True, 'board_changed'
    return False, None


def validate_gyro_scale(scale):
    if scale is None:
        return [1.0, 1.0, 1.0]
    values = vector(scale)
    if any(not MIN_GYRO_SCALE <= v <= MAX_GYRO_SCALE for v in values):
        raise ValueError(GYRO_SCALE_ERROR)
    return values


def extract_gyro_scale(record):
    if not isinstance(record, dict) or record.get('gyro_scale') is None:
        return [1.0, 1.0, 1.0]
    return validate_gyro_scale(record['gyro_scale'])


class ImuCorrection:
    def __init__(self, record):
        if (not isinstance(record, dict) or type(record.get('version')) is not int
                or record.get('version') != 2 or record.get('frame') != FRAME):
            raise ValueError('This calibration is from an older version. Calibrate again.')
        self.offset = vector(record['acc_offset_ms2'])
        if max(abs(v) for v in self.offset) > 15:
            raise ValueError('Invalid accelerometer offset')
        self.zero = vector(record['gyro_zero_dps'])
        if max(abs(v) for v in self.zero) > MAX_GYRO_ZERO_DPS:
            raise ValueError(GYRO_ZERO_ERROR)
        self.gyro_scale = validate_gyro_scale(record.get('gyro_scale'))
        self.cod = validate_cod(record.get('cod'))

    def apply(self, acc, gyro):
        return ([v + offset for v, offset in zip(acc, self.offset)],
                [(g - z) * s for g, z, s in zip(gyro, self.zero, self.gyro_scale)])


def _unit_vec(v):
    norm = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if norm <= 1e-9:
        raise ValueError('Unexpected acceleration. Keep the board still and try again.')
    return [v[0] / norm, v[1] / norm, v[2] / norm], norm


def _angle_deg(u, v):
    dot = max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1] + u[2] * v[2]))
    return math.degrees(math.acos(dot))


def _rodrigues_step_gravity(g, omega_rad, dt):
    """Integrate dg/dt = -omega x g over dt using exact Rodrigues rotation."""
    wx, wy, wz = omega_rad
    wn = math.sqrt(wx * wx + wy * wy + wz * wz)
    theta = wn * dt
    gx, gy, gz = g
    if theta < 1e-8:
        nx = gx + (wz * gy - wy * gz) * dt
        ny = gy + (wx * gz - wz * gx) * dt
        nz = gz + (wy * gx - wx * gy) * dt
    else:
        ux, uy, uz = wx / wn, wy / wn, wz / wn
        c = math.cos(theta)
        s = math.sin(theta)
        # -u x g = (uz*gy - uy*gz, ux*gz - uz*gx, uy*gx - ux*gy)
        cx = uz * gy - uy * gz
        cy = ux * gz - uz * gx
        cz = uy * gx - ux * gy
        udg = ux * gx + uy * gy + uz * gz
        omc = 1.0 - c
        nx = gx * c + cx * s + ux * udg * omc
        ny = gy * c + cy * s + uy * udg * omc
        nz = gz * c + cz * s + uz * udg * omc
    nn = math.sqrt(nx * nx + ny * ny + nz * nz)
    return [nx / nn, ny / nn, nz / nn]


def window_calm_stats(acc_rows, gyro_rows):
    """Return (is_calm, mean_acc, unit_acc, acc_norm, acc_std, gyro_std, gyro_max_abs)."""
    n = len(acc_rows)
    if n < 5:
        return False, None, None, 0.0, 999.0, 999.0, 999.0
    mean_acc = [math.fsum(r[i] for r in acc_rows) / n for i in range(3)]
    mean_gyro = [math.fsum(r[i] for r in gyro_rows) / n for i in range(3)]
    acc_std = math.hypot(*(math.sqrt(math.fsum((r[i] - mean_acc[i]) ** 2 for r in acc_rows) / n) for i in range(3)))
    gyro_std = math.hypot(*(math.sqrt(math.fsum((r[i] - mean_gyro[i]) ** 2 for r in gyro_rows) / n) for i in range(3)))
    gyro_max_abs = max(max(abs(v) for v in r) for r in gyro_rows)
    norm = math.hypot(*mean_acc)
    if not 7.0 <= norm <= 12.5:
        return False, mean_acc, None, norm, acc_std, gyro_std, gyro_max_abs
    unit_acc = [v / norm for v in mean_acc]
    is_calm = (acc_std <= PITCH_CAL_MAX_ACC_STD
               and gyro_std <= PITCH_CAL_MAX_GYRO_STD
               and gyro_max_abs <= PITCH_CAL_MAX_GYRO_ABS)
    return is_calm, mean_acc, unit_acc, norm, acc_std, gyro_std, gyro_max_abs


def estimate_pitch_gyro_scale(rows, acc_offset_ms2, gyro_zero_dps):
    """Estimate pitch-axis gyro scale from an upright -> ~90 deg forward-flat tilt.

    `rows` is a continuous sequence of `(stamp_s, acc_raw_ms2, gyro_raw_dps)` samples
    starting in an upright stationary pose and ending in a stationary pitched-flat pose.
    """
    offset = vector(acc_offset_ms2)
    zero = vector(gyro_zero_dps)
    if len(rows) < 40:
        raise ValueError('Not enough IMU readings for pitch sensitivity calibration. Try again.')
    if any(not 0 < b[0] - a[0] <= 0.1 for a, b in zip(rows, rows[1:])):
        raise ValueError('IMU readings were interrupted during tilt. Try again.')

    stamps = [float(r[0]) for r in rows]
    acc_cal = [[v + o for v, o in zip(vector(r[1]), offset)] for r in rows]
    gyro_unb = [[g - z for g, z in zip(vector(r[2]), zero)] for r in rows]
    n = len(rows)

    # 1) Identify calm end window (final PITCH_CAL_HOLD_SECONDS).
    end_idx = n - 1
    end_start = end_idx
    while end_start > 0 and stamps[end_idx] - stamps[end_start] < PITCH_CAL_HOLD_SECONDS - 0.02:
        end_start -= 1
    if stamps[end_idx] - stamps[end_start] < PITCH_CAL_HOLD_SECONDS - 0.05 or end_idx - end_start + 1 < 15:
        raise ValueError('Hold Duck still in the flat pose before finishing.')
    end_calm, _, g_end, _, _, _, _ = window_calm_stats(acc_cal[end_start:], gyro_unb[end_start:])
    if not end_calm or g_end is None:
        raise ValueError('Hold Duck still in the flat pose before finishing.')

    # 2) Locate the latest calm upright window before tilting away from upright.
    upright_ref = [0.0, 0.0, -1.0]
    best_start_span = None
    j = 0
    for i in range(end_start):
        while j < i and stamps[i] - stamps[j] > PITCH_CAL_START_SECONDS + 0.02:
            j += 1
        if stamps[i] - stamps[j] < PITCH_CAL_START_SECONDS - 0.04 or i - j + 1 < 10:
            continue
        calm, _, g_u, _, _, _, _ = window_calm_stats(acc_cal[j:i + 1], gyro_unb[j:i + 1])
        if calm and g_u is not None and _angle_deg(g_u, upright_ref) <= PITCH_CAL_UPRIGHT_MAX_DEG:
            best_start_span = (j, i, g_u)
    if best_start_span is None:
        raise ValueError('Start upright and still before tilting Duck flat.')

    start_j, start_i, g_start = best_start_span
    start_mid = (start_j + start_i) // 2
    end_mid = (end_start + end_idx) // 2
    if end_start <= start_i + 5 or end_mid <= start_mid + 5:
        raise ValueError('Pitch tilt was too short. Lay Duck flat smoothly and hold still.')

    true_angle_deg = _angle_deg(g_start, g_end)
    if true_angle_deg < PITCH_CAL_MIN_ANGLE_DEG:
        raise ValueError('Tilt angle is too small. Lay Duck flat (~90 degrees) and try again.')
    if true_angle_deg > PITCH_CAL_MAX_ANGLE_DEG:
        raise ValueError('Tilt angle is too large. Lay Duck flat (~90 degrees) and try again.')
    if abs(g_end[1]) > PITCH_CAL_MAX_ROLL_SIN:
        raise ValueError('Keep Duck pitching forward without rolling sideways, then try again.')

    # 3) Check pitch motion quality across the transition segment.
    # Use net signed roll/yaw (so zero-mean human hand tremor does not accumulate on slow tilts
    # or under-sensitive chips) plus generous rectified bounds against wild twisting/rocking.
    seg_indices = range(start_mid + 1, end_mid + 1)
    int_x_signed = 0.0
    int_x_abs = 0.0
    int_y_signed = 0.0
    int_y_abs = 0.0
    int_z_signed = 0.0
    int_z_abs = 0.0
    for k in seg_indices:
        dt = stamps[k] - stamps[k - 1]
        wx = 0.5 * (gyro_unb[k - 1][0] + gyro_unb[k][0])
        wy = 0.5 * (gyro_unb[k - 1][1] + gyro_unb[k][1])
        wz = 0.5 * (gyro_unb[k - 1][2] + gyro_unb[k][2])
        int_x_signed += wx * dt
        int_x_abs += abs(wx) * dt
        int_y_signed += wy * dt
        int_y_abs += abs(wy) * dt
        int_z_signed += wz * dt
        int_z_abs += abs(wz) * dt
    if abs(int_y_signed) < PITCH_CAL_MIN_GYRO_DEG:
        raise ValueError('Pitch rotation was too small. Lay Duck flat (~90 degrees) and try again.')
    max_abs_roll = max(PITCH_CAL_MAX_ABS_ROLL_DEG, 0.70 * true_angle_deg)
    max_abs_yaw = max(PITCH_CAL_MAX_ABS_YAW_DEG, 0.80 * true_angle_deg)
    if (abs(int_x_signed) > PITCH_CAL_MAX_NET_ROLL_DEG
            or abs(int_z_signed) > PITCH_CAL_MAX_NET_YAW_DEG
            or int_x_abs > max_abs_roll
            or int_z_abs > max_abs_yaw):
        raise ValueError('Keep Duck pitching forward without rolling or turning sideways, then try again.')
    if int_y_abs > abs(int_y_signed) * PITCH_CAL_MAX_BACK_FORTH_RATIO:
        raise ValueError('Tilt measurement was inconsistent. Lay Duck flat smoothly without twisting sideways and try again.')

    # 4) Optimize sy via 3D Rodrigues gyro integration from g_start to g_end.
    def eval_sy(sy):
        g = list(g_start)
        for k in seg_indices:
            dt = stamps[k] - stamps[k - 1]
            wx = math.radians(0.5 * (gyro_unb[k - 1][0] + gyro_unb[k][0]))
            wy = math.radians(0.5 * (gyro_unb[k - 1][1] + gyro_unb[k][1])) * sy
            wz = math.radians(0.5 * (gyro_unb[k - 1][2] + gyro_unb[k][2]))
            g = _rodrigues_step_gravity(g, (wx, wy, wz), dt)
        return _angle_deg(g, g_end)

    # Coarse grid search over [0.25, 3.00] so severely out-of-spec chips report out-of-range cleanly.
    best_sy = 1.0
    best_err = eval_sy(1.0)
    for step in range(25, 301):
        cand = step / 100.0
        err = eval_sy(cand)
        if err < best_err:
            best_err = err
            best_sy = cand
    lo = max(0.20, best_sy - 0.02)
    hi = min(3.10, best_sy + 0.02)
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    x1 = hi - phi * (hi - lo)
    x2 = lo + phi * (hi - lo)
    f1, f2 = eval_sy(x1), eval_sy(x2)
    for _ in range(28):
        if f1 < f2:
            hi, x2, f2 = x2, x1, f1
            x1 = hi - phi * (hi - lo)
            f1 = eval_sy(x1)
        else:
            lo, x1, f1 = x1, x2, f2
            x2 = lo + phi * (hi - lo)
            f2 = eval_sy(x2)
    sy = 0.5 * (lo + hi)
    fit_err = eval_sy(sy)
    err_unscaled = eval_sy(1.0)

    if fit_err > PITCH_CAL_MAX_FIT_ERR_DEG:
        raise ValueError('Tilt measurement was inconsistent. Lay Duck flat smoothly without twisting sideways and try again.')
    if not MIN_GYRO_SCALE <= sy <= MAX_GYRO_SCALE:
        raise ValueError('Measured pitch gyroscope sensitivity is out of range. Check the IMU and try again.')

    sy_rounded = round(sy, 4)
    roll_end_deg = math.degrees(math.asin(max(-1.0, min(1.0, g_end[1]))))
    return dict(
        gyro_scale=[1.0, sy_rounded, 1.0],
        measurement=dict(
            scale_y=sy_rounded,
            raw_gain_y=round(1.0 / sy, 4),
            pitch_delta_deg=round(true_angle_deg, 2),
            gyro_integral_deg=round(int_y_signed, 2),
            gyro_abs_integral_deg=round(int_y_abs, 2),
            yaw_integral_deg=round(int_z_abs, 2),
            fit_error_deg=round(fit_err, 2),
            unscaled_error_deg=round(err_unscaled, 2),
            roll_end_deg=round(roll_end_deg, 2),
            samples=end_mid - start_mid,
            duration_s=round(stamps[end_mid] - stamps[start_mid], 3),
        ),
    )


def estimate(rows):
    """Rows contain unique MCU source time, raw body acceleration and gyro."""
    if len(rows) < MIN_SAMPLES or rows[-1][0]-rows[0][0] < SAMPLE_SECONDS-.02:
        raise ValueError('Not enough IMU readings. Keep the board still and try again.')
    if any(not 0 < b[0]-a[0] <= .1 for a, b in zip(rows, rows[1:])):
        raise ValueError('IMU readings were interrupted. Try again.')
    acc = [vector(row[1]) for row in rows]
    gyro = [vector(row[2]) for row in rows]
    n = len(rows)
    mean_acc = [math.fsum(row[i] for row in acc)/n for i in range(3)]
    mean_gyro = [math.fsum(row[i] for row in gyro)/n for i in range(3)]
    acc_std = [math.sqrt(math.fsum((row[i]-mean_acc[i])**2 for row in acc)/n) for i in range(3)]
    gyro_std = [math.sqrt(math.fsum((row[i]-mean_gyro[i])**2 for row in gyro)/n) for i in range(3)]
    check_standing(mean_acc)
    reference = [0., 0., -REFERENCE_G]
    record = dict(version=2, frame=FRAME, method='offset',
                  calibrated_at=datetime.now(timezone.utc).isoformat(),
                  acc_offset_ms2=[target-measured for target, measured in zip(reference, mean_acc)],
                  gyro_zero_dps=mean_gyro, reference_acc_ms2=reference,
                  measurement=dict(samples=n, duration_s=rows[-1][0]-rows[0][0],
                                   mean_acc_ms2=mean_acc, mean_gyro_dps=mean_gyro,
                                   acc_std_ms2=acc_std, gyro_std_dps=gyro_std))
    metrics = dict(acc_std_ms2=math.hypot(*acc_std), gyro_std_dps=math.hypot(*gyro_std),
                   acc_peak_ms2=max(math.dist(row, mean_acc) for row in acc),
                   gyro_peak_dps=max(math.dist(row, mean_gyro) for row in gyro))
    exceeded = [name for name, value in metrics.items() if value > MOTION_LIMITS[name]]
    if exceeded:
        raise ImuMovementError(metrics, exceeded)
    ImuCorrection(record)  # Report real movement before an out-of-range offset.
    record['measurement'].update(
        acc_axis_peak_ms2=[max(abs(row[i]-mean_acc[i]) for row in acc) for i in range(3)],
        gyro_axis_peak_dps=[max(abs(row[i]-mean_gyro[i]) for row in gyro) for i in range(3)],
        acc_peak_ms2=metrics['acc_peak_ms2'], gyro_peak_dps=metrics['gyro_peak_dps'])
    return record


def load(path):
    try:
        record = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    ImuCorrection(record)
    return record


def _atomic_write(path, data):
    fd, name = tempfile.mkstemp(prefix='.imu-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def save(path, record):
    ImuCorrection(record)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    if previous is not None:
        _atomic_write(path.with_suffix('.previous.json'), previous)
    _atomic_write(path, (json.dumps(record, ensure_ascii=False, indent=2,
                                  allow_nan=False)+'\n').encode('utf-8'))


def disable(path):
    path = Path(path)
    if path.exists():
        os.replace(path, path.with_suffix('.disabled.json'))
