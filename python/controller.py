"""100Hz receive/filter callback and independent 50Hz ONNX loop."""
import collections
import json
import math
import os
import secrets
import threading
import time
from statistics import median
from policy import Policy
from robot_profile import (DEFAULT_PROFILE, PROFILE_PATH, load_robot_profile,
                           profile_info, profile_model_dir, save_robot_profile,
                           validate_robot_profile)
from runtime_gains import RECOMMENDED_GAINS
from recovery import Recovery
from stall_recovery import StallRecovery
from proc import SignalFilter
from heading import HeadingHold
from standing_imu import (CALIBRATION_PATH, PITCH_CAL_HOLD_SECONDS, PITCH_CAL_MIN_ANGLE_DEG,
                          PITCH_CAL_START_SECONDS, PITCH_CAL_UPRIGHT_MAX_DEG, SAMPLE_SECONDS,
                          ImuCorrection, ImuMovementError, cod_needs_calibration,
                          estimate as estimate_imu, estimate_pitch_gyro_scale, extract_cod,
                          extract_gyro_scale, load as load_imu, save as save_imu,
                          disable as disable_imu, window_calm_stats)
from rl_core import (ACTION_ALPHA, ACTION_ALPHA_HEAD, ACTION_SCALE, DEFAULT_DEG, MOTOR_IDS, POLICY_IDS,
                     POLICY_INDEX, IMU_BIAS_DEG, MOUTH_INDEX, MOUTH_MAX_DEG, MOUTH_MIN_DEG, ROLLER_LEG_DEFAULT_DEG)
from wire import *

EXCLUSIVE_MODES = ('calibrate', 'servo_debug')
PICK_PERIOD_S = 4.0
PICK_MOUTH_CLOSE_PHI = 0.4
ROULADE_S = 2.0
ROULADE_MIN_S = 0.95
ROULADE_MAX_EXTRA_S = 0.80
ROULADE_ALPHA = 0.18
ROULADE_STAND_ALPHA = 0.38
ROULADE_STAND_ALPHA_RAMP_S = 0.20
ROULADE_START_TIMEOUT_S = 0.5
ROULADE_STAND_PHASE_RAD = math.radians(300.0)
ROULADE_STAND_PHASE_GZ = -0.55
ROULADE_COMPLETE_RAD = math.radians(310.0)
ROULADE_RISE_EXTEND_RAD = math.radians(250.0)
ROULADE_SETTLE_PITCH_DEG = 12.0
ROULADE_SETTLE_ROLL_DEG = 15.0
ROULADE_SETTLE_KNEE_DEG = 20.0
ROULADE_SETTLE_HIP_DEG = 40.0
ROULADE_SETTLE_HIP_ASYM_DEG = 14.0
ROULADE_SETTLE_ANKLE_ERR_DEG = 16.0
ROULADE_SETTLE_GYRO_RAD_S = 1.2
ROULADE_SETTLE_ROLL_GYRO_RAD_S = 1.2
ROULADE_SETTLE_JOINT_VEL_DEG_S = 120.0
ROULADE_SETTLE_FRAMES = 8
ROULADE_HIP_PITCH_INDICES = (MOTOR_IDS.index(12), MOTOR_IDS.index(22))
ROULADE_ANKLE_INDICES = (MOTOR_IDS.index(14), MOTOR_IDS.index(24))
SITSTAND_STAND_S = 1.2
SITSTAND_STAND_MIN_S = 0.55
SITSTAND_STAND_MAX_EXTRA_S = 1.00
SITSTAND_SETTLE_PITCH_DEG = 10.0
SITSTAND_SETTLE_ROLL_DEG = 12.0
SITSTAND_SETTLE_GYRO_RAD_S = 0.8
SITSTAND_SETTLE_ROLL_GYRO_RAD_S = 0.8
SITSTAND_SETTLE_KNEE_DEG = 18.0
SITSTAND_SETTLE_HIP_DEG = 36.0
SITSTAND_SETTLE_HIP_ASYM_DEG = 12.0
SITSTAND_SETTLE_ANKLE_ERR_DEG = 14.0
SITSTAND_SETTLE_JOINT_VEL_DEG_S = 90.0
SITSTAND_SETTLE_FRAMES = 8
SITSTAND_TIMEOUT_HANDOFF_KNEE_DEG = 22.0
SITSTAND_TIMEOUT_HANDOFF_PITCH_DEG = 15.0
SITSTAND_TIMEOUT_HANDOFF_ROLL_DEG = 16.0
SITSTAND_TIMEOUT_HANDOFF_GYRO_RAD_S = 1.2
SITSTAND_SIT_ALPHAS = (0.34, 0.42)
SITSTAND_SIT_SETTLE_ALPHAS = (0.68, 0.72)
SITSTAND_SIT_CALM_START_S = 0.75
SITSTAND_SIT_CALM_RAMP_S = 0.40
SITSTAND_STAND_ALPHAS = (0.32, 0.45)
SITSTAND_STAND_SETTLE_ALPHAS = (0.45, 0.45)
SITSTAND_STAND_ACTION_SCALE = 1.0
SITSTAND_STAND_BURST_S = 0.48
SITSTAND_STAND_RAMP_S = 0.30
SITSTAND_KNEE_INDICES = (MOTOR_IDS.index(13), MOTOR_IDS.index(23))
KICK_S = 0.6
HEADSTAND_ALPHA = 0.15                # 1:1 parity with Mjlab-Headstand-Flat-XgoDuck training & eval.
HEADSTAND_ACHIEVE_GZ = 0.45           # Confirmed forward inverted headstand (g_z >= +0.45, g_x >= +0.10).
HEADSTAND_ACHIEVE_GX = 0.10
HEADSTAND_ACHIEVE_MAX_GY = 0.32
HEADSTAND_ACHIEVE_CONFIRM_S = 0.20    # 10 consecutive 50 Hz frames inverted to mark headstand achieved.
HEADSTAND_COLLAPSE_GY = 0.62          # Sideways tumble (>~38 deg roll) -> auto-exit into getup.
HEADSTAND_COLLAPSE_BACK_GX = -0.45    # Backward collapse onto rear shell -> auto-exit into getup.
HEADSTAND_OVERFLIP_GX = -0.20         # Over-flipped past vertical onto back -> auto-exit into getup.
HEADSTAND_OVERFLIP_GZ = 0.15
HEADSTAND_COLLAPSE_CONFIRM_S = 0.45   # Debounce against brief landing transients before aborting.
HEADSTAND_LAUNCH_TIMEOUT_S = 5.0      # Failed to achieve headstand within 5.0 s -> exit (& getup if fallen).
HEADSTAND_LOST_TIMEOUT_S = 1.8        # Fell out of headstand and failed to self-recover within 1.8 s.
HEADSTAND_LOST_GZ = 0.25
HEADSTAND_UPRIGHT_RETURN_GZ = -0.88   # Landed back upright on feet -> cleanly exit back to walk.
HEADSTAND_UPRIGHT_RETURN_S = 0.50
CONTROL_PERIOD = 1.0 / 50.0
IMU_CALIBRATION_SETTLE_S = .5
IMU_CALIBRATION_MAX_RETRIES = 10
IMU_PITCH_TIMEOUT_S = 30.0
IMU_PITCH_PHASES = ('pitch_wait_upright', 'pitch_tilt', 'pitch_hold')
SITTING_CALIBRATION_RETRIES = 3
SITTING_CALIBRATION_RETRY_DELAY_S = .35
SITTING_CALIBRATION_ACK_TIMEOUT_S = 2.5  # 15 writes with 100 ms spacing, plus feedback and settling.
CHARGE_REMINDER_MV = 6900
CHARGE_REMINDER_CONFIRM_S = 10.
LOW_BATTERY_MV = 6600
BATTERY_REARM_MV = 7600
BATTERY_SAMPLE_MAX_AGE_S = .4
LOW_BATTERY_CONFIRM_S = 5.
BATTERY_REARM_CONFIRM_S = 2.
BATTERY_WARNING_TIMEOUT_S = 12.0
BATTERY_SIT_SETTLE_S = 1.5
LEG_FEEDBACK_MASK = 0x3ff  # The first ten bits of the hardware servo order.
SERVO_FEEDBACK_GRACE_FRAMES = 15
SERVO_FEEDBACK_GRACE_US = 150_000
FEEDBACK_HOLD_S = .15
FEEDBACK_HOLD_REASON = 'STM32 feedback timed out; motion paused, holding last targets'
MCU_DISARM_PAUSE_REASON = 'MCU released torque during the feedback pause'
IMU_DISARM_REASON = 'sensor feedback lost; disarmed'
IMU_RECOVERY_WINDOW_S = 3.0
FEEDBACK_PAUSE_RECOVERY_WINDOW_S = 8.0
IMU_RECOVERY_STABLE_S = 0.35
IMU_RECOVERY_IMU_AGE_S = 0.05
IMU_RECOVERY_MAX_GYRO_RAD_S = math.radians(25.0)
IMU_RECOVERY_GRAVITY_MS2 = 9.8
IMU_RECOVERY_ACC_TOL_MS2 = 1.5
IMU_RECOVERY_MIN_BUS_VOLTAGE_MV = 7000
IMU_RECOVERY_BREAKER_WINDOW_S = 60.0
IMU_RECOVERY_BREAKER_MAX = 2
IMU_RECOVERY_MIN_COOLDOWN_S = 10.0
IMU_RECOVERY_BREAKER_REASON = 'repeated IMU fault; auto-recovery locked'
SEVERE_FALL_DEG = 65.0   # Fast-confirm unambiguous hard falls (>65 deg) so walk.onnx does not thrash for 150 ms.
SEVERE_FALL_S = 0.04     # 2 consecutive 50 Hz frames (40 ms).
GETUP_STALL_RELIEF_ENABLED = False  # Zero-hack: never chop getup_policy push-off targets open-loop.
GETUP_STALL_ERR_DEG = 15.0        # Legacy stall telemetry threshold (inactive when disabled).
GETUP_STALL_VEL_DEG_S = 12.0      # Closing speed <= 12 deg/s (incl. back-driven <= 0) counts as stalled.
GETUP_STALL_SEVERE_ERR_DEG = 35.0 # Large error threshold where slow creeping still heats the servo.
GETUP_STALL_SEVERE_VEL_DEG_S = 25.0
GETUP_STALL_TRIGGER_S = 0.85      # Relieve well before Feetech ~2.0-2.7 s 0x08 hardware latch.
GETUP_STALL_RELIEF_S = 0.45       # Hold actual angle for 0.45 s to zero current & reset 0x08 timer.
GETUP_STALL_COOL_MULT = 0.75      # Leaky thermal decay so brief back-drive twitches cannot hide stall.
GETUP_HANDOFF_MAX_TILT_DEG = 6.5  # Require upright <= 6.5 deg before handing getup -> walk (prevents 8.6 deg wobble handoffs).
GETUP_HANDOFF_MAX_GYRO_RAD_S = 0.45  # Require calm body pitch/roll rate (<= ~26 deg/s) at handoff.
GETUP_HANDOFF_MAX_KNEE_DEG = 20.0    # Require straightened knees before exiting getup (never hand off crouched).
GETUP_HANDOFF_MAX_HIP_DEG = 40.0     # Require upright hip pitch before exiting getup (same as sitstand/roulade).
GETUP_HANDOFF_MAX_ANKLE_ERR_DEG = 16.0  # Require flat feet near HOME before handing off to walk.
GETUP_HANDOFF_MAX_EXTRA_S = 1.5   # Hard timeout so slight bias/slope never traps getup.
ROLLER_GETUP_HANDOFF_MAX_TILT_DEG = 5.0     # Tighter upright gate on 4 free wheels (blocks -6 deg lean while respecting +/-3 deg IMU bias).
ROLLER_GETUP_HANDOFF_MAX_GYRO_RAD_S = 0.35  # Calm pitch/roll rate (<= ~20 deg/s) before roller_policy takes over.
GETUP_HANDOFF_PREV_ACTION_CLIP_RAD = 0.5    # Safe in-distribution clip when seeding prev_action from getup _act_filt.
# Final hardware mechanical-stop safety rail (MOTOR_IDS order: 10..14, 20..24, 30..34).
# Generous (+18..25 deg past true physical plastic stops) so normal policies are 100% untouched,
# while preventing OOD -200..-300 deg spikes from triggering 14-servo inrush voltage brownouts.
POLICY_TARGET_LIMITS_DEG = (
    (-35.0, 48.0),    # ID 10 left_hip_yaw   (real stop [-13, +25.8])
    (-65.0, 65.0),    # ID 11 left_hip_roll  (real stop [-40, +40])
    (-125.0, 115.0),  # ID 12 left_hip_pitch (real stop [-105, +95])
    (-105.0, 105.0),  # ID 13 left_knee      (real stop [-82, +82])
    (-115.0, 115.0),  # ID 14 left_ankle     (real stop [-95, +95])
    (-48.0, 35.0),    # ID 20 right_hip_yaw  (real stop [-25.8, +13])
    (-65.0, 65.0),    # ID 21 right_hip_roll (real stop [-40, +40])
    (-115.0, 125.0),  # ID 22 right_hip_pitch(real stop [-95, +105])
    (-105.0, 105.0),  # ID 23 right_knee     (real stop [-82, +82])
    (-115.0, 115.0),  # ID 24 right_ankle    (real stop [-95, +95])
    (-105.0, 105.0),  # ID 30 neck_pitch     (real stop [-85, +85])
    (-95.0, 115.0),   # ID 31 head_pitch     (real stop [-75, +95])
    (-105.0, 105.0),  # ID 32 head_yaw       (real stop [-85, +85])
    (-75.0, 75.0),    # ID 33 head_roll      (real stop [-55, +55])
    (-8.0, 40.0),     # ID 34 mouth
)
BRIDGE_STALL_S = 1.
BRIDGE_RECOVERY_REASON = 'STM32 Bridge is reconnecting. 运动通信恢复中，请稍后重试。'
ACTION_PREPARE_S = 0.2
ACTION_PREPARE_TIMEOUT_S = 0.5
ROLLER_YAW_LIMIT = 0.45  # rad/s, symmetric in Roller mode.
ROLLER_VX_ACCEL_LIMIT = 0.50  # Soft-start accel slew rate (units/s).
ROLLER_VX_DECEL_LIMIT = 0.80  # Smooth release coast-down slew rate (units/s; 0.40->0 in 0.50 s); safety/reverse stays instant.
VOICE_TWIST_KEEP = 0.75 ** (CONTROL_PERIOD / 0.05)  # Match 9527's 50 ms 0.75/0.25 smoothing at 50 Hz.
ROLLER_HIPS = tuple(MOTOR_IDS.index(i) for i in (11, 21))
ROLLER_CAPTURE_DEG = 8.
MANUAL_INPUT_TIMEOUT_S = 1.
COMMAND_ACC_X_BIAS_MS2 = 1.5  # Temporary IMU trim magnitude; set to 0 to disable.
COMMAND_ACC_X_BIAS_VX_FULL = 0.2  # Walking vx (m/s) where full longitudinal trim applies.
COMMAND_ACC_X_BIAS_RATE_MS3 = 3.0  # Max slew rate (m/s^2 per s) to prevent virtual-tilt shocks.
VOLTAGE_TIMEOUT_S = 3.0
SERVO_ALARM_DISPLAY_S = 2.0
ALL_SERVO_IDS = tuple(MOTOR_IDS)

class EncoderAlarm:
    """Track episodes from servo replies so browser polling cannot count one report twice."""
    BIT = 0x02
    PERSISTENT_S = 1.0
    REPEAT_WINDOW_S = 10.0
    REPEAT_COUNT = 3
    DETAIL_S = 5.0

    def __init__(self):
        self.starts = collections.deque(maxlen=self.REPEAT_COUNT)
        self.started = None
        self.last = None
        self.level = 'brief'

    def observe(self, now):
        if self.started is None:
            self.starts.append(now)
            self.started = now
        elif now - self.last >= FEEDBACK_HOLD_S:
            # A feedback gap proves neither continuity nor a separate episode.
            self.started = now
        self.last = now
        if now - self.started >= self.PERSISTENT_S:
            self.level = 'persistent'
        elif len(self.starts) == self.REPEAT_COUNT and now - self.starts[0] <= self.REPEAT_WINDOW_S:
            self.level = 'repeated'
        else:
            self.level = 'brief'


class RollerStopPose:
    """Monitor closed-loop RL deceleration on zero twist without open-loop leg overrides."""
    MIN_DECEL_S = 0.35
    GLIDE_TIMEOUT_S = 2.0
    HIP_TOLERANCE_DEG = 6.
    LEG_TOLERANCE_DEG = 8.

    def __init__(self, owner, feedback, home, now, *, forward_stride=False):
        self.phase = 'gliding'
        self.owner = owner
        self.seen = self.phase_started = now
        self.forward_stride = bool(forward_stride)
        self.home = list(home[:len(ROLLER_LEG_DEFAULT_DEG)])
        self.confirmed = False
        self.stable_since = None
        self.last_sample = None

    def expired(self, now):
        if now - self.phase_started >= self.GLIDE_TIMEOUT_S:
            return 'glide_timeout'
        return None

    def observe(self, fb, upright, gyro_rad, now):
        if self.confirmed:
            return
        if now - self.phase_started < self.MIN_DECEL_S:
            self.stable_since = None
            return
        if self.last_sample is not None and elapsed_us(fb.sample_us, self.last_sample) > StallRecovery.MAX_GAP_US:
            self.stable_since = None
        self.last_sample = fb.sample_us
        stable = (upright
                  and math.hypot(*gyro_rad) <= StallRecovery.BODY_SETTLE_RAD_S
                  and all(abs(fb.angles[i] - self.home[i]) <= self.HIP_TOLERANCE_DEG for i in ROLLER_HIPS)
                  and all(abs(fb.angles[i] - goal) <= self.LEG_TOLERANCE_DEG
                          and abs(fb.velocities[i]) <= StallRecovery.SETTLE_SPEED_DEG_S
                          for i, goal in enumerate(self.home)))
        if not stable:
            self.stable_since = None
        elif self.stable_since is None:
            self.stable_since = fb.sample_us
        elif elapsed_us(fb.sample_us, self.stable_since) >= StallRecovery.SETTLE_US:
            self.confirmed = True

    def apply(self, target, now):
        # Never overwrite or clamp leg targets open-loop; the roller policy stays in
        # closed-loop balance control on all 14 joints.
        return


class DefaultPoseRamp:
    """Move all joints from the first commanded sample to the active model's home."""

    def __init__(self, angles, home, now):
        self.start = tuple(angles)
        peak = max(abs(goal - angle) for angle, goal in zip(self.start, home))
        # 1 s up to 30 degrees, 2 s from 120 degrees, linear in between.
        self.duration = 1.0 + min(1.0, max(0.0, (peak - 30.0) / 90.0))
        self.elapsed = 0.0
        self.last = now
        self.mouth_override = False

    def apply(self, target, now, enabled):
        if self.elapsed >= self.duration:
            return
        dt = now - self.last
        self.last = now
        # Do not catch up after a feedback pause or a delayed control tick.
        if enabled and 0.0 < dt < FEEDBACK_HOLD_S:
            self.elapsed += min(dt, 2 * CONTROL_PERIOD)
        if self.elapsed >= self.duration - 1e-9:
            self.elapsed = self.duration
            return
        u = self.elapsed / self.duration
        # Quintic easing has zero velocity and acceleration at both ends.
        blend = u**3 * (10.0 + u * (6.0 * u - 15.0))
        if target[MOUTH_INDEX] != 0.0:
            self.mouth_override = True  # Speech and manual jaw commands take over immediately.
        for i, angle in enumerate(self.start):
            if i != MOUTH_INDEX or not self.mouth_override:
                target[i] = angle + (target[i] - angle) * blend


class Controller:
    def __init__(self, bridge, *, imu_calibration_path=None, profile_path=None, cod_client=None):
        self.bridge = bridge
        self._cod_client = cod_client
        self.lock = threading.RLock()
        self.servo_op_lock = threading.Lock()
        self.cal_op_lock = threading.Lock()
        self.policy_lock = threading.Lock()
        self._profile_switch_lock = threading.Lock()
        self._profile_path = PROFILE_PATH if profile_path is None else profile_path
        self.robot_profile = load_robot_profile(self._profile_path)
        self.roller_mode = False
        self._roller_pose = None
        self._roller_glide_result = None
        self._roller_stride = None
        self._roller_vx_cmd = 0.0
        bundle = self._load_model_bundle(self.robot_profile)
        self._install_model_bundle_locked(bundle)
        self.recovery = Recovery(period_s=CONTROL_PERIOD)
        self.stall = StallRecovery()
        self._last_policy_file = None
        self.heading = HeadingHold()
        self.policy_needs_reset = True
        self.pick_active = False
        self.pick_phi = 0.0
        self.roulade_until = 0.0
        self.roulade_pending = False
        self._roulade_requested_at = 0.0
        self._roulade_started_at = None
        self._roulade_pitch_accum = 0.0
        self._roulade_max_pitch_accum = 0.0
        self._roulade_inverted = False
        self._roulade_stand_at = None
        self._roulade_settle_count = 0
        self._roulade_last_obs_at = None
        self._roulade_frames = collections.deque(maxlen=128)
        self._roulade_timing = dict(state='idle', startup_ms=None, elapsed_s=0.0)
        self.sitstand_phase = 'idle'
        self.sitstand_until = 0.0
        self._sit_started_at = 0.0
        self._stand_started_at = 0.0
        self._stand_settle_count = 0
        self._stand_timed_out = False
        self._stand_timeout_count = 0
        self.kick_until = 0.0
        self.kick_side = None
        self.headstand_active = False
        self._headstand_started_at = 0.0
        self._headstand_achieved = False
        self._headstand_achieve_s = 0.0
        self._headstand_collapse_s = 0.0
        self._headstand_lost_s = 0.0
        self._headstand_upright_s = 0.0
        self._headstand_last_exit = ''
        self._roulade_alpha = None
        self._warm_index = 0
        self.action_preparation = None
        self._action_first_target = None
        self._imu_path = CALIBRATION_PATH if imu_calibration_path is None else imu_calibration_path
        self._imu_record = None
        self._imu_load_failed = False
        self._imu_cod_state = None
        address = getattr(bridge, 'address', None)
        self._imu_cod_supported = (
            None if (cod_client is not None
                     or (isinstance(address, str) and bool(address) and callable(getattr(bridge, 'call', None))))
            else False
        )
        self._imu_cod_seq = 0
        self._imu_cod_syncing = False
        self._imu_cod_next_try = 0.0
        self._imu_cod_lock = threading.Lock()
        self._imu_job_token = 0
        self._imu_job = dict(state='idle', active=False, progress=0., samples=0,
                             message='Not calibrated. Hold the board upright and still.')
        try:
            self._imu_record = load_imu(self._imu_path)
            if self._imu_record is not None:
                self._imu_job.update(state='saved', message='Saved IMU calibration loaded.')
        except (OSError, ValueError, TypeError, KeyError):
            self._imu_load_failed = True
            self._imu_job.update(state='error', message='Calibration could not be loaded. Calibrate again or reset it.')
        self.filter = SignalFilter(ImuCorrection(self._imu_record) if self._imu_record else None)
        self.feedback = self.filtered = None
        self.servo_feedback_log = None
        self.roulade_recorder = None  # read-only trajectory recorder (roulade_recorder.py)
        self._servo_alarm_seen = {}
        self._encoder_alarms = {}
        self._servo_feedback_history = collections.deque(maxlen=SERVO_FEEDBACK_GRACE_FRAMES + 1)
        self.voltage_packet = None
        self.voltage_rx_time = 0.0
        self.rx_time = 0.0
        self._imu_source_us = None
        self._imu_source_time = 0.0
        self.diagnostics = {}
        self.diagnostic_time = 0.
        self.battery_phase = 'normal'
        self.battery_since = None
        self.charge_since = None
        self.charge_reminded = False
        self.battery_deadline = 0.
        self.battery_sit_since = None
        self.battery_warning = None
        self.battery_warning_done = threading.Event()
        self.mode = 'shadow'
        self.fault_hold = False
        self.bridge_recovery = None
        self._bridge_confirmation_seq = None
        self._imu_recovery = None
        self._imu_recovery_history = collections.deque(maxlen=IMU_RECOVERY_BREAKER_MAX + 2)
        self._imu_recovery_count = 0
        self._imu_recovery_last_at = None
        self._imu_recovery_last_outcome = None
        self._getup_stall_s = [0.0] * len(POLICY_INDEX)
        self._getup_relief_until = [0.0] * len(POLICY_INDEX)
        self._getup_relief_count = 0
        self._getup_relief_last_at = None
        self._getup_relief_last_id = None
        self._getup_stall_last_t = None
        self._getup_handoff_wait_s = 0.0
        self._command_tx_at = self._command_tx_since = None
        self._motion_needs_neutral = set()
        self.generation = 0
        self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
        self.web_time = 0.0
        self.input_source = 'web'
        self.arm_pending = False
        self._hold_ramp = None
        self.seq = self.received = self.inferred = self.sent = self.bad_frames = self.gaps = 0
        self.last_error = ''
        self.stop_event = threading.Event()
        self.rx_times = collections.deque(maxlen=1000)
        self.infer_times = collections.deque(maxlen=500)
        self.infer_ms = collections.deque(maxlen=500)
        self.rx_intervals = collections.deque(maxlen=1000)
        self.loop_missed = 0
        self._fall_last_loop_missed = 0
        self._last_fall_event = None
        self._warm_tick = 0
        self._policy_cpu = None
        self._infer_summary_cache = None
        self._rx_summary_cache = None
        self.last_action = [0.0]*15
        self.started = time.monotonic()
        self.boot_pd = {}
        self.raw_pos = [SERVO_CENTER_POS]*15
        self.cal_done = [False]*15
        self.cal_reply = None
        self.cal_seq = 0
        self.cal_reply_event = threading.Event()
        self.cal_expected_index = None
        self.sitting_calibration_retry = None
        self.raw_mask = 0
        self.servo_reply = None
        self.servo_reply_event = threading.Event()
        self.servo_expected_reply = None
        self.guarded_servo_test = None

    def receive_boot_pd(self, raw):
        if not isinstance(raw, (bytes, bytearray)) or len(raw)!=32: return
        mask=int.from_bytes(raw[:2],'little')
        with self.lock:
            self.boot_pd={str(id):{'p':raw[2+i],'d':raw[17+i]} for i,id in enumerate(MOTOR_IDS) if mask&(1<<i)}

    def receive_raw(self, raw):
        try:
            pkt = decode_raw(raw)
        except ValueError:
            return
        with self.lock:
            self.raw_pos = pkt['pos']
            self.raw_mask = pkt['mask']
            self.cal_done = [self.mode == 'calibrate' and bool(pkt['held_mask'] & (1 << i))
                             for i in range(15)]

    def receive_cal_reply(self, raw):
        try:
            reply = decode_cal_reply(raw)
        except ValueError:
            return
        with self.lock:
            if self.cal_expected_index != (reply['seq'], reply['index']):
                return
            self.cal_reply = reply
            self.cal_reply_event.set()

    def receive_servo_reply(self, raw):
        try:
            pkt = decode_servo_reply(raw)
        except ValueError:
            return
        with self.lock:
            expected = (pkt['op'], pkt['target_id'])
            if pkt['op'] in SERVO_TEST_OPS:
                expected += (pkt['session'],)
            if self.servo_expected_reply != expected:
                return
            self.servo_reply = pkt
            self.servo_reply_event.set()

    def receive_diagnostics(self, raw):
        try:
            values = decode_diagnostics(raw)
        except ValueError:
            return
        with self.lock:
            previous = self.diagnostics.get('bridge_ready_us')
            if previous is not None and previous != values['bridge_ready_us']:
                self.voltage_packet = None; self.voltage_rx_time = 0.0
                self.mode = 'shadow'; self.generation += 1; self.arm_pending = False
                self.filter.reset(); self.recovery.reset(); self.policy_needs_reset = True
                self._imu_source_us = None
                self._imu_cod_state = None
                self._imu_cod_next_try = 0.0
                self._cancel_actions_locked()
            now = time.monotonic()
            if now - self.diagnostic_time > BATTERY_SAMPLE_MAX_AGE_S:
                self.battery_since = self.charge_since = None
            self.diagnostics, self.diagnostic_time = values, now
            if self.servo_feedback_log:
                self.servo_feedback_log.sample_voltage(values.get('servo_bus_voltage_mv'))

    def _battery_voltage(self, now):
        if now - self.diagnostic_time > BATTERY_SAMPLE_MAX_AGE_S:
            return None
        return self.diagnostics.get('servo_bus_voltage_mv') or None

    def _require_battery(self):
        if self.battery_phase != 'normal':
            raise ValueError('低电压保护中，请充电后重新使能。 Low battery protection is active.')

    def _require_motion_available(self):
        self._require_battery()
        if self.bridge_recovery:
            raise ValueError(BRIDGE_RECOVERY_REASON)
        if self.fault_hold:
            raise ValueError(FEEDBACK_HOLD_REASON)

    def _charge_reminder_locked(self, voltage, now):
        if self.charge_reminded:
            qualified = voltage is not None and voltage >= BATTERY_REARM_MV
            duration = BATTERY_REARM_CONFIRM_S
        else:
            qualified = voltage is not None and voltage <= CHARGE_REMINDER_MV
            duration = CHARGE_REMINDER_CONFIRM_S
        if not qualified:
            self.charge_since = None
        elif self.charge_since is None:
            self.charge_since = now
        elif now - self.charge_since >= duration and voltage > LOW_BATTERY_MV:
            self.charge_since = None
            self.charge_reminded = not self.charge_reminded
            if self.charge_reminded and self.battery_warning:
                threading.Thread(target=self.battery_warning, kwargs={'reminder': True},
                                 name='charge-reminder', daemon=True).start()

    def _battery_step_locked(self, now):
        voltage = self._battery_voltage(now)
        phase = self.battery_phase
        if phase == 'normal':
            self._charge_reminder_locked(voltage, now)
        if phase in ('normal', 'locked'):
            crossed = voltage is not None and (
                voltage <= LOW_BATTERY_MV if phase == 'normal' else voltage >= BATTERY_REARM_MV)
            if not crossed:
                self.battery_since = None
                return
            if self.battery_since is None:
                self.battery_since = now
                return
            duration = LOW_BATTERY_CONFIRM_S if phase == 'normal' else BATTERY_REARM_CONFIRM_S
            if now - self.battery_since < duration:
                return
            self.battery_since = None
            self.charge_since = None
            self.charge_reminded = phase != 'locked'
            if phase == 'locked':
                self.battery_phase = 'normal'
                return
            self.battery_deadline = now + BATTERY_WARNING_TIMEOUT_S
            self.battery_sit_since = None
            self._cancel_imu_recovery_locked('fault')
            self._cancel_preparation_locked()
            # The ordinary sit entry point enforces calibration, recovery and action interlocks.
            if (self.mode in ('hold', 'policy') and self.feedback and self.feedback.enabled
                    and self.sitstand_phase == 'idle'):
                try:
                    self.set_sitstand('sit')
                except ValueError as exc:
                    self.last_error = str(exc)
            self.battery_phase = 'warning'
            self._stop_pick_locked()
            self._stop_roulade_locked()
            self._stop_kick_locked()
            self._stop_headstand_locked()
            self.twist, self.head, self.mouth = [0.]*3, [0.]*4, 0.
            self.input_source = 'web'
            self.arm_pending = False
            self.generation += 1
            self.battery_warning_done = threading.Event()
            if self.battery_warning is not None:
                threading.Thread(target=self._play_battery_warning, args=(self.battery_warning_done,),
                                 name='battery-warning', daemon=True).start()
            else:
                self.battery_warning_done.set()
        fb, filt = self.feedback, self.filtered
        age = now - self.rx_time
        ready = (self.mode in ('hold', 'policy') and fb and fb.enabled and age < .15
                 and fb.imu_ok and age + elapsed_us(fb.sample_us, fb.imu_us)/1e6 <= IMU_STALE_S
                 and not fb.flags & 4 and fb.command_age_us <= 250000
                 and fb.mask & LEG_FEEDBACK_MASK == LEG_FEEDBACK_MASK and filt and filt['imu_fusion_ready']
                 and self.recovery.phase == 'walk')
        if (ready and not self.fault_hold and not self.bridge_recovery and now < self.battery_deadline):
            if self.action_preparation and self.action_preparation['name'] == 'sit':
                return
            if self.sitstand_phase == 'sit':
                if self.battery_sit_since is None:
                    self.battery_sit_since = now
                if now - self.battery_sit_since < BATTERY_SIT_SETTLE_S or not self.battery_warning_done.is_set():
                    return
        self.battery_phase = 'locked'
        self._cancel_imu_recovery_locked('fault')
        self.set_mode('off')
        self._disarm_now()

    def _play_battery_warning(self, done):
        try:
            self.battery_warning()
        finally:
            done.set()

    def receive_voltage(self, raw):
        try:
            packet = decode_voltage(raw)
        except ValueError:
            return
        with self.lock:
            if self.voltage_packet and packet['seq'] == self.voltage_packet['seq']:
                return
            if self.feedback:
                age = elapsed_us(self.feedback.sample_us, packet['sample_us'])
                if age < 0x80000000 and age > VOLTAGE_TIMEOUT_S*1e6:
                    return
                if age >= 0x80000000 and elapsed_us(packet['sample_us'], self.feedback.sample_us) > 100000:
                    return
            self.voltage_packet = packet
            self.voltage_rx_time = time.monotonic()

    def receive(self, raw):
        try:
            fb = decode_state(raw)
        except ValueError:
            with self.lock: self.bad_frames += 1
            return
        now = time.monotonic()
        with self.lock:
            old = self.feedback
            mcu_reset = False
            if old:
                step = elapsed_us(fb.seq, old.seq)
                if step == 0: return
                if step > 0x80000000:
                    mcu_reset = True
                    self._servo_feedback_history.clear()
                    self._servo_alarm_seen.clear()
                    self._encoder_alarms.clear()
                    self.voltage_packet = None; self.voltage_rx_time = 0.0
                    self.mode = 'shadow'; self.generation += 1
                    self.arm_pending = False; self.filter.reset()
                    self._cancel_imu_recovery_locked('fault')
                    self._reset_getup_stall_locked()
                    self._getup_handoff_wait_s = 0.0
                    self._imu_source_us = None
                    self._imu_cod_state = None
                    self._imu_cod_next_try = 0.0
                    self.recovery.reset(); self.policy_needs_reset = True
                    self._cancel_actions_locked()
                    self.cal_done = [False]*15
                    self.cal_expected_index = None
                    self.cal_reply_event.set()
                else:
                    self.gaps += step-1
                self.rx_intervals.append((now-self.rx_time)*1000)
            if self._imu_source_us is None:
                self._imu_source_time = 0.0
            else:
                imu_step = elapsed_us(fb.imu_us, self._imu_source_us)
                if imu_step > 0x80000000:
                    self.filter.reset(); self._imu_source_time = 0.0
                else:
                    self._imu_source_time += imu_step / 1e6
            self._imu_source_us = fb.imu_us
            bias_active = (
                self._imu_record is not None and self.mode in ('shadow', 'policy')
                and not self.roller_mode
                and self.recovery.phase == 'walk' and not self.pick_active
                and not (self._roulade_on(now) and self.action_preparation is None)
                and self.sitstand_phase == 'idle'
                and not self.kick_until and not self.headstand_active and not self._imu_job['active']
            )
            if not bias_active or mcu_reset:
                self.filter.command_acc_x_bias_ms2 = 0.0
            else:
                vx_frac = max(-1.0, min(1.0, self.twist[0] / COMMAND_ACC_X_BIAS_VX_FULL))
                target_bias = COMMAND_ACC_X_BIAS_MS2 * vx_frac
                prev_bias = self.filter.command_acc_x_bias_ms2
                dt = max(0.0, min(0.1, now - self.rx_time)) if old else 0.01
                max_step = COMMAND_ACC_X_BIAS_RATE_MS3 * dt
                delta = target_bias - prev_bias
                self.filter.command_acc_x_bias_ms2 = (
                    target_bias if abs(delta) <= max_step
                    else prev_bias + math.copysign(max_step, delta)
                )
            self.filtered = self.filter.update(fb.acc, fb.gyro, fb.angles, fb.velocities,
                timestamp=now, imu_timestamp=self._imu_source_time, imu_ok=fb.imu_ok)
            if self.filtered['imu_fusion_updated']:
                self.heading.observe(self._heading_motion_locked(now), self.filtered['grav'],
                                     self.filtered['gyro_rad'], self._imu_source_time)
            # STM32 retains the last measured angle when a servo does not reply.
            # Only real replies enter the history used by the motion readiness check.
            self._servo_feedback_history.append((fb.seq, fb.sample_us, now, fb.mask))
            if self.mode in ('policy', 'hold') and fb.enabled and not mcu_reset:
                activity = self._stall_activity_locked(now) if self.mode == 'policy' else 'walk'
                self.stall.observe(fb, self.filtered, activity=activity)
            elif self.stall.last_sample is not None:
                self.stall.reset()
            if fb.servo_errors and fb.servo_errors != NO_SERVO_ERRORS:
                for index, code in enumerate(fb.servo_errors):
                    if code:
                        self._servo_alarm_seen[index] = (code, now)
                        if code & EncoderAlarm.BIT:
                            if index not in self._encoder_alarms:
                                self._encoder_alarms[index] = EncoderAlarm()
                            self._encoder_alarms[index].observe(now)
            if fb.servo_errors is not None:
                for index, state in self._encoder_alarms.items():
                    if not (fb.servo_errors[index] & EncoderAlarm.BIT) and (fb.mask & (1 << index) or fb.servo_errors[index]):
                        state.started = None
            if self.servo_feedback_log:
                self.servo_feedback_log.observe(fb, old, self.mode, now, self.diagnostics.get('servo_bus_voltage_mv'),
                                               self.diagnostic_time, reset=mcu_reset)
            self.feedback, self.rx_time = fb, now
            self._maybe_sync_imu_cod_locked(now)
            self._check_roller_glide_locked(now)
            self.received += 1; self.rx_times.append(now)

    def _require_feedback(self, mask):
        fb = self.feedback
        if not fb or time.monotonic()-self.rx_time > .15:
            raise ValueError('MCU feedback is stale')
        if not fb.imu_ok or (fb.mask & mask) != mask:
            raise ValueError('required servo feedback / IMU missing')
        return fb

    def _heading_motion_locked(self, now):
        return (self.mode == 'policy'
                and self.recovery.phase == 'walk' and not self.pick_active
                and not self._roulade_on(now) and self.sitstand_phase == 'idle'
                and not self.kick_until and not self.headstand_active and not self.action_preparation
                and not self._imu_job['active'])

    def set_heading_hold(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('heading hold enabled must be true or false')
        with self.lock:
            self.heading.enabled = enabled
            self.heading.release()
            self.generation += 1
            return self.heading.status()

    def _disarm_now(self):
        self.arm_pending = False
        self.seq = (self.seq + 1) & 0xffffffff
        sample = self.feedback.sample_us if self.feedback else 0
        self.bridge.notify('duck_command', encode_command(self.seq, sample, DISARM, self.policy.default_deg))

    def _check_imu_idle_locked(self):
        if self._imu_job['active']:
            raise ValueError('IMU calibration is in progress. Wait for it to finish or exit calibration.')

    def _imu_cod_rpc(self, op, *, gains=(0, 0, 0), timeout=1.0):
        with self._imu_cod_lock:
            self._imu_cod_seq = (self._imu_cod_seq % 0xffff) + 1
            seq = self._imu_cod_seq
            payload = encode_imu_cod(op, seq=seq, gains=gains)
            try:
                if self._cod_client is not None:
                    raw = self._cod_client(payload, timeout)
                else:
                    address = getattr(self.bridge, 'address', None)
                    if not isinstance(address, str) or not address or not callable(getattr(self.bridge, 'call', None)):
                        with self.lock:
                            self._imu_cod_supported = False
                        return None
                    client = type(self.bridge)(address)
                    try:
                        if not client.connect(timeout=min(timeout, 0.5)):
                            return None
                        raw = client.call('duck_imu_cod', payload, timeout=timeout)
                    finally:
                        client.disconnect()
            except Exception as exc:
                text = str(exc).lower()
                if 'not available' in text or 'unknown method' in text or 'method not found' in text:
                    with self.lock:
                        self._imu_cod_supported = False
                return None
            if raw is None:
                return None
            try:
                reply = decode_imu_cod(raw)
            except ValueError:
                return None
            with self.lock:
                self._imu_cod_supported = True
                self._imu_cod_state = reply
            return reply

    def _should_apply_saved_cod_locked(self):
        state = self._imu_cod_state
        if not state or state.get('cod_applied') or state.get('busy'):
            return False
        if not self._imu_record:
            return False
        saved = extract_cod(self._imu_record)
        if not saved:
            return False
        needed, _ = cod_needs_calibration(self._imu_record, state)
        if needed:
            return False
        if self.mode not in ('off', 'shadow', 'calibrate'):
            return False
        if self.feedback and self.feedback.enabled:
            return False
        return True

    def _maybe_sync_imu_cod_locked(self, now):
        if (self.stop_event.is_set() or self._imu_cod_supported is False
                or self._imu_cod_syncing or self._imu_job['active']
                or now < self._imu_cod_next_try):
            return
        if not (self.feedback and self.feedback.imu_ok):
            return
        if self._imu_cod_state is None or self._should_apply_saved_cod_locked():
            self._imu_cod_syncing = True
            threading.Thread(target=self._sync_imu_cod_bg, name='imu-cod-sync', daemon=True).start()

    def _sync_imu_cod_bg(self):
        try:
            reply = self._imu_cod_rpc(IMU_COD_STATUS, timeout=1.0)
            if reply is None:
                with self.lock:
                    self._imu_cod_next_try = time.monotonic() + 5.0
                return
            gains = None
            with self.lock:
                if self._should_apply_saved_cod_locked():
                    gains = tuple(extract_cod(self._imu_record)['gains'])
            if gains is None:
                return
            reply = self._imu_cod_rpc(IMU_COD_APPLY, gains=gains, timeout=1.0)
            deadline = time.monotonic() + 2.5
            while reply is not None and reply['busy'] and time.monotonic() < deadline:
                if self.stop_event.wait(0.05):
                    return
                reply = self._imu_cod_rpc(IMU_COD_STATUS, timeout=1.0)
            if reply and reply.get('cod_applied'):
                print(f"[imu-cod] restored saved gyro gains {list(gains)} for usid={reply.get('usid')}",
                      flush=True)
            else:
                with self.lock:
                    self._imu_cod_next_try = time.monotonic() + 3.0
        finally:
            with self.lock:
                self._imu_cod_syncing = False

    def _run_imu_cod_for_calibration(self, token, generation):
        with self.lock:
            self._check_imu_job_locked(token, generation)
            if self._imu_cod_supported is False:
                return None
            need_probe = self._imu_cod_state is None
        if need_probe:
            probed = self._imu_cod_rpc(IMU_COD_STATUS, timeout=1.0)
            if probed is None:
                with self.lock:
                    if self._imu_cod_supported is False:
                        return None
                return None
        with self.lock:
            self._check_imu_job_locked(token, generation)
            if self._imu_cod_supported is False:
                return None
            if self.feedback and self.feedback.enabled:
                raise ValueError('Unload all joints before calibrating the IMU.')
        for attempt in range(4):
            with self.lock:
                self._check_imu_job_locked(token, generation)
                self._imu_job.update(
                    phase='cod', progress=0.0, samples=0,
                    message=('Calibrating gyroscope sensitivity (COD)… Keep the board still.'
                             if attempt == 0 else
                             f'Movement detected during COD. Retrying ({attempt}/3)…'),
                )
            if self.stop_event.wait(IMU_CALIBRATION_SETTLE_S):
                raise ValueError('Calibration cancelled because the app stopped.')
            with self.lock:
                self._check_imu_job_locked(token, generation)
            reply = self._imu_cod_rpc(IMU_COD_RUN, timeout=1.0)
            if reply is None:
                with self.lock:
                    if self._imu_cod_supported is False:
                        return None
                raise ValueError('IMU gyroscope calibration (COD) failed to start. Try again.')
            deadline = time.monotonic() + 4.5
            while reply['busy'] and time.monotonic() < deadline:
                if self.stop_event.wait(0.05):
                    raise ValueError('Calibration cancelled because the app stopped.')
                with self.lock:
                    self._check_imu_job_locked(token, generation)
                polled = self._imu_cod_rpc(IMU_COD_STATUS, timeout=1.0)
                if polled is None:
                    raise ValueError('Lost connection while running IMU gyroscope calibration (COD).')
                reply = polled
            if reply['busy']:
                raise ValueError('IMU gyroscope calibration (COD) timed out. Try again.')
            if reply['ok'] and reply['cod_status'] == 0:
                # Wait briefly for fresh post-COD IMU frames to resume before sampling zero offset.
                resume_deadline = time.monotonic() + 1.5
                with self.lock:
                    base_stamp = self._imu_source_time
                while time.monotonic() < resume_deadline:
                    with self.lock:
                        self._check_imu_job_locked(token, generation)
                        if (self.feedback and self.feedback.imu_ok
                                and self._imu_source_time > base_stamp):
                            break
                    if self.stop_event.wait(0.02):
                        raise ValueError('Calibration cancelled because the app stopped.')
                return dict(
                    gains=list(reply['gains']),
                    usid=reply['usid'],
                    status=0,
                    cod_ms=reply['cod_ms'],
                    rev_id=reply['rev_id'],
                    fw_ver=reply['fw_ver'],
                )
            if reply['cod_status'] & 0x08:
                if attempt < 3:
                    continue
                raise ValueError('Movement detected. Hold the board still and try again.')
            raise ValueError(
                f"IMU gyroscope calibration (COD) failed (0x{reply['cod_status']:02X}). Keep the board still and try again."
            )
        return None

    def _imu_status_locked(self):
        record = self._imu_record or {}
        cod_saved = extract_cod(record) if record else None
        cod_needed, cod_reason = cod_needs_calibration(record or None, self._imu_cod_state)
        gyro_scale = extract_gyro_scale(record) if record else None
        pitch_meas = record.get('pitch_scale_measurement') if record else None
        status = dict(self._imu_job, calibrated=bool(record), seconds=SAMPLE_SECONDS,
                      method='offset', acc_offset_ms2=record.get('acc_offset_ms2'),
                      gyro_zero_dps=record.get('gyro_zero_dps'),
                      gyro_scale=gyro_scale,
                      pitch_calibrated=bool(pitch_meas),
                      pitch_scale_measurement=pitch_meas,
                      calibrated_at=record.get('calibrated_at'), measurement=record.get('measurement'),
                      cod_supported=bool(self._imu_cod_supported),
                      cod_applied=bool(self._imu_cod_state and self._imu_cod_state.get('cod_applied')),
                      cod_needed=cod_needed,
                      cod_reason=cod_reason,
                      cod_usid=self._imu_cod_state.get('usid') if self._imu_cod_state else None,
                      cod=cod_saved)
        if status['active']:
            phase = self._imu_job.get('phase')
            if phase in ('cod', *IMU_PITCH_PHASES):
                status['phase'] = phase
            else:
                status['phase'] = 'sampling' if status['samples'] else 'settling'
        else:
            status.pop('phase', None)
        return status

    def _imu_calibration_feedback_locked(self):
        fb = self._require_feedback(0)
        if time.monotonic() - self.rx_time + elapsed_us(fb.sample_us, fb.imu_us)/1e6 > IMU_STALE_S:
            raise ValueError('IMU readings are stale. Check the connection and try again.')
        return fb

    def _prepare_imu_job_locked(self):
        if self.mode not in ('off', 'shadow', 'hold', 'calibrate'):
            raise ValueError('Stop motion and hold the board upright and still.')
        if self.mode == 'calibrate' and (any(self.cal_done) or self.cal_expected_index is not None):
            raise ValueError('Unload all joints before calibrating the IMU.')
        if (self.action_preparation or self.pick_active or self._roulade_on(time.monotonic())
                or self.sitstand_phase != 'idle' or self.kick_until or self.headstand_active):
            raise ValueError('Wait for the current action to finish before calibrating.')
        self._imu_calibration_feedback_locked()
        self.twist, self.head, self.mouth = [0.]*3, [0.]*4, 0.
        self.generation += 1
        self._imu_job_token += 1
        return self._imu_job_token, self.generation

    def start_imu_calibration(self, *, two_step=False):
        two_step = bool(two_step)
        with self.lock:
            if self._imu_job['active']:
                return self._imu_status_locked()
            token, generation = self._prepare_imu_job_locked()
            self._imu_job = dict(state='sampling', active=True, progress=0., samples=0,
                                 retry=0, max_retries=IMU_CALIBRATION_MAX_RETRIES,
                                 two_step=two_step, step=1, step1_saved=False,
                                 message='Hold the board still before sampling.')
            threading.Thread(target=self._sample_imu_calibration, args=(token, generation, two_step),
                             name='imu-calibration', daemon=True).start()
            return self._imu_status_locked()

    def start_imu_pitch_calibration(self):
        with self.lock:
            if self._imu_job['active']:
                return self._imu_status_locked()
            if not self._imu_record:
                raise ValueError('Complete upright IMU calibration before pitch sensitivity calibration.')
            token, generation = self._prepare_imu_job_locked()
            record = dict(self._imu_record)
            self._imu_job = dict(state='sampling', active=True, phase='pitch_wait_upright',
                                 progress=0., samples=0, retry=0, max_retries=0,
                                 two_step=True, step=2, step1_saved=True, pitch_deg=0.0,
                                 message='Hold Duck upright and still, then lay it flat forward (~90 degrees).')
            threading.Thread(target=self._run_imu_pitch_only, args=(token, generation, record),
                             name='imu-pitch-calibration', daemon=True).start()
            return self._imu_status_locked()

    def skip_imu_pitch_calibration(self):
        with self.lock:
            if (self._imu_job['active']
                    and self._imu_job.get('phase') in IMU_PITCH_PHASES
                    and self._imu_record):
                self._imu_job_token += 1
                self._imu_job.update(
                    state='saved', active=False, progress=1.0, step=1, step1_saved=True,
                    pitch_skipped=True,
                    message='IMU calibrated and saved.',
                )
            return self._imu_status_locked()

    def _check_imu_job_locked(self, token, generation):
        if self.stop_event.is_set():
            raise ValueError('Calibration cancelled because the app stopped.')
        if token != self._imu_job_token or not self._imu_job['active'] or generation != self.generation:
            raise ValueError('Calibration cancelled because the control mode changed.')

    def _collect_imu_window(self, token, generation):
        if self.stop_event.wait(IMU_CALIBRATION_SETTLE_S):
            raise ValueError('Calibration cancelled because the app stopped.')
        with self.lock:
            self._check_imu_job_locked(token, generation)
            # The first accepted frame must arrive after this window's settling period.
            last_stamp = self._imu_source_time
        rows = []
        deadline = time.monotonic() + SAMPLE_SECONDS + 2
        while not self.stop_event.wait(.005):
            with self.lock:
                self._check_imu_job_locked(token, generation)
                fb = self._imu_calibration_feedback_locked()
                if time.monotonic() > deadline:
                    raise ValueError('Not enough IMU readings. Check the connection and try again.')
                stamp = self._imu_source_time
                if stamp < last_stamp:
                    raise ValueError('The IMU restarted. Try again.')
                if stamp == last_stamp:
                    continue
                last_stamp = stamp
                if not rows:
                    self._imu_job['message'] = f'Keep the board still. Calibrating for {SAMPLE_SECONDS:g} seconds…'
                rows.append((stamp, list(fb.acc), list(fb.gyro)))
                span = stamp - rows[0][0]
                self._imu_job.update(samples=len(rows), progress=min(1., span/SAMPLE_SECONDS))
                if span >= SAMPLE_SECONDS:
                    return rows
        raise ValueError('Calibration cancelled because the app stopped.')

    def _save_imu_record_locked(self, record):
        correction = ImuCorrection(record)
        save_imu(self._imu_path, record)
        self._imu_record = record
        self._imu_load_failed = False
        self.filter.set_correction(correction)
        self.filtered = None
        self.recovery.reset()
        self.policy_needs_reset = True
        self.generation += 1
        return self.generation

    def _collect_pitch_tilt_rows(self, token, generation, acc_offset, gyro_zero, seed_rows=None):
        """Collect continuous IMU frames from upright pose through forward-flat ~90 deg hold."""
        rows = list(seed_rows) if seed_rows else []
        acc_cal_buf = [[v + o for v, o in zip(r[1], acc_offset)] for r in rows]
        gyro_unb_buf = [[g - z for g, z in zip(r[2], gyro_zero)] for r in rows]
        upright_ref = (0.0, 0.0, -1.0)

        def angle_from_upright(a):
            n = math.hypot(*a)
            if n <= 1e-6:
                return 0.0
            dot = max(-1.0, min(1.0, (a[0] * upright_ref[0] + a[1] * upright_ref[1] + a[2] * upright_ref[2]) / n))
            return math.degrees(math.acos(dot))

        has_upright = False
        if rows and rows[-1][0] - rows[0][0] >= PITCH_CAL_START_SECONDS - 0.04 and len(rows) >= 10:
            calm0, _, gu0, _, _, _, _ = window_calm_stats(acc_cal_buf, gyro_unb_buf)
            if calm0 and gu0 is not None and angle_from_upright(gu0) <= PITCH_CAL_UPRIGHT_MAX_DEG:
                has_upright = True

        with self.lock:
            self._check_imu_job_locked(token, generation)
            last_stamp = rows[-1][0] if rows else self._imu_source_time
            self._imu_job.update(
                phase='pitch_tilt' if has_upright else 'pitch_wait_upright',
                step=2, step1_saved=True, progress=0.0, samples=len(rows), pitch_deg=0.0,
                message=('Step 1 saved. Lay Duck flat forward (~90 degrees) and hold still.'
                         if has_upright else
                         'Hold Duck upright and still first, then lay it flat forward (~90 degrees).'),
            )

        deadline = time.monotonic() + IMU_PITCH_TIMEOUT_S
        hold_start_stamp = None
        last_calm_upright_idx = 0 if has_upright else None

        while not self.stop_event.wait(0.005):
            with self.lock:
                self._check_imu_job_locked(token, generation)
                fb = self._imu_calibration_feedback_locked()
                if time.monotonic() > deadline:
                    raise ValueError('Pitch sensitivity calibration timed out. Lay Duck flat forward (~90 degrees) and try again.')
                stamp = self._imu_source_time
                if stamp < last_stamp:
                    raise ValueError('The IMU restarted. Try again.')
                if stamp == last_stamp:
                    continue
                if rows and stamp - last_stamp > 0.1:
                    raise ValueError('IMU readings were interrupted during tilt. Try again.')
                last_stamp = stamp
                acc_raw = list(fb.acc)
                gyro_raw = list(fb.gyro)
                a_cal = [v + o for v, o in zip(acc_raw, acc_offset)]
                g_unb = [g - z for g, z in zip(gyro_raw, gyro_zero)]
                rows.append((stamp, acc_raw, gyro_raw))
                acc_cal_buf.append(a_cal)
                gyro_unb_buf.append(g_unb)

                pitch_deg = angle_from_upright(a_cal)

                # Check trailing start-window for upright readiness (and trim idle wait buffer).
                if pitch_deg <= PITCH_CAL_UPRIGHT_MAX_DEG:
                    hold_start_stamp = None
                    w_start = len(rows) - 1
                    while w_start > 0 and stamp - rows[w_start][0] < PITCH_CAL_START_SECONDS:
                        w_start -= 1
                    if stamp - rows[w_start][0] >= PITCH_CAL_START_SECONDS - 0.04 and len(rows) - w_start >= 10:
                        calm_u, _, gu, _, _, _, _ = window_calm_stats(acc_cal_buf[w_start:], gyro_unb_buf[w_start:])
                        if calm_u and gu is not None and angle_from_upright(gu) <= PITCH_CAL_UPRIGHT_MAX_DEG:
                            has_upright = True
                            last_calm_upright_idx = w_start
                            if last_calm_upright_idx > 120:
                                cut = last_calm_upright_idx - 20
                                del rows[:cut]
                                del acc_cal_buf[:cut]
                                del gyro_unb_buf[:cut]
                                last_calm_upright_idx -= cut

                if not has_upright:
                    self._imu_job.update(
                        phase='pitch_wait_upright', progress=0.0, samples=len(rows),
                        pitch_deg=round(pitch_deg, 1),
                        message='Hold Duck upright and still first, then lay it flat forward (~90 degrees).',
                    )
                    continue

                # Check whether Duck reached the flat pose and is holding still.
                if pitch_deg >= PITCH_CAL_MIN_ANGLE_DEG:
                    w_still = len(rows) - 1
                    while w_still > 0 and stamp - rows[w_still][0] < 0.15:
                        w_still -= 1
                    is_still_now = (
                        len(rows) - w_still >= 8
                        and window_calm_stats(acc_cal_buf[w_still:], gyro_unb_buf[w_still:])[0]
                    )
                    if is_still_now:
                        if hold_start_stamp is None:
                            hold_start_stamp = rows[w_still][0]
                        hold_span = stamp - hold_start_stamp
                        self._imu_job.update(
                            phase='pitch_hold',
                            progress=min(1.0, hold_span / PITCH_CAL_HOLD_SECONDS),
                            samples=len(rows),
                            pitch_deg=round(pitch_deg, 1),
                            message='Flat pose detected. Hold still…',
                        )
                        if hold_span >= PITCH_CAL_HOLD_SECONDS:
                            w_end = len(rows) - 1
                            while w_end > 0 and stamp - rows[w_end][0] < PITCH_CAL_HOLD_SECONDS - 0.02:
                                w_end -= 1
                            if window_calm_stats(acc_cal_buf[w_end:], gyro_unb_buf[w_end:])[0]:
                                return rows
                    else:
                        hold_start_stamp = None
                        self._imu_job.update(
                            phase='pitch_tilt', progress=0.0, samples=len(rows),
                            pitch_deg=round(pitch_deg, 1),
                            message='Lay Duck flat forward (~90 degrees) and hold still.',
                        )
                else:
                    hold_start_stamp = None
                    self._imu_job.update(
                        phase='pitch_tilt', progress=0.0, samples=len(rows),
                        pitch_deg=round(pitch_deg, 1),
                        message='Step 1 saved. Lay Duck flat forward (~90 degrees) and hold still.',
                    )
        raise ValueError('Calibration cancelled because the app stopped.')

    def _run_pitch_step_and_save(self, token, generation, base_record, seed_rows=None):
        pitch_rows = self._collect_pitch_tilt_rows(
            token, generation, base_record['acc_offset_ms2'], base_record['gyro_zero_dps'],
            seed_rows=seed_rows,
        )
        pitch_res = estimate_pitch_gyro_scale(
            pitch_rows, base_record['acc_offset_ms2'], base_record['gyro_zero_dps'],
        )
        updated = dict(base_record)
        updated['gyro_scale'] = pitch_res['gyro_scale']
        updated['pitch_scale_measurement'] = pitch_res['measurement']
        with self.lock:
            self._check_imu_job_locked(token, generation)
            self._save_imu_record_locked(updated)
            self._imu_job.update(
                state='saved', active=False, progress=1.0, step=2, step1_saved=True,
                pitch_skipped=False,
                message='IMU calibrated and saved.',
            )
        print(f"[imu-calibration] saved pitch scale: "
              f"{json.dumps(pitch_res['measurement'], allow_nan=False)}", flush=True)

    def _run_imu_pitch_only(self, token, generation, base_record):
        try:
            self._run_pitch_step_and_save(token, generation, base_record, seed_rows=None)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            with self.lock:
                if token == self._imu_job_token and self._imu_job['active']:
                    cancelled = self.stop_event.is_set() or generation != self.generation
                    prefix = 'Previous calibration kept. ' if self._imu_record else ''
                    self._imu_job.update(state='cancelled' if cancelled else 'error', active=False,
                                         step=2, step1_saved=True,
                                         message=prefix + str(exc))

    def _sample_imu_calibration(self, token, generation, two_step=False):
        retry = 0
        try:
            cod_info = self._run_imu_cod_for_calibration(token, generation)
            with self.lock:
                self._check_imu_job_locked(token, generation)
                self._imu_job.update(phase='settling', progress=0., samples=0,
                                     message='Hold the board still before sampling.')
            while True:
                rows = self._collect_imu_window(token, generation)
                try:
                    record = estimate_imu(rows)
                    if cod_info is not None:
                        record['cod'] = cod_info
                    break
                except ImuMovementError as exc:
                    values = ' '.join(f'{name}={value:.4f}' for name, value in exc.metrics.items())
                    print(f'[imu-calibration] rejected window {retry + 1}, samples={len(rows)} '
                          f'{values} exceeded={",".join(exc.exceeded)}', flush=True)
                    with self.lock:
                        self._check_imu_job_locked(token, generation)
                        if retry == IMU_CALIBRATION_MAX_RETRIES:
                            raise ValueError(f'No stable IMU readings after {retry} automatic retries. '
                                             'Support the board and try again.') from exc
                        retry += 1
                        self._imu_job.update(retry=retry, samples=0, progress=0.,
                                             message=f'Movement detected. Retrying ({retry}/{IMU_CALIBRATION_MAX_RETRIES}).')
            with self.lock:
                self._check_imu_job_locked(token, generation)
                # Always save Step 1 immediately so skipping/cancelling/failing Step 2 never loses it.
                generation = self._save_imu_record_locked(record)
                if not two_step:
                    self._imu_job.update(state='saved', active=False, progress=1.,
                                         step=1, step1_saved=True,
                                         message='IMU calibrated and saved.')
                else:
                    self._imu_job.update(step=2, step1_saved=True, retry=0, progress=0.)
            print(f"[imu-calibration] saved window {retry + 1}: "
                  f"{json.dumps(record['measurement'], allow_nan=False)}", flush=True)
            if two_step:
                # Seed Step 2 with the last ~0.35 s of Step 1's calm upright readings.
                seed_start = len(rows) - 1
                while seed_start > 0 and rows[-1][0] - rows[seed_start][0] < 0.35:
                    seed_start -= 1
                self._run_pitch_step_and_save(token, generation, record, seed_rows=rows[seed_start:])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f'[imu-calibration] failed (step={self._imu_job.get("step")} phase={self._imu_job.get("phase")}): {exc}',
                  flush=True)
            with self.lock:
                if token == self._imu_job_token and self._imu_job['active']:
                    cancelled = self.stop_event.is_set() or generation != self.generation
                    prefix = 'Previous calibration kept. ' if self._imu_record else ''
                    self._imu_job.update(state='cancelled' if cancelled else 'error', active=False,
                                         message=prefix + str(exc))

    def reset_imu_calibration(self):
        with self.lock:
            self._check_imu_idle_locked()
            if self.mode not in ('off', 'shadow', 'hold', 'calibrate'):
                raise ValueError('Stop motion before resetting IMU calibration.')
            try:
                disable_imu(self._imu_path)
            except OSError as exc:
                raise ValueError('Could not reset calibration. Previous calibration kept.') from exc
            self._imu_record = None
            self._imu_load_failed = False
            self.filter.set_correction(None)
            self.filtered = None
            self.recovery.reset()
            self.policy_needs_reset = True
            self.generation += 1
            self._imu_job = dict(state='idle', active=False, progress=0., samples=0,
                                 message='IMU calibration reset. Previous calibration backed up.')
            return self._imu_status_locked()

    def set_mode(self, mode):
        if mode not in ('shadow', 'off', 'hold', 'policy', 'calibrate', 'servo_debug'):
            raise ValueError('unknown mode')
        with self.lock:
            if mode not in ('off', 'shadow'):
                self._require_battery()
                if self.bridge_recovery:
                    raise ValueError(BRIDGE_RECOVERY_REASON)
            if self._imu_job['active']:
                if mode == 'off' or (self.mode == 'calibrate' and mode == 'shadow'):
                    self._imu_job_token += 1
                    self._imu_job.update(state='cancelled', active=False, message='Calibration cancelled. Previous calibration kept.')
                elif mode != self.mode or mode == 'calibrate':
                    self._check_imu_idle_locked()
            if mode == 'policy' and self.sitstand_phase != 'idle':
                raise ValueError('stand up before switching to walk')
            if mode == 'policy' and self.kick_until:
                raise ValueError('wait for kick to finish before switching to walk')
            if mode == 'policy' and self.headstand_active:
                raise ValueError('exit headstand before switching to walk')
            if mode == 'off' and self.servo_feedback_log:
                self.servo_feedback_log.request_off(self.feedback, self.mode, time.monotonic(),
                    self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time, self.rx_time)
            self._cancel_imu_recovery_locked('manual')
            if mode == self.mode and mode != 'calibrate' and not self.fault_hold:
                self._finish_roller_glide_locked('interrupted')
                self._cancel_preparation_locked()
                self.web_time = time.monotonic()
                return {'mode': self.mode}
            if mode in ('hold', 'policy') and self.mode in EXCLUSIVE_MODES:
                raise ValueError('exit calibrate/servo_debug first')
            fb = None
            if mode in ('hold', 'policy'):
                fb = self._require_feedback(0)
            self.stall.reset()
            self._reset_getup_stall_locked()
            previous = self.mode
            self._roller_stride = None
            self._finish_roller_glide_locked('interrupted')
            self.generation += 1; self.mode = mode
            self.fault_hold = False
            self.heading.reset()
            self._reset_recovery_locked(enter_getup_if_fallen=(mode == 'policy'))
            self.policy_needs_reset = True
            self._cancel_actions_locked()
            self.last_error = ''
            self.web_time = time.monotonic()
            self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
            self.arm_pending = fb is not None and not fb.enabled
            self._hold_ramp = None
            if previous == 'calibrate' and mode != 'calibrate':
                self.cal_done = [False]*15
                self.cal_expected_index = None
                self.cal_reply_event.set()
                self.bridge.notify('duck_cal', encode_cal(CAL_EXIT))
            if previous == 'servo_debug' and mode != 'servo_debug':
                self.bridge.notify('duck_servo', encode_servo(SERVO_EXIT, 10))
            if mode == 'calibrate':
                self._disarm_now()
                self.cal_done = [False]*15
                self.cal_expected_index = None
                self.cal_reply_event.set()
                self.bridge.notify('duck_cal', encode_cal(CAL_ENTER))
            elif mode == 'servo_debug':
                # Opening setup stops motion before the MCU takes the servo bus.
                self._disarm_now()
                self.bridge.notify('duck_servo', encode_servo(SERVO_ENTER, 10))
            elif previous in EXCLUSIVE_MODES:
                self._disarm_now()
        with self.policy_lock:
            for model in self._models():
                model.reset_action_filter()
        return {'mode': mode}

    def set_roller_mode(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('roller enabled must be true or false')
        with self.lock:
            if enabled != self.roller_mode:
                self._check_imu_idle_locked()
                if self.action_preparation:
                    raise ValueError('wait for the current action to finish preparing')
            if enabled != self.roller_mode and self.kick_until:
                raise ValueError('wait for kick to finish before switching roller mode')
            if enabled != self.roller_mode and self.sitstand_phase != 'idle':
                raise ValueError('stand up before switching roller mode')
            if enabled != self.roller_mode and self._roulade_on(time.monotonic()):
                raise ValueError('wait for roulade to finish before switching roller mode')
            if enabled != self.roller_mode and self.headstand_active:
                raise ValueError('exit headstand before switching roller mode')
            if enabled != self.roller_mode:
                with self.policy_lock:
                    self.policy = self.roller_policy if enabled else self.walk_policy
                    self.policy.reset_action_filter()
                    self.policy.warm(1)
                    rg = getattr(self, 'roller_getup_policy', None)
                    active_gu = rg if (enabled and rg is not None and rg.loaded) else self.getup_policy
                    active_gu.reset_action_filter()
                    active_gu.warm(1)
                self.roller_mode = enabled
                self._hold_ramp = None  # The new model has a different default pose.
                self.stall.clear_candidates()  # Start the new mode with fresh alarm evidence.
                self._roller_stride = None
                self._finish_roller_glide_locked('interrupted')
                self.heading.kp = self.heading.SKATE_KP if enabled else self.heading.KP
                self.heading.reset()
                # Drop any action computed by the previously selected walk model.
                self.generation += 1
                if (self.recovery.phase == 'walk' and not self.pick_active
                        and not self._roulade_on(time.monotonic()) and not self.headstand_active):
                    self.policy_needs_reset = True
                self.twist = [0.0]*3
                self.web_time = time.monotonic()
            if enabled:
                self.filter.command_acc_x_bias_ms2 = 0.0
            return dict(enabled=self.roller_mode, model=self.policy.file,
                        action_scale=self.policy.action_scale, action_alpha=self.policy.action_alpha,
                        action_alpha_head=self.policy.action_alpha_head)

    def _load_model_bundle(self, profile):
        model_dir = profile_model_dir(profile)
        messages = []

        def load_one(name, *, use_model_home=False, optional=False):
            model = Policy()
            ok, msg = model.load(model_dir / name, use_model_home=use_model_home)
            if not ok:
                if optional:
                    return model, None
                raise RuntimeError(msg)
            messages.append(msg)
            return model, msg

        walk_policy, _ = load_one('xgoduck_walk.onnx')
        roller_policy, _ = load_one('xgoduck_roller.onnx', use_model_home=True)
        # One home is shared by default pose, relative joint observations and
        # action offsets. Only leg values override the ONNX metadata.
        for index, motor_id in enumerate(POLICY_IDS):
            if motor_id in ROLLER_LEG_DEFAULT_DEG:
                roller_policy.home_deg[index] = ROLLER_LEG_DEFAULT_DEG[motor_id]
        roller_policy.action_scale = 0.6
        roller_policy.set_action_alphas(leg=0.4, head=0.5)

        getup_policy, _ = load_one('xgoduck_getup.onnx')
        roller_getup_policy, msg_rg = load_one('xgoduck_roller_getup.onnx', use_model_home=True, optional=True)
        if msg_rg is not None:
            for index, motor_id in enumerate(POLICY_IDS):
                if motor_id in ROLLER_LEG_DEFAULT_DEG:
                    roller_getup_policy.home_deg[index] = ROLLER_LEG_DEFAULT_DEG[motor_id]
            roller_getup_policy.action_scale = ACTION_SCALE
            roller_getup_policy.set_action_alphas(leg=ACTION_ALPHA, head=ACTION_ALPHA_HEAD)

        pick_policy, _ = load_one('xgoduck_pick.onnx')
        roulade_policy, _ = load_one('xgoduck_roulade.onnx')
        sitstand_policy, _ = load_one('xgoduck_sitstand.onnx')
        right_kick_policy, _ = load_one('xgoduck_ballkick_right.onnx')
        left_kick_policy, _ = load_one('xgoduck_ballkick_left.onnx')
        kick_policies = {'left': left_kick_policy, 'right': right_kick_policy}
        for model in kick_policies.values():
            model.action_scale = 1.0
            model.set_action_alphas(leg=0.2, head=0.2)

        headstand_policy, msg_hs = load_one('xgoduck_headstand_flip.onnx', use_model_home=True, optional=True)
        if msg_hs is not None:
            headstand_policy.action_scale = 1.0
            headstand_policy.set_action_alphas(leg=HEADSTAND_ALPHA, head=HEADSTAND_ALPHA)

        return dict(
            walk_policy=walk_policy,
            roller_policy=roller_policy,
            getup_policy=getup_policy,
            roller_getup_policy=roller_getup_policy,
            pick_policy=pick_policy,
            roulade_policy=roulade_policy,
            sitstand_policy=sitstand_policy,
            right_kick_policy=right_kick_policy,
            left_kick_policy=left_kick_policy,
            kick_policies=kick_policies,
            headstand_policy=headstand_policy,
            model_message='; '.join(messages),
        )

    def _install_model_bundle_locked(self, bundle):
        self.walk_policy = bundle['walk_policy']
        self.roller_policy = bundle['roller_policy']
        self.getup_policy = bundle['getup_policy']
        self.roller_getup_policy = bundle['roller_getup_policy']
        self.pick_policy = bundle['pick_policy']
        self.roulade_policy = bundle['roulade_policy']
        self.sitstand_policy = bundle['sitstand_policy']
        self.right_kick_policy = bundle['right_kick_policy']
        self.left_kick_policy = bundle['left_kick_policy']
        self.kick_policies = bundle['kick_policies']
        self.headstand_policy = bundle['headstand_policy']
        self.model_message = bundle['model_message']
        self.policy = self.roller_policy if self.roller_mode else self.walk_policy

    def set_robot_profile(self, profile):
        profile = validate_robot_profile(profile)
        switch_lock = getattr(self, '_profile_switch_lock', None)
        if switch_lock is None:
            switch_lock = threading.Lock()
            self._profile_switch_lock = switch_lock
        with switch_lock:
            with self.lock:
                current = getattr(self, 'robot_profile', DEFAULT_PROFILE)
                if profile == current:
                    return dict(profile_info(profile), changed=False, disarmed=False, model=self.model_message)
                self._check_imu_idle_locked()
                if self.mode in EXCLUSIVE_MODES:
                    raise ValueError('exit calibrate/servo_debug first')
                was_armed = self.mode in ('hold', 'policy') or bool(self.feedback and self.feedback.enabled)
            # Release torque before spending time loading the new ONNX bundle.
            if was_armed:
                self.set_mode('off')
            else:
                with self.lock:
                    self._cancel_actions_locked()
                    self._finish_roller_glide_locked('interrupted')
                    self.twist, self.head, self.mouth = [0.0] * 3, [0.0] * 4, 0.0
                    self.generation += 1
            bundle = self._load_model_bundle(profile)
            with self.lock:
                self._check_imu_idle_locked()
                if self.mode in EXCLUSIVE_MODES:
                    raise ValueError('exit calibrate/servo_debug first')
                if self.mode in ('hold', 'policy'):
                    self.set_mode('off')
                    was_armed = True
                with self.policy_lock:
                    self._install_model_bundle_locked(bundle)
                    for model in self._models():
                        model.reset_action_filter()
                self.robot_profile = profile
                self._last_policy_file = None
                self.policy_needs_reset = True
                self.generation += 1
                self.web_time = time.monotonic()
                save_robot_profile(profile, getattr(self, '_profile_path', PROFILE_PATH))
                return dict(profile_info(profile), changed=True, disarmed=was_armed, model=self.model_message)

    def _models(self):
        rg = getattr(self, 'roller_getup_policy', None)
        hs = getattr(self, 'headstand_policy', None)
        extra = tuple(m for m in (rg, hs) if m is not None and getattr(m, 'loaded', False))
        return (*self._standard_models(), self.roller_policy, *extra, *self.kick_policies.values())

    def _standard_models(self):
        return (self.walk_policy, self.getup_policy, self.pick_policy, self.roulade_policy,
                self.sitstand_policy)

    def _apply_alphas_locked(self, leg, head):
        for model in self._standard_models():
            model.set_action_alphas(leg=leg, head=head)

    def set_action_alphas(self, **values):
        with self.lock:
            with self.policy_lock:
                if self.roller_mode:
                    return self.roller_policy.set_action_alphas(**values)
                leg, head = self.walk_policy.set_action_alphas(**values)
                if self._roulade_alpha is not None:
                    self._roulade_alpha = (leg, head)
                    self._apply_alphas_locked(ROULADE_ALPHA, ROULADE_ALPHA)
                else:
                    self._apply_alphas_locked(leg, head)
                return leg, head

    def set_imu_filters(self, **values):
        with self.lock:
            return self.filter.set_imu_filters(**values)

    def set_action_scale(self, scale):
        scale = float(scale)
        if not math.isfinite(scale) or not 0 <= scale <= 2:
            raise ValueError('action scale must be within [0,2]')
        with self.lock:
            with self.policy_lock:
                models = (self.roller_policy,) if self.roller_mode else self._standard_models()
                for model in models:
                    model.action_scale = scale
        return {'scale': scale}

    def _stop_pick_locked(self):
        self.pick_active = False
        self.pick_phi = 0.0

    def _cancel_preparation_locked(self, reason='cancelled'):
        pending = self.action_preparation
        self.action_preparation = None
        if pending and pending['name'] == 'roulade':
            self._stop_roulade_locked(reason)

    def _cancel_actions_locked(self):
        self._cancel_preparation_locked()
        self._action_first_target = None
        self._stop_pick_locked()
        self._stop_roulade_locked()
        self._stop_sitstand_locked()
        self._stop_kick_locked()
        self._stop_headstand_locked()

    def _queue_action_locked(self, name, policy, now):
        if self.action_preparation:
            raise ValueError('wait for the current action to finish preparing')
        self.action_preparation = dict(name=name, policy=policy, requested_at=now,
                                       ready_at=now+ACTION_PREPARE_S, warm_passes=0)
        self.web_time = now
        self.last_error = ''

    def _advance_preparation_locked(self, now, valid):
        pending = self.action_preparation
        if not pending:
            return
        if now-pending['requested_at'] >= ACTION_PREPARE_TIMEOUT_S:
            self._cancel_preparation_locked('start_timeout')
            self.last_error = 'Action preparation timed out; action cancelled.'
            return
        if not valid or now < pending['ready_at'] or not pending['warm_passes']:
            return
        name = pending['name']
        self.action_preparation = None
        self.generation += 1
        self.policy_needs_reset = name != 'stand'
        if name == 'pick':
            self.pick_active = True
            self.pick_phi = 0.0
            self.mouth = MOUTH_MAX_DEG
        elif name == 'roulade':
            self._roulade_alpha = (self.walk_policy.action_alpha, self.walk_policy.action_alpha_head)
            with self.policy_lock:
                self._apply_alphas_locked(ROULADE_ALPHA, ROULADE_ALPHA)
            self._roulade_timing['state'] = 'pending'
        elif name == 'headstand':
            self.headstand_active = True
            self._headstand_started_at = now
            self._headstand_achieved = False
            self._headstand_achieve_s = 0.0
            self._headstand_collapse_s = 0.0
            self._headstand_lost_s = 0.0
            self._headstand_upright_s = 0.0
            self._headstand_last_exit = ''
            self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
        elif name in ('sit', 'stand'):
            if name == 'sit':
                self.mode = 'policy'
                self.arm_pending = not self.feedback.enabled
                self.head = [0.0]*4
            self.sitstand_phase = name
            self.sitstand_until = now+SITSTAND_STAND_S if name == 'stand' else 0.0
            self._stand_started_at = 0.0
            self._stand_settle_count = 0
            self._stand_timed_out = False
            self.twist = [0.0]*3
            self._action_first_target = name
        else:
            self.kick_side = name.removesuffix('_kick')
            self.kick_until = now+KICK_S
            self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
            self._action_first_target = name

    def _stop_roulade_locked(self, reason='cancelled'):
        if self.roulade_pending or self.roulade_until:
            elapsed = (time.monotonic()-self._roulade_started_at
                       if self._roulade_started_at is not None else 0.0)
            self._roulade_timing.update(state=reason, elapsed_s=elapsed)
        self.roulade_pending = False
        self._roulade_started_at = None
        self._roulade_pitch_accum = 0.0
        self._roulade_max_pitch_accum = 0.0
        self._roulade_inverted = False
        self._roulade_stand_at = None
        self._roulade_settle_count = 0
        self._roulade_last_obs_at = None
        self.roulade_until = 0.0
        saved = self._roulade_alpha
        self._roulade_alpha = None
        if saved is not None:
            with self.policy_lock:
                self._apply_alphas_locked(*saved)

    def _roulade_on(self, now):
        return self.roulade_pending or now < self.roulade_until

    def _expire_roulade_locked(self, now):
        if self.action_preparation and self.action_preparation['name'] == 'roulade':
            return False
        timeout = self.roulade_pending and now-self._roulade_requested_at >= ROULADE_START_TIMEOUT_S
        if not timeout and not (self.roulade_until and now >= self.roulade_until):
            return False
        self._stop_roulade_locked('start_timeout' if timeout else 'completed')
        if timeout:
            self.last_error = 'Roulade start timed out; action cancelled.'
        self.recovery.fall_elapsed = 0.0
        self.policy_needs_reset = True
        return True

    def _record_roulade_frame_locked(self, submitted, inference_ms, wait_ms, step_ms):
        # Start the action clock only after submitting its first actual target.
        if self.roulade_pending:
            self.roulade_pending = False
            self._roulade_started_at = submitted
            self.roulade_until = submitted + ROULADE_S
            self._roulade_timing.update(state='running',
                startup_ms=(submitted-self._roulade_requested_at)*1000)
        t_ms = (submitted-self._roulade_started_at)*1000
        interval = t_ms-self._roulade_frames[-1]['t_ms'] if self._roulade_frames else None
        self._roulade_frames.append(dict(t_ms=t_ms, inference_ms=inference_ms,
            policy_wait_ms=wait_ms, step_ms=step_ms, interval_ms=interval,
            missed_periods=max(0, round(interval/(CONTROL_PERIOD*1000))-1)
                if interval is not None else 0))

    def _roulade_timing_locked(self, now, include_frames=False):
        frames = list(self._roulade_frames)
        result = dict(self._roulade_timing)
        if self._roulade_started_at is not None:
            result['elapsed_s'] = now-self._roulade_started_at
        result.update(frames=len(frames), target_hz=1.0/CONTROL_PERIOD,
            actual_hz=(len(frames)-1)*1000/frames[-1]['t_ms']
                if len(frames)>1 and frames[-1]['t_ms']>0 else None,
            missed_periods=sum(f['missed_periods'] for f in frames))
        for name in ('inference_ms', 'policy_wait_ms', 'step_ms', 'interval_ms'):
            values = [f[name] for f in frames if f[name] is not None]
            result[name] = dict(mean=sum(values)/len(values), max=max(values)) if values else {}
        if include_frames:
            result['samples'] = [dict(f) for f in frames]
        return result

    def roulade_timing(self):
        with self.lock:
            return self._roulade_timing_locked(time.monotonic(), include_frames=True)

    def _stop_sitstand_locked(self):
        if self._action_first_target in ('sit', 'stand'):
            self._action_first_target = None
        if self.sitstand_phase != 'idle':
            self.twist = [0.0]*3
            self.policy_needs_reset = True
        self.sitstand_phase = 'idle'
        self.sitstand_until = 0.0
        self._sit_started_at = 0.0
        self._stand_started_at = 0.0
        self._stand_settle_count = 0

    def _abort_sitstand_stand_to_sit_locked(self, now):
        # Never force-handoff an unsettled/crouched robot to walk on timeout (66-72 deg leg jump flips backward).
        # Stay on sitstand_policy (no policy reset -> zero EMA jump), smoothly return to 'sit', and report failure.
        if self._action_first_target == 'stand':
            self._action_first_target = None
        self.sitstand_phase = 'sit'
        self.sitstand_until = 0.0
        self._stand_started_at = 0.0
        self._stand_settle_count = 0
        self._sit_started_at = now
        self._stand_timed_out = True
        self._stand_timeout_count = getattr(self, '_stand_timeout_count', 0) + 1
        self.twist = [0.0]*3
        self.last_error = 'stand_timeout'

    def _sit_smoothing_locked(self, now):
        started = getattr(self, '_sit_started_at', 0.0)
        if self._action_first_target == 'sit' or started <= 0.0:
            self._sit_started_at = now
            return SITSTAND_SIT_ALPHAS
        elapsed = max(0.0, now - started)
        if elapsed <= SITSTAND_SIT_CALM_START_S + 1e-6:
            return SITSTAND_SIT_ALPHAS
        filt = self.filtered
        angles = filt['angles_deg'] if filt else (self.feedback.angles if self.feedback else None)
        gyro_rad = filt['gyro_rad'] if filt else None
        angle_deg = self.recovery.angle_deg
        if angles is None or gyro_rad is None or angle_deg is None:
            return SITSTAND_SIT_ALPHAS
        lkn_idx, rkn_idx = SITSTAND_KNEE_INDICES
        knees_seated = angles[lkn_idx] > 52.0 and angles[rkn_idx] < -52.0
        calm = math.degrees(math.sqrt(sum(g * g for g in gyro_rad))) < 22.0 and angle_deg < 28.0
        if not (knees_seated and calm):
            return SITSTAND_SIT_ALPHAS
        u = min(1.0, (elapsed - SITSTAND_SIT_CALM_START_S) / SITSTAND_SIT_CALM_RAMP_S)
        la0, ha0 = SITSTAND_SIT_ALPHAS
        la1, ha1 = SITSTAND_SIT_SETTLE_ALPHAS
        return (la0 + u * (la1 - la0), ha0 + u * (ha1 - ha0))

    def _stand_smoothing_locked(self, now):
        if self._action_first_target == 'stand' or self.sitstand_until <= 0.0:
            self._stand_started_at = now
            self._stand_settle_count = 0
            return SITSTAND_STAND_ALPHAS, SITSTAND_STAND_ACTION_SCALE
        started = getattr(self, '_stand_started_at', 0.0)
        elapsed = (max(0.0, now - started) if started > 0.0
                   else max(0.0, SITSTAND_STAND_S - max(0.0, self.sitstand_until - now)))
        if elapsed <= SITSTAND_STAND_BURST_S + 1e-6:
            return SITSTAND_STAND_ALPHAS, SITSTAND_STAND_ACTION_SCALE
        u = min(1.0, (elapsed - SITSTAND_STAND_BURST_S) / SITSTAND_STAND_RAMP_S)
        la0, ha0 = SITSTAND_STAND_ALPHAS
        la1, ha1 = SITSTAND_STAND_SETTLE_ALPHAS
        alphas = (la0 + u * (la1 - la0), ha0 + u * (ha1 - ha0))
        scale = SITSTAND_STAND_ACTION_SCALE + u * (self.sitstand_policy.action_scale - SITSTAND_STAND_ACTION_SCALE)
        return alphas, scale

    def _sitstand_status_locked(self, now):
        return dict(phase=self.sitstand_phase, active=self.sitstand_phase != 'idle',
                    remaining_s=max(0.0, self.sitstand_until-now) if self.sitstand_phase == 'stand' else 0.0,
                    stand_seconds=SITSTAND_STAND_S, model=self.sitstand_policy.file,
                    sit_action_alpha=SITSTAND_SIT_ALPHAS[0],
                    sit_action_alpha_head=SITSTAND_SIT_ALPHAS[1],
                    sit_settle_action_alpha=SITSTAND_SIT_SETTLE_ALPHAS[0],
                    sit_settle_action_alpha_head=SITSTAND_SIT_SETTLE_ALPHAS[1],
                    stand_action_alpha=SITSTAND_STAND_ALPHAS[0],
                    stand_action_alpha_head=SITSTAND_STAND_ALPHAS[1],
                    stand_settle_action_alpha=SITSTAND_STAND_SETTLE_ALPHAS[0],
                    stand_settle_action_alpha_head=SITSTAND_STAND_SETTLE_ALPHAS[1],
                    stand_action_scale=SITSTAND_STAND_ACTION_SCALE,
                    action_scale=self.sitstand_policy.action_scale,
                    stand_timed_out=bool(getattr(self, '_stand_timed_out', False)),
                    stand_timeout_count=int(getattr(self, '_stand_timeout_count', 0)))

    def _stop_kick_locked(self):
        if self._action_first_target in ('left_kick', 'right_kick'):
            self._action_first_target = None
        if self.kick_until:
            self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
            self.policy_needs_reset = True
        self.kick_until = 0.0
        self.kick_side = None

    def _kick_status_locked(self, now, side):
        remain = max(0.0, self.kick_until-now) if self.kick_side == side else 0.0
        model = self.kick_policies[side]
        return dict(active=remain > 0, side=side, remaining_s=remain, seconds=KICK_S,
                    model=model.file, action_scale=model.action_scale,
                    action_alpha=model.action_alpha, action_alpha_head=model.action_alpha_head)

    def start_kick(self, side):
        if side not in self.kick_policies:
            raise ValueError('kick side must be left or right')
        with self.lock:
            self._require_motion_available()
            self._check_imu_idle_locked()
            now = time.monotonic()
            if self.mode not in ('shadow', 'policy'):
                raise ValueError('kick requires shadow/policy mode')
            fb = self._require_feedback(0)
            if now-self.rx_time + elapsed_us(fb.sample_us, fb.imu_us)/1e6 > IMU_STALE_S:
                raise ValueError('IMU feedback is stale')
            if (self.recovery.phase != 'walk' or self.pick_active
                    or self._roulade_on(now) or self.sitstand_phase != 'idle'
                    or self.kick_until or self.headstand_active):
                raise ValueError('kick only while walking upright with no other action')
            self._queue_action_locked(side+'_kick', self.kick_policies[side], now)
            return dict(self._kick_status_locked(now, side), preparing=True)

    def set_sitstand(self, action):
        if action not in ('sit', 'stand'):
            raise ValueError('sitstand action must be sit or stand')
        with self.lock:
            self._require_motion_available()
            self._check_imu_idle_locked()
            now = time.monotonic()
            if self.kick_until:
                raise ValueError('wait for kick to finish before sit/stand')
            if self.headstand_active:
                raise ValueError('exit headstand first')
            if self.mode in EXCLUSIVE_MODES:
                raise ValueError('exit calibrate/servo_debug before sit/stand')
            fb = self._require_feedback(0)
            if now-self.rx_time + elapsed_us(fb.sample_us, fb.imu_us)/1e6 > IMU_STALE_S:
                raise ValueError('IMU feedback is stale')
            if self.recovery.phase != 'walk':
                raise ValueError('wait for get-up recovery before sit/stand')
            if action == 'sit':
                if self.sitstand_phase != 'idle':
                    raise ValueError('sit/stand is already active')
                if self.pick_active or self._roulade_on(now):
                    raise ValueError('wait for pick/roulade to finish before sitting')
            else:
                if self.sitstand_phase != 'sit':
                    raise ValueError('stand is only available after sit')
            self._queue_action_locked(action, self.sitstand_policy, now)
            return dict(self._sitstand_status_locked(now), preparing=True)

    def start_pick(self):
        with self.lock:
            self._require_motion_available()
            self._check_imu_idle_locked()
            if self.kick_until:
                raise ValueError('wait for kick to finish before pick')
            if self.headstand_active:
                raise ValueError('exit headstand first')
            if self.sitstand_phase != 'idle':
                raise ValueError('stand up before starting pick')
            if self.mode not in ('shadow', 'policy'):
                raise ValueError('pick requires shadow/policy mode')
            if self.recovery.phase != 'walk' or self.pick_active or self._roulade_on(time.monotonic()):
                raise ValueError('pick only while walking upright')
            self._require_feedback(0)
            self._queue_action_locked('pick', self.pick_policy, time.monotonic())
        return {'ok': True, 'preparing': True, 'phi': 0.0, 'model': self.pick_policy.file}

    def start_roulade(self):
        with self.lock:
            self._require_motion_available()
            self._check_imu_idle_locked()
            now = time.monotonic()
            if self.kick_until:
                raise ValueError('wait for kick to finish before roulade')
            if self.headstand_active:
                raise ValueError('exit headstand first')
            if self.sitstand_phase != 'idle':
                raise ValueError('stand up before starting roulade')
            if self.mode not in ('shadow', 'policy'):
                raise ValueError('roulade requires shadow/policy mode')
            if self.recovery.phase != 'walk' or self.pick_active:
                raise ValueError('roulade only while walking')
            if self._roulade_on(now):
                raise ValueError('wait for roulade to finish')
            self._require_feedback(0)
            if not self.filtered or not self.filtered['imu_fusion_ready']:
                raise ValueError('wait for IMU feedback before roulade')
            self._queue_action_locked('roulade', self.roulade_policy, now)
            self.roulade_pending = True
            self.roulade_until = 0.0
            self._roulade_requested_at = now
            self._roulade_started_at = None
            self._roulade_pitch_accum = 0.0
            self._roulade_inverted = False
            self._roulade_settle_count = 0
            self._roulade_last_obs_at = None
            self._roulade_frames.clear()
            self._roulade_timing = dict(state='preparing', startup_ms=None, elapsed_s=0.0)
        return {'ok': True, 'preparing': True, 'model': self.roulade_policy.file, 'seconds': ROULADE_S}

    def _stop_headstand_locked(self, reason=''):
        if self.headstand_active:
            self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
            self.policy_needs_reset = True
            self.recovery.fall_elapsed = 0.0
            if reason:
                self._headstand_last_exit = reason
        self.headstand_active = False
        self._headstand_started_at = 0.0
        self._headstand_achieved = False
        self._headstand_achieve_s = 0.0
        self._headstand_collapse_s = 0.0
        self._headstand_lost_s = 0.0
        self._headstand_upright_s = 0.0

    @staticmethod
    def _gravity_angles(grav):
        if grav is None or len(grav) < 3:
            return None
        gx, gy, gz = float(grav[0]), float(grav[1]), float(grav[2])
        norm = math.sqrt(gx * gx + gy * gy + gz * gz)
        if not math.isfinite(norm) or norm < 1e-6:
            return None
        gx, gy, gz = gx / norm, gy / norm, gz / norm
        angle_deg = math.degrees(math.acos(max(-1.0, min(1.0, -gz))))
        pitch_deg = math.degrees(math.atan2(gx, -gz))
        roll_deg = math.degrees(math.atan2(-gy, -gz))
        return gx, gy, gz, angle_deg, pitch_deg, roll_deg

    def _enter_getup_from_headstand_locked(self, angle_deg, pitch_deg, roll_deg, reason, fb, mode, now):
        self.recovery.angle_deg = angle_deg
        self.recovery.pitch_deg = pitch_deg
        self.recovery.roll_deg = roll_deg
        self.recovery.phase = 'getup'
        self.recovery.stand_elapsed = 0.0
        self.recovery.fall_elapsed = 0.0
        self.recovery.transitions += 1
        self._getup_handoff_wait_s = 0.0
        self.policy_needs_reset = True
        self._record_fall_blackbox_locked(f'headstand_{reason}', fb, mode, now)

    def _update_headstand_guard_locked(self, now, filt, valid, fb, mode):
        """Monitor headstand attempt; on tumble/fall/timeout exit headstand and hand off cleanly to getup."""
        if not valid or not filt:
            return None
        parsed = self._gravity_angles(filt.get('grav'))
        if parsed is None:
            return None
        gx, gy, gz, angle_deg, pitch_deg, roll_deg = parsed
        elapsed = max(0.0, now - self._headstand_started_at)

        in_hs = (
            gz >= HEADSTAND_ACHIEVE_GZ
            and gx >= HEADSTAND_ACHIEVE_GX
            and abs(gy) <= HEADSTAND_ACHIEVE_MAX_GY
        )
        if in_hs:
            self._headstand_achieve_s += CONTROL_PERIOD
            if self._headstand_achieve_s >= HEADSTAND_ACHIEVE_CONFIRM_S - 1e-6:
                self._headstand_achieved = True
            self._headstand_collapse_s = 0.0
            self._headstand_lost_s = 0.0
            self._headstand_upright_s = 0.0
            return None
        if not self._headstand_achieved:
            self._headstand_achieve_s = 0.0

        hard_collapse = (
            abs(gy) > HEADSTAND_COLLAPSE_GY
            or gx < HEADSTAND_COLLAPSE_BACK_GX
            or (gx < HEADSTAND_OVERFLIP_GX and gz > HEADSTAND_OVERFLIP_GZ)
        )
        if hard_collapse:
            self._headstand_collapse_s += CONTROL_PERIOD
        else:
            self._headstand_collapse_s = 0.0

        if self._headstand_achieved:
            if gz < HEADSTAND_UPRIGHT_RETURN_GZ and abs(gy) < 0.25:
                self._headstand_upright_s += CONTROL_PERIOD
            else:
                self._headstand_upright_s = 0.0
            if gz < HEADSTAND_LOST_GZ or abs(gy) > 0.45 or gx < -0.15:
                self._headstand_lost_s += CONTROL_PERIOD
            else:
                self._headstand_lost_s = 0.0

        reason = None
        if self._headstand_collapse_s >= HEADSTAND_COLLAPSE_CONFIRM_S - 1e-6:
            reason = 'collapse'
        elif self._headstand_achieved and self._headstand_upright_s >= HEADSTAND_UPRIGHT_RETURN_S - 1e-6:
            reason = 'returned_upright'
        elif self._headstand_achieved and self._headstand_lost_s >= HEADSTAND_LOST_TIMEOUT_S - 1e-6:
            reason = 'fall_lost'
        elif not self._headstand_achieved and elapsed >= HEADSTAND_LAUNCH_TIMEOUT_S - 1e-6:
            reason = 'launch_timeout'
        if reason is None:
            return None

        self._stop_headstand_locked(reason=reason)
        self.generation += 1
        needs_getup = (
            reason != 'returned_upright'
            and (
                abs(pitch_deg) > Recovery.FALL_DEG
                or abs(roll_deg) > Recovery.FALL_ROLL_DEG
                or angle_deg >= SEVERE_FALL_DEG
            )
        )
        if needs_getup:
            self._enter_getup_from_headstand_locked(angle_deg, pitch_deg, roll_deg, reason, fb, mode, now)
            if self.battery_phase == 'warning':
                self._battery_step_locked(now)
                return 'battery_return'
        return reason

    def _headstand_status_locked(self, now):
        pol = getattr(self, 'headstand_policy', None)
        loaded = bool(pol and pol.loaded)
        return dict(
            active=self.headstand_active,
            loaded=loaded,
            achieved=self._headstand_achieved if self.headstand_active else False,
            last_exit=self._headstand_last_exit,
            elapsed_s=max(0.0, now - self._headstand_started_at) if self.headstand_active else 0.0,
            model=pol.file if loaded else '',
            action_scale=pol.action_scale if loaded else 1.0,
            action_alpha=pol.action_alpha if loaded else 0.0,
            action_alpha_head=pol.action_alpha_head if loaded else 0.0,
        )

    def start_headstand(self):
        with self.lock:
            self._require_motion_available()
            self._check_imu_idle_locked()
            now = time.monotonic()
            pol = getattr(self, 'headstand_policy', None)
            # BD may have a fallback Duck policy loaded. It cannot start this action.
            if getattr(self, 'robot_profile', DEFAULT_PROFILE) != 'duck' or not pol or not pol.loaded:
                raise ValueError('headstand model not loaded for this robot profile')
            if self.roller_mode:
                raise ValueError('exit skating mode before headstand')
            if self.kick_until:
                raise ValueError('wait for kick to finish before headstand')
            if self.sitstand_phase != 'idle':
                raise ValueError('stand up before starting headstand')
            if self.mode not in ('shadow', 'policy'):
                raise ValueError('headstand requires shadow/policy mode')
            if self.recovery.phase != 'walk' or self.pick_active or self._roulade_on(now) or self.headstand_active:
                raise ValueError('headstand only while walking upright')
            self._require_feedback(0)
            if not self.filtered or not self.filtered['imu_fusion_ready']:
                raise ValueError('wait for IMU feedback before headstand')
            self._queue_action_locked('headstand', pol, now)
            return dict(self._headstand_status_locked(now), preparing=True)

    def stop_headstand(self):
        with self.lock:
            now = time.monotonic()
            if self.action_preparation and self.action_preparation['name'] == 'headstand':
                self._cancel_preparation_locked('cancelled')
            if self.headstand_active:
                self._stop_headstand_locked(reason='manual_stop')
                self.generation += 1
                # If stopped while inverted/fallen, hand off straight to getup (zero upside-down walk frames!).
                if self.mode in ('shadow', 'policy') and self.recovery.phase == 'walk':
                    parsed = self._gravity_angles(self.filtered.get('grav') if self.filtered else None)
                    if parsed is not None:
                        _, _, _, angle_deg, pitch_deg, roll_deg = parsed
                        if (abs(pitch_deg) > Recovery.FALL_DEG
                                or abs(roll_deg) > Recovery.FALL_ROLL_DEG
                                or angle_deg >= SEVERE_FALL_DEG):
                            self._enter_getup_from_headstand_locked(
                                angle_deg, pitch_deg, roll_deg, 'manual_stop',
                                self.feedback, self.mode, now,
                            )
            self.web_time = now
            return self._headstand_status_locked(now)

    def set_headstand(self, action='toggle'):
        if action not in ('start', 'stop', 'toggle'):
            raise ValueError('headstand action must be start, stop or toggle')
        with self.lock:
            if action == 'toggle':
                preparing_hs = bool(self.action_preparation and self.action_preparation['name'] == 'headstand')
                action = 'stop' if (self.headstand_active or preparing_hs) else 'start'
            return self.start_headstand() if action == 'start' else self.stop_headstand()

    def command(self, twist=None, head=None, mouth=None, source='web', roller_release=False):
        def values(seq, limits):
            if len(seq)!=len(limits): raise ValueError('wrong command dimension')
            seq = [float(v) for v in seq]
            if any(not math.isfinite(v) or abs(v)>limit for v,limit in zip(seq,limits)):
                raise ValueError('command exceeds bounds')
            return seq
        t = values(twist, [.4,.3,1.0]) if twist is not None else None
        if type(roller_release) is not bool or (roller_release and (
                t != [0.] * 3 or source not in ('web', 'cockpit', 'gamepad'))):
            raise ValueError('Roller release requires a neutral manual drive command.')
        h = values(head, [1.0]*4) if head is not None else None
        m = None
        if mouth is not None:
            m = float(mouth)
            if not math.isfinite(m) or not MOUTH_MIN_DEG <= m <= MOUTH_MAX_DEG:
                raise ValueError('command exceeds bounds')
        with self.lock:
            if self.battery_phase != 'normal':
                return {'ok': True, 'ignored': 'low battery protection'}
            if t is not None and source == self.input_source and source in ('web', 'gamepad'):
                if not any(t):
                    self._motion_needs_neutral.discard(source)
                elif self.fault_hold or self.bridge_recovery:
                    self._motion_needs_neutral.add(source)
                elif source in self._motion_needs_neutral:
                    return {'ok': True, 'ignored': 'Release controls before resuming motion.'}
            if self.bridge_recovery:
                return {'ok': True, 'ignored': BRIDGE_RECOVERY_REASON}
            if self.fault_hold:
                return {'ok': True, 'ignored': FEEDBACK_HOLD_REASON}
            if source != self.input_source:
                return {'ok': True, 'ignored': 'inactive input source'}
            if self._imu_job['active']:
                self.web_time = time.monotonic()
                return {'ok': True, 'ignored': 'imu_calibration'}
            if self.mode in EXCLUSIVE_MODES:
                raise ValueError('motion commands disabled in calibrate/servo_debug')
            if t is not None and not self.roller_mode and not -.2 <= t[0] <= .2:
                raise ValueError('walking vx must be between -0.2 and 0.2')
            if t is not None and self.roller_mode and abs(t[2]) > ROLLER_YAW_LIMIT:
                raise ValueError(f'roller wz must be between {-ROLLER_YAW_LIMIT} and {ROLLER_YAW_LIMIT}')
            if t is not None and not self.pick_active and self.sitstand_phase == 'idle' and not self.kick_until and not self.headstand_active:
                self._roller_command_locked(t, roller_release, source, time.monotonic())
                self.heading.command(self._heading_motion_locked(time.monotonic()), self.twist)
            if h is not None and not self.pick_active and not self.kick_until and not self.headstand_active: self.head = h
            if m is not None and not self.pick_active and not self.kick_until and not self.headstand_active: self.mouth = m
            self.web_time = time.monotonic()
            if roller_release or self._roller_pose:
                return {'ok': True, 'roller_gliding': bool(self._roller_pose and self._roller_pose.phase != 'holding')}
        return {'ok': True}

    def cal_heartbeat(self):
        with self.lock:
            if self.mode != 'calibrate':
                raise ValueError('not in calibrate mode')
            self.web_time = time.monotonic()
        return {'ok': True}

    def cal_center(self, index):
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < 15:
            raise ValueError('joint index out of range')
        with self.cal_op_lock:
            with self.lock:
                self._require_battery()
                self._check_imu_idle_locked()
                if self.mode != 'calibrate':
                    raise ValueError('not in calibrate mode')
                if not self.feedback or time.monotonic()-self.rx_time > .15:
                    raise ValueError('MCU feedback is stale')
                generation = self.generation
                self.cal_seq = (self.cal_seq + 1) & 0xffffffff
                seq = self.cal_seq
                self.web_time = time.monotonic()
                self.cal_reply = None
                self.cal_reply_event.clear()
                self.cal_expected_index = (seq, index)
            try:
                self.bridge.notify('duck_cal', encode_cal(CAL_CENTER_ONE, index=index, seq=seq))
                if not self.cal_reply_event.wait(.75):
                    raise ValueError('centering acknowledgement timeout')
                with self.lock:
                    if self.mode != 'calibrate' or self.generation != generation:
                        raise ValueError('calibration session changed')
                    if not self.cal_reply or not self.cal_reply['ok']:
                        raise ValueError(f'No servo replied at ID {MOTOR_IDS[index]}; centering was not started')
                    self.web_time = time.monotonic()
                return {'ok': True, 'index': index, 'id': MOTOR_IDS[index], 'hold_pos': CAL_HOLD_POS}
            finally:
                with self.lock:
                    self.cal_expected_index = None

    def cal_sitting(self, positions):
        with self.cal_op_lock:
            with self.lock:
                self._require_battery()
                self._check_imu_idle_locked()
                if self.mode != 'calibrate':
                    raise ValueError('not in calibrate mode')
                generation = self.generation
                positions = tuple(positions)
                encode_cal_positions(positions, 0)  # Validate before resetting any centers.
                stages = (
                    ('2048', lambda seq: encode_cal(CAL_CENTER_ALL, seq=seq)),
                    ('target positions', lambda seq: encode_cal_positions(positions, seq)),
                )
                self.web_time = time.monotonic()
                self.sitting_calibration_retry = 0
                # Reserve the calibration bus throughout the operation, including retry waits.
                self.cal_expected_index = ((self.cal_seq + 1) & 0xffffffff, CAL_ALL_JOINTS)
            try:
                retries = 0
                for stage, encode in stages:
                    while True:
                        failure = self._try_sitting_calibration_stage(generation, stage, encode)
                        if failure is None:
                            break
                        if retries == SITTING_CALIBRATION_RETRIES:
                            message = f'Sitting calibration failed after {retries} retries. {failure}'
                            print(f'[calibration] {message}', flush=True)
                            raise ValueError(message)
                        retries += 1
                        with self.lock:
                            self.sitting_calibration_retry = retries
                        print(f'[calibration] {stage}: {failure} Retrying ({retries}/{SITTING_CALIBRATION_RETRIES}).',
                              flush=True)
                        time.sleep(SITTING_CALIBRATION_RETRY_DELAY_S)
                return {'ok': True, 'positions': list(positions)}
            finally:
                with self.lock:
                    self.sitting_calibration_retry = None
                    self.cal_expected_index = None

    def _try_sitting_calibration_stage(self, generation, stage, encode):
        with self.lock:
            self._require_battery()
            self._check_imu_idle_locked()
            if self.mode != 'calibrate' or self.generation != generation:
                raise ValueError('calibration session changed')
            fb = self.feedback
            if not fb or time.monotonic() - self.rx_time > .15:
                return 'MCU feedback is stale.'
            if fb.enabled or any(self.cal_done):
                raise ValueError('Unload all joints before sitting calibration.')
            if not fb.calibrating:
                return 'STM32 has not entered calibration mode.'
            online_mask = (fb.mask | fb.invalid_position_mask) if stage == '2048' else fb.mask
            if online_mask != ALL_MASK:
                return 'All 15 servos must be online for sitting calibration.'
            self.cal_seq = (self.cal_seq + 1) & 0xffffffff
            self.cal_reply = None
            self.cal_reply_event.clear()
            self.cal_expected_index = (self.cal_seq, CAL_ALL_JOINTS)
            try:
                self.bridge.notify('duck_cal', encode(self.cal_seq))
            except OSError as error:
                return f'Could not send calibration to STM32: {error}'
        self.cal_reply_event.wait(SITTING_CALIBRATION_ACK_TIMEOUT_S)
        with self.lock:
            self._require_battery()
            if self.mode != 'calibrate' or self.generation != generation:
                raise ValueError('calibration session changed')
            if self.cal_reply is None:
                return f'Sitting calibration timed out at {stage}.'
            if not self.cal_reply['ok']:
                return f'Sitting calibration failed at {stage}.'
        return None

    def _require_servo_debug(self):
        if self.mode != 'servo_debug':
            raise ValueError('not in servo_debug mode')
        self.web_time = time.monotonic()

    def servo_op(self, action, target_id=None, new_id=None, kp=5, kd=20, *, protection_enabled=True, current_a=1.0):
        with self.servo_op_lock:
            if action != 'set_id':
                return self._servo_op(action, target_id, new_id, kp, kd,
                                      protection_enabled=protection_enabled, current_a=current_a)
            target_id, new_id = int(target_id), int(new_id)
            if not 0 <= target_id <= 253 or not 0 <= new_id <= 253:
                raise ValueError('ID must be between 0 and 253')
            if not self._servo_op('ping', target_id)['ok']:
                raise ValueError(f'No servo replied at ID {target_id}; ID was not changed')
            if target_id == new_id:
                reply = dict(ok=True, op=SERVO_SET_ID, target_id=target_id)
            else:
                if self._servo_op('ping', new_id)['ok']:
                    raise ValueError(f'ID {new_id} is already in use; choose another ID')
                reply = self._servo_op(action, target_id, new_id, kp, kd)
                time.sleep(0.05)
                if not self._servo_op('ping', new_id)['ok']:
                    raise ValueError(f'ID write sent, but ID {new_id} did not reply. Scan again')
                if self._servo_op('ping', target_id)['ok']:
                    raise ValueError('Both old and new IDs replied. Connect only one servo and scan again')
            try:
                self._servo_op('reset_mid', new_id)
            except ValueError as exc:
                raise ValueError(f'ID {new_id} is set. Scan again and retry with this ID.') from exc
            try:
                with self.lock:
                    self._require_servo_debug()
                op = SERVO_INIT_ID_PROTECTION
                protection = self._exchange_servo(op, new_id, encode_servo(op, new_id, kp=0, kd=0))
                if not (protection['voltage_protection'] and protection['overcurrent_protection']
                        and protection['current_raw'] == round(2.0 / PROTECTION_CURRENT_UNIT_A)):
                    raise ValueError('unexpected protection readback')
            except (OSError, ValueError) as exc:
                raise ValueError(f'ID {new_id} is set and the midpoint command was sent. '
                                 'Protection settings were not confirmed. Keep the servo at its midpoint '
                                 'and retry using the same ID.') from exc
            try:
                kp, kd = RECOMMENDED_GAINS
                # The write acknowledgement checks both the EEPROM and runtime registers.
                gains = self._servo_op('set_gains', new_id, kp=kp, kd=kd)
                if (gains['kp'], gains['kd']) != (kp, kd):
                    raise ValueError('unexpected gain readback')
            except (OSError, ValueError) as exc:
                raise ValueError(f'ID {new_id} is set. Protection verified, but KP/KD were not confirmed. '
                                 'Scan for the new ID and check its gains.') from exc
            return dict(reply, new_id=new_id, protection=protection, gains=gains)

    def _servo_op(self, action, target_id, new_id=None, kp=5, kd=20, *, protection_enabled=True, current_a=1.0):
        if action in ('set_protection', 'set_protection_current'):
            if target_id is not None and target_id != BROADCAST_ID:
                raise ValueError('protection applies to all servos; target must be broadcast')
            target_id = BROADCAST_ID
        else:
            target_id = int(target_id)
        with self.lock:
            self._require_servo_debug()
            if action == 'unlock':
                op, payload = SERVO_UNLOCK, encode_servo(SERVO_UNLOCK, target_id)
            elif action == 'set_id':
                new_id = int(new_id)
                if not 0 <= new_id <= 253:
                    raise ValueError('invalid new id')
                op, payload = SERVO_SET_ID, encode_servo(SERVO_SET_ID, target_id, new_id=new_id)
            elif action == 'reset_mid':
                op, payload = SERVO_RESET_MID, encode_servo(SERVO_RESET_MID, target_id)
            elif action == 'set_gains':
                kp, kd = int(kp), int(kd)
                if not 0 <= kp <= 255 or not 0 <= kd <= 255:
                    raise ValueError('kp/kd out of range')
                op = SERVO_SET_PERM_KP_KD
                payload = encode_servo(SERVO_SET_PERM_KP_KD, target_id, kp=kp, kd=kd)
            elif action == 'set_protection':
                op = SERVO_SET_PROTECTION
                payload = encode_servo_protection(protection_enabled)
            elif action == 'set_protection_current':
                op = SERVO_SET_PROTECTION_CURRENT
                payload = encode_servo_protection_current(current_a)
            elif action == 'read':
                op, payload = SERVO_READ, encode_servo(SERVO_READ, target_id)
            elif action == 'ping':
                op, payload = SERVO_PING, encode_servo(SERVO_PING, target_id)
            elif action == 'torque_off':
                op, payload = SERVO_ENTER, encode_servo(SERVO_ENTER, target_id)
            else:
                raise ValueError('unknown servo action')
        return self._exchange_servo(op, target_id, payload)

    def servo_test(self, action, target_id, session=None, offset_deg=0):
        ops = {'start': SERVO_TEST_START, 'move': SERVO_TEST_MOVE, 'stop': SERVO_TEST_STOP}
        if action not in ops or type(target_id) is not int or target_id not in MOTOR_IDS:
            raise ValueError('Select one of Duck’s 15 servo IDs for the test.')
        op = ops[action]
        if op == SERVO_TEST_START:
            session = secrets.randbelow(65535) + 1
        payload = encode_servo_test(op, target_id, session, offset_deg)
        if op == SERVO_TEST_STOP:
            with self.lock:
                # Free the exchange slot even if the in-flight angle update lost its reply.
                if self.servo_expected_reply == (SERVO_TEST_MOVE, target_id, session):
                    self.servo_expected_reply = None
                    self.servo_reply_event.set()
        with self.servo_op_lock:
            with self.lock:
                if op != SERVO_TEST_STOP:
                    self._require_battery()
                    fb = self.feedback
                    now = time.monotonic()
                    if (self.mode != 'servo_debug' or not fb or not fb.servo_debugging
                            or fb.enabled or now - self.rx_time >= .15):
                        raise ValueError('Servo setup is not ready for the position test.')
                    # START reads the encoder on the MCU before enabling torque.
                    # Only legacy MOVE sessions need the Linux feedback-mask check.
                    if (op == SERVO_TEST_MOVE and self.guarded_servo_test != (target_id, session)
                            and not fb.mask & (1 << MOTOR_IDS.index(target_id))):
                        raise ValueError(f'No servo replied at ID {target_id}.')
                    self.web_time = now
            try:
                reply = self._exchange_servo(op, target_id, payload, session=session)
            except ValueError as error:
                with self.lock:
                    failed = self.servo_reply
                if op == SERVO_TEST_MOVE and failed and not failed['ok'] and failed['session'] == session:
                    if seconds := failed.get('idle_timeout_s'):
                        raise ValueError(f'Servo unloaded after {seconds} seconds without an angle change.') from error
                    if limit := failed.get('feedback_limit'):
                        raise ValueError(f'Servo ID {target_id} missed more than {limit} consecutive feedback frames.') from error
                raise
            if reply['session'] != session:
                raise ValueError('Unexpected servo test reply.')
            if op == SERVO_TEST_START:
                self.guarded_servo_test = (target_id, session) if reply.get('feedback_limit') else None
            elif op == SERVO_TEST_STOP and self.guarded_servo_test == (target_id, session):
                self.guarded_servo_test = None
            return reply

    def _exchange_servo(self, op, target_id, payload, session=None):
        with self.lock:
            self.servo_reply_event.clear()
            self.servo_reply = None
            self.servo_expected_reply = (op, target_id) if session is None else (op, target_id, session)
        try:
            self.bridge.notify('duck_servo', payload)
            return self._wait_servo_reply(op, target_id=target_id)
        finally:
            with self.lock:
                self.servo_expected_reply = None

    def _wait_servo_reply(self, op, timeout=0.5, target_id=None):
        if not self.servo_reply_event.wait(timeout):
            raise ValueError('servo reply timeout')
        with self.lock:
            if op == SERVO_TEST_MOVE and self.servo_expected_reply is None:
                raise ValueError('Servo test angle update cancelled.')
            reply = self.servo_reply
        if not reply or reply['op'] != op:
            raise ValueError('unexpected servo reply')
        if target_id is not None and reply['target_id'] != target_id:
            raise ValueError('unexpected servo reply ID')
        if op == SERVO_TEST_STOP and not reply.get('torque_off'):
            raise ValueError('STM32 did not confirm that torque is off.')
        if not reply['ok'] and op != SERVO_PING:
            raise ValueError('servo operation failed')
        return reply

    def _pause_for_feedback_locked(self, age, *, command_stalled=False):
        if self.fault_hold:
            return
        self._finish_roller_glide_locked('interrupted')
        self.fault_hold = True
        self.generation += 1  # Drop an ONNX result computed before the pause.
        self.arm_pending = False
        self.last_error = BRIDGE_RECOVERY_REASON if command_stalled else FEEDBACK_HOLD_REASON
        if self.input_source in ('web', 'gamepad') and any(self.twist):
            self._motion_needs_neutral.add(self.input_source)
        self.twist = [0.0]*3
        if self.sitstand_phase == 'sit':
            self._cancel_preparation_locked()  # Keep the seated posture.
        else:
            self._cancel_actions_locked()
        self.heading.reset()
        lane = 'command echo' if command_stalled else 'state feedback'
        print(f'[motion] Holding last targets: STM32 {lane} age={age*1000:.0f} ms', flush=True)

    def _command_stalled_locked(self, now, seconds):
        fb = self.feedback
        return bool(fb and now - self.rx_time < FEEDBACK_HOLD_S
                    and self.mode not in EXCLUSIVE_MODES and not (fb.calibrating or fb.servo_debugging)
                    and self._command_tx_at is not None and now - self._command_tx_at < FEEDBACK_HOLD_S
                    and now - self._command_tx_since >= seconds
                    and fb.command_age_us >= seconds * 1e6)

    def _begin_bridge_recovery_locked(self, fault, now):
        if self.bridge_recovery != fault:
            self.bridge_recovery = fault
            self._bridge_confirmation_seq = None
        if self.mode in ('hold', 'policy'):
            if fault == 'command':
                self._pause_for_feedback_locked(self.feedback.command_age_us / 1e6, command_stalled=True)
            else:
                self._pause_for_feedback_locked(now - self.rx_time)

    def bridge_stall(self):
        """Called by the watchdog. An advancing MCU state can still have a stale command echo."""
        with self.lock:
            now = time.monotonic()
            last_feedback = self.rx_time if self.feedback else self.started
            if now - last_feedback >= BRIDGE_STALL_S:
                self._begin_bridge_recovery_locked('feedback', now)
                return 'feedback'
            if self._command_stalled_locked(now, BRIDGE_STALL_S):
                if self.bridge_recovery is None:
                    self._begin_bridge_recovery_locked('command', now)
                return 'command'
            return None

    def _send_motion_locked(self, fb, command_mode, target):
        self.seq = (self.seq+1)&0xffffffff
        self.bridge.notify('duck_command', encode_command(self.seq, fb.sample_us, command_mode, target))
        self.sent += 1
        now = time.monotonic()
        if self._command_tx_at is None or now - self._command_tx_at >= FEEDBACK_HOLD_S:
            self._command_tx_since = now
        self._command_tx_at = now

    def _confirm_bridge_recovery_locked(self, fb, mode):
        if mode not in EXCLUSIVE_MODES and not (fb.calibrating or fb.servo_debugging):
            first = self._bridge_confirmation_seq
            if (first is None or fb.command_age_us >= FEEDBACK_HOLD_S * 1e6
                    or elapsed_us(fb.command_seq, first) > elapsed_us(self.seq, first)):
                # Verify command acceptance using the MCU's retained target.
                # This packet cannot enable torque or continue a queued action.
                hold = mode in ('hold', 'policy') and fb.enabled
                self._send_motion_locked(fb, HOLD if hold else DISARM, fb.targets)
                if first is None:
                    self._bridge_confirmation_seq = self.seq
                return False
        # The MCU ignores normal command sequences during calibration and setup.
        self.bridge_recovery = None
        self._bridge_confirmation_seq = None
        print('[bridge-recovery] Motion Bridge recovered', flush=True)
        return True

    def _log_stall_locked(self, event, now, reason):
        fb = self.feedback
        if fb is not None and self.servo_feedback_log:
            self.servo_feedback_log.record(event, fb, self.mode, now,
                self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                servo_ids=[MOTOR_IDS[i] for i in self.stall.indices],
                alarm_ids=[MOTOR_IDS[i] for i, code in enumerate(fb.servo_errors or ()) if code],
                sustained_alarm_ids=[MOTOR_IDS[i] for i in self.stall.persistent_alarms],
                default_error_deg={MOTOR_IDS[i]: round(abs(goal - fb.angles[i]), 2)
                    for i, goal in enumerate(self.stall.home) if fb.mask & (1 << i)},
                outside_default_ids=[MOTOR_IDS[i] for i, goal in enumerate(self.stall.home)
                    if fb.mask & (1 << i) and abs(goal - fb.angles[i]) > 5.],
                elapsed_ms=round((now - self.stall.started) * 1000) if self.stall.started is not None else 0,
                policy=self._last_policy_file, recovery_phase=self.recovery.phase,
                gravity=[float(v) for v in self.filtered['grav']] if self.filtered else None, reason=reason)

    def _reset_recovery_locked(self, *, enter_getup_if_fallen=False):
        self.recovery.reset()
        self._getup_handoff_wait_s = 0.0
        if not enter_getup_if_fallen:
            return
        filt = self.filtered
        grav = filt.get('grav') if filt else None
        if grav is None or len(grav) < 3:
            return
        gx, gy, gz = float(grav[0]), float(grav[1]), float(grav[2])
        norm = math.sqrt(gx * gx + gy * gy + gz * gz)
        if not math.isfinite(norm) or norm < 1e-6:
            return
        pitch_deg = math.degrees(math.atan2(gx, -gz))
        roll_deg = math.degrees(math.atan2(-gy, -gz))
        if abs(pitch_deg) > Recovery.FALL_DEG or abs(roll_deg) > Recovery.FALL_ROLL_DEG:
            self.recovery.phase = 'getup'
            self.recovery.fall_elapsed = Recovery.FALL_SECONDS
            self.recovery.stand_elapsed = 0.0
            self.recovery.pitch_deg = pitch_deg
            self.recovery.roll_deg = roll_deg
            self.recovery.angle_deg = math.degrees(math.acos(max(-1.0, min(1.0, -gz / norm))))

    def _active_getup_policy_locked(self):
        rg = getattr(self, 'roller_getup_policy', None)
        if self.roller_mode and rg is not None and rg.loaded:
            return rg
        return self.getup_policy

    def _reset_getup_stall_locked(self):
        self._getup_stall_s = [0.0] * len(POLICY_INDEX)
        self._getup_relief_until = [0.0] * len(POLICY_INDEX)
        self._getup_stall_last_t = None

    def _apply_getup_stall_relief_locked(self, fb, filt, now, target, selected):
        dt = (CONTROL_PERIOD if self._getup_stall_last_t is None
              else min(0.05, max(0.0, now - self._getup_stall_last_t)))
        self._getup_stall_last_t = now
        vels = filt['vels_deg'] if (filt and filt.get('vels_deg') is not None) else fb.velocities
        sync_filt = []
        for j, motor_idx in enumerate(POLICY_INDEX):
            act_deg = float(fb.angles[motor_idx])
            if now < self._getup_relief_until[j]:
                target[motor_idx] = act_deg
                sync_filt.append((j, act_deg))
                continue
            if self._getup_relief_until[j] > 0.0:
                self._getup_relief_until[j] = 0.0
                self._getup_stall_s[j] = 0.0
            if not (fb.mask & (1 << motor_idx)):
                continue
            orig_tgt = float(target[motor_idx])
            signed_err = orig_tgt - act_deg
            err_deg = abs(signed_err)
            vel_deg = float(vels[motor_idx])
            progress_vel = vel_deg if signed_err >= 0.0 else -vel_deg
            stalled = (
                (err_deg >= GETUP_STALL_ERR_DEG and progress_vel <= GETUP_STALL_VEL_DEG_S)
                or (err_deg >= GETUP_STALL_SEVERE_ERR_DEG and progress_vel <= GETUP_STALL_SEVERE_VEL_DEG_S)
            )
            if stalled:
                self._getup_stall_s[j] += dt
                if self._getup_stall_s[j] >= GETUP_STALL_TRIGGER_S:
                    self._getup_stall_s[j] = 0.0
                    self._getup_relief_until[j] = now + GETUP_STALL_RELIEF_S
                    self._getup_relief_count += 1
                    self._getup_relief_last_at = now
                    self._getup_relief_last_id = MOTOR_IDS[motor_idx]
                    target[motor_idx] = act_deg
                    sync_filt.append((j, act_deg))
                    if self.servo_feedback_log:
                        self.servo_feedback_log.record('getup_stall_relief', fb, self.mode, now,
                            self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                            joint_id=MOTOR_IDS[motor_idx], err_deg=round(err_deg, 1),
                            actual_deg=round(act_deg, 1), target_deg=round(orig_tgt, 1),
                            count=self._getup_relief_count)
                    print(f'[motion] getup stall relief on ID {MOTOR_IDS[motor_idx]} '
                          f'(err={err_deg:.1f} deg, act={act_deg:.1f} deg) for {GETUP_STALL_RELIEF_S:.2f} s',
                          flush=True)
            else:
                self._getup_stall_s[j] = max(0.0, self._getup_stall_s[j] - dt * GETUP_STALL_COOL_MULT)
        if sync_filt and selected is self.getup_policy:
            with self.policy_lock:
                act_filt = getattr(selected, '_act_filt', None)
                scale = getattr(selected, 'action_scale', None)
                if (isinstance(scale, (int, float)) and scale > 0
                        and act_filt is not None and type(act_filt).__module__ == 'numpy'):
                    k = math.radians(1.0) / float(scale)
                    for j, act_deg in sync_filt:
                        act_filt[j] = (act_deg - float(selected.home_deg[j])) * k

    def _cancel_imu_recovery_locked(self, outcome=None):
        if self._imu_recovery is not None:
            self._imu_recovery = None
            if outcome is not None:
                self._imu_recovery_last_outcome = outcome

    def _begin_imu_recovery_locked(self, fb, now, reason, *, window_s=IMU_RECOVERY_WINDOW_S):
        while self._imu_recovery_history and now - self._imu_recovery_history[0] > IMU_RECOVERY_BREAKER_WINDOW_S:
            self._imu_recovery_history.popleft()
        recent_cooldown = (self._imu_recovery_last_at is not None
                           and now - self._imu_recovery_last_at < IMU_RECOVERY_MIN_COOLDOWN_S)
        if recent_cooldown or len(self._imu_recovery_history) >= IMU_RECOVERY_BREAKER_MAX:
            self._imu_recovery = None
            self._imu_recovery_last_outcome = 'breaker'
            self.last_error = IMU_RECOVERY_BREAKER_REASON
            if self.servo_feedback_log and fb is not None:
                self.servo_feedback_log.record('imu_recovery_blocked', fb, 'shadow', now,
                    self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                    reason='cooldown' if recent_cooldown else 'rate_limit',
                    recent_count=len(self._imu_recovery_history), count=self._imu_recovery_count)
            print('[motion] Auto-recovery locked by circuit breaker; staying in shadow', flush=True)
            return False
        self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
        self.filter.command_acc_x_bias_ms2 = 0.0
        self._reset_getup_stall_locked()
        self._imu_recovery = dict(started=now, deadline=now + window_s,
                                  stable_since=None, reason=reason)
        print(f'[motion] Transient fault ({reason}); disarmed, waiting up to {window_s:.1f} s for auto-recovery',
              flush=True)
        return True

    def _step_imu_recovery_locked(self, fb, filt, now, age):
        rec = self._imu_recovery
        if rec is None:
            return False
        if self.mode != 'shadow':
            self._cancel_imu_recovery_locked('manual')
            return False
        if self.battery_phase != 'normal':
            self._cancel_imu_recovery_locked('fault')
            return False
        if self.bridge_recovery:
            if rec['reason'] in ('feedback_pause_disarm', 'imu_invalid', 'imu_timeout'):
                bridge_deadline = rec['started'] + FEEDBACK_PAUSE_RECOVERY_WINDOW_S
                if rec['deadline'] < bridge_deadline:
                    rec['deadline'] = bridge_deadline
                if now >= rec['deadline']:
                    self._cancel_imu_recovery_locked('timeout')
                    if self.servo_feedback_log and fb is not None:
                        self.servo_feedback_log.record('imu_recovery_aborted', fb, 'shadow', now,
                            self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                            reason='timeout')
                    print('[motion] Bridge pause auto-recovery timed out; staying in shadow', flush=True)
                    return False
                rec['stable_since'] = None
                return False
            self._cancel_imu_recovery_locked('fault')
            return False
        has_servo_alarm = (bool(fb and fb.servo_errors and any(fb.servo_errors))
                           or any(now - seen < SERVO_ALARM_DISPLAY_S
                                  for _, seen in self._servo_alarm_seen.values()))
        if has_servo_alarm:
            self._cancel_imu_recovery_locked('fault')
            if self.servo_feedback_log and fb is not None:
                self.servo_feedback_log.record('imu_recovery_aborted', fb, 'shadow', now,
                    self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                    reason='servo_alarm')
            print('[motion] Auto-recovery aborted due to servo alarm; staying in shadow', flush=True)
            return False
        if now >= rec['deadline']:
            self._cancel_imu_recovery_locked('timeout')
            if self.servo_feedback_log and fb is not None:
                self.servo_feedback_log.record('imu_recovery_aborted', fb, 'shadow', now,
                    self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                    reason='timeout')
            print('[motion] Auto-recovery timed out; staying in shadow', flush=True)
            return False
        bus_mv = self.diagnostics.get('servo_bus_voltage_mv')
        voltage_ok = (bus_mv is None or now - self.diagnostic_time > VOLTAGE_TIMEOUT_S
                      or bus_mv >= IMU_RECOVERY_MIN_BUS_VOLTAGE_MV)
        ready = False
        if (voltage_ok and fb and age < FEEDBACK_HOLD_S and fb.imu_ok and fb.mask == ALL_MASK
                and filt and filt.get('imu_fusion_ready')):
            imu_age = age + elapsed_us(fb.sample_us, fb.imu_us) / 1e6
            if imu_age < IMU_RECOVERY_IMU_AGE_S:
                gyro_rad = filt.get('gyro_rad') or (0.0, 0.0, 0.0)
                gyro_norm = math.sqrt(gyro_rad[0]**2 + gyro_rad[1]**2 + gyro_rad[2]**2)
                acc_corr, _ = self.filter.correct_imu(fb.acc, fb.gyro)
                acc_norm = math.sqrt(acc_corr[0]**2 + acc_corr[1]**2 + acc_corr[2]**2)
                if (gyro_norm <= IMU_RECOVERY_MAX_GYRO_RAD_S
                        and abs(acc_norm - IMU_RECOVERY_GRAVITY_MS2) <= IMU_RECOVERY_ACC_TOL_MS2):
                    ready = True
        if not ready:
            rec['stable_since'] = None
            return False
        if rec['stable_since'] is None:
            rec['stable_since'] = now
            return False
        if now - rec['stable_since'] < IMU_RECOVERY_STABLE_S:
            return False
        wait_ms = round((now - rec['started']) * 1000, 1)
        reason = rec['reason']
        self._imu_recovery = None
        self._imu_recovery_history.append(now)
        self._imu_recovery_last_at = now
        self._imu_recovery_count += 1
        self._imu_recovery_last_outcome = 'recovered'
        self.stall.reset()
        self._roller_stride = None
        self._finish_roller_glide_locked('interrupted')
        self.generation += 1
        self.mode = 'policy'
        self.fault_hold = False
        self.heading.reset()
        self._reset_recovery_locked(enter_getup_if_fallen=True)
        self.policy_needs_reset = True
        self._cancel_actions_locked()
        self.last_error = ''
        self.twist, self.head, self.mouth = [0.0]*3, [0.0]*4, 0.0
        self.arm_pending = not fb.enabled
        if self.servo_feedback_log:
            self.servo_feedback_log.record('imu_auto_recovered', fb, 'policy', now,
                self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                reason=reason, wait_ms=wait_ms, count=self._imu_recovery_count)
        print(f'[motion] IMU restored and still after {wait_ms:.0f} ms; auto-resuming policy '
              f'(count={self._imu_recovery_count})', flush=True)
        return True

    def _disarm_stall_locked(self, now, reason):
        self.stall.indices = self.stall.qualified
        if self.stall.started is None:
            self.stall.started = now
        if not self.stall.home:
            self.stall.home = tuple(self.policy.default_deg)
        self._log_stall_locked('stall_disarmed', now, reason)
        self.stall.reset()
        self.mode = 'off'
        self.generation += 1
        self.arm_pending = False
        self.policy_needs_reset = True
        self._cancel_actions_locked()
        self.twist, self.head, self.mouth = [0.]*3, [0.]*4, 0.
        self._motion_needs_neutral.update(('web', 'gamepad'))
        self.input_source = 'web'
        self.heading.reset()
        self.last_error = ''
        self._disarm_now()

    def _stall_activity_locked(self, now):
        if self.recovery.phase != 'walk':
            return 'getup'
        if self.kick_until and now < self.kick_until:
            return 'dynamic'
        if self._roulade_on(now) and self.action_preparation is None:
            return 'dynamic'
        if self.sitstand_phase == 'stand':
            return 'dynamic'
        if self.sitstand_phase == 'sit':
            return 'sit'
        if self.pick_active:
            return 'pick'
        if self.headstand_active:
            return 'sit'
        if self.roller_mode:
            return 'roller'
        return 'walk'

    def _step_stall_locked(self, fb, filt, now, age):
        del filt, age
        stall = self.stall
        if not stall.qualified:
            return False
        if self.mode in ('policy', 'hold') and fb and fb.enabled:
            reason = stall.trigger_reason or 'sustained overcurrent without motion'
            self._disarm_stall_locked(now, reason)
            return True
        stall.clear_candidates()
        return False

    def _roller_transition_locked(self, phase, reason=None):
        fb = self.feedback
        if self.servo_feedback_log and fb:
            extra = {}
            if reason == 'protection':
                extra['pitch_deg'] = None if self.recovery.pitch_deg is None else round(self.recovery.pitch_deg, 2)
                extra['roll_deg'] = None if self.recovery.roll_deg is None else round(self.recovery.roll_deg, 2)
                extra['loop_missed'] = self.loop_missed
            self.servo_feedback_log.record('roller_pose', fb, self.mode, time.monotonic(),
                self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                phase=phase, reason=reason, twist=list(self.twist),
                hips_deg=[round(fb.angles[i], 2) for i in ROLLER_HIPS], **extra)

    def _record_fall_blackbox_locked(self, event, fb, mode, now):
        p, r, a = self.recovery.pitch_deg, self.recovery.roll_deg, self.recovery.angle_deg
        if p is None or r is None:
            axis = 'unknown'
        elif abs(r) / Recovery.FALL_ROLL_DEG >= abs(p) / Recovery.FALL_DEG:
            axis = 'roll_right' if r > 0 else 'roll_left'
        else:
            axis = 'pitch_fwd' if p > 0 else 'pitch_bwd'
        loop_missed = getattr(self, 'loop_missed', 0)
        delta_missed = loop_missed - getattr(self, '_fall_last_loop_missed', 0)
        self._fall_last_loop_missed = loop_missed
        recent_infer = list(getattr(self, 'infer_ms', ()))[-25:]
        recent_rx = list(getattr(self, 'rx_intervals', ()))[-50:]
        angles = getattr(fb, 'angles', None) if fb is not None else None
        diagnostics = getattr(self, 'diagnostics', None) or {}
        voltage_mv = diagnostics.get('servo_bus_voltage_mv')
        fields = dict(
            fall_axis=axis,
            pitch_deg=None if p is None else round(p, 2),
            roll_deg=None if r is None else round(r, 2),
            angle_deg=None if a is None else round(a, 2),
            twist=[round(v, 3) for v in self.twist],
            roller_vx_cmd=round(getattr(self, '_roller_vx_cmd', 0.0), 3),
            hips_deg=[round(angles[i], 2) for i in ROLLER_HIPS] if angles is not None else None,
            neck_pitch_deg=round(angles[10], 2) if angles is not None and len(angles) > 10 else None,
            roller_mode=getattr(self, 'roller_mode', False),
            policy=getattr(self, '_last_policy_file', None),
            loop_missed=loop_missed,
            loop_missed_delta=delta_missed,
            infer_ms_recent_max=round(max(recent_infer), 2) if recent_infer else None,
            rx_ms_recent_max=round(max(recent_rx), 2) if recent_rx else None,
        )
        if event == 'fall_detected':
            self._last_fall_event = dict(fields, mode=mode, voltage_v=round((voltage_mv or 0) / 1000.0, 2))
            print(f'[fall_blackbox] axis={axis} pitch={fields["pitch_deg"]}° roll={fields["roll_deg"]}° '
                  f'twist={fields["twist"]} hips={fields["hips_deg"]} neck={fields["neck_pitch_deg"]}° '
                  f'V={self._last_fall_event["voltage_v"]} missed=+{delta_missed} '
                  f'infer_max={fields["infer_ms_recent_max"]}ms rx_max={fields["rx_ms_recent_max"]}ms', flush=True)
        servo_log = getattr(self, 'servo_feedback_log', None)
        if servo_log and fb:
            extra = {}
            frames = getattr(servo_log, 'frames', None)
            if event == 'fall_detected' and isinstance(frames, (collections.deque, list, tuple)) and frames:
                extra['frames'] = (tuple(frames), LEG_FEEDBACK_MASK | (1 << 10))
            servo_log.record(event, fb, mode, now, voltage_mv, getattr(self, 'diagnostic_time', 0.0), **fields, **extra)

    def _finish_roller_glide_locked(self, reason, *, keep_hold=False):
        if not self._roller_pose:
            return
        self._roller_pose = None
        self._roller_glide_result = reason
        self._roller_stride = None
        self.twist = [0.] * 3
        if reason in ('interrupted', 'protection'):
            self.policy_needs_reset = True
        self.generation += 1
        self._roller_transition_locked('idle', reason)

    def _check_roller_glide_locked(self, now):
        pose = self._roller_pose
        if not pose:
            return
        fb = self.feedback
        expired = pose.expired(now)
        if now - pose.seen >= MANUAL_INPUT_TIMEOUT_S:
            reason = 'input_timeout'
        elif expired:
            reason = expired
        elif (self.input_source != pose.owner
              or not self.roller_mode or self.mode != 'policy' or self.arm_pending
              or self.action_preparation or self.pick_active or self.kick_until
              or self.sitstand_phase != 'idle' or self._roulade_on(now)):
            reason = 'interrupted'
        elif (not fb or not fb.enabled or not fb.imu_ok or now - self.rx_time >= FEEDBACK_HOLD_S
              or now - self.rx_time + elapsed_us(fb.sample_us, fb.imu_us) / 1e6 > IMU_STALE_S
              or fb.mask & LEG_FEEDBACK_MASK != LEG_FEEDBACK_MASK or fb.servo_errors is None
              or any(code & ~PROTECTION_OVERCURRENT for code in fb.servo_errors)
              or self.fault_hold or self.bridge_recovery or self.battery_phase != 'normal'
              or self.recovery.phase != 'walk'
              or not self.filtered or not self.filtered['imu_fusion_ready']
              or self.recovery.angle_deg is None or self.recovery.fall_elapsed):
            reason = 'protection'
        else:
            pose.observe(fb, self.recovery.angle_deg <= Recovery.STAND_DEG, self.filtered['gyro_rad'], now)
            if pose.confirmed:
                self._finish_roller_glide_locked('stance_confirmed')
            return
        self._finish_roller_glide_locked(reason)

    def _roller_command_locked(self, t, roller_release, source, now):
        pose = self._roller_pose
        if not pose and roller_release:
            stride = self._roller_stride
            if (not self.roller_mode or not self.feedback or not stride or source != stride[0]
                    or self.twist[0] * stride[2][0] <= 0
                    or now - stride[1] >= FEEDBACK_HOLD_S or now - self.web_time >= MANUAL_INPUT_TIMEOUT_S):
                self.twist = [0.] * 3
                self._roller_stride = None
                self.generation += 1
                return
            self.twist = [0.] * 3
            self._roller_pose = pose = RollerStopPose(
                source, self.feedback, self.roller_policy.default_deg, now,
                forward_stride=stride[2][0] > 0)
            self._roller_glide_result = None
            self.generation += 1
            self._roller_transition_locked('gliding')
        if pose:
            if any(t):
                # Manual joystick/key input always regains control immediately.
                self._finish_roller_glide_locked('manual_input')
            elif source == pose.owner and roller_release:
                # Check the prior heartbeat and phase timeout before allowing renewal.
                self._check_roller_glide_locked(now)
                if self._roller_pose is pose:
                    pose.seen = now
                return
            else:
                self._finish_roller_glide_locked('stopped')
        self.twist = t
        if not t[0]:
            self._roller_stride = None

    def step(self):
        step_started = time.monotonic()
        with self.lock:
            now = time.monotonic()
            self._battery_step_locked(now)
            fb, filt, generation, mode = self.feedback, self.filtered, self.generation, self.mode
            age = now - self.rx_time
            if self._step_stall_locked(fb, filt, now, age):
                self._finish_roller_glide_locked('interrupted')
                return
            if mode in ('hold','policy'):
                if not fb or age >= FEEDBACK_HOLD_S:
                    self._pause_for_feedback_locked(age)
                    # In normal mode the MCU keeps the last target until it
                    # receives another one or its own IMU/Bridge guard trips.
                    return
                lost = None
                imu_lost_reason = None
                if fb.enabled and not self.bridge_recovery and self._command_stalled_locked(now, FEEDBACK_HOLD_S):
                    self._begin_bridge_recovery_locked('command', now)
                imu_age = age + elapsed_us(fb.sample_us, fb.imu_us) / 1e6
                imu_timed_out = imu_age > IMU_STALE_S
                if not fb.imu_ok or imu_timed_out:
                    lost = IMU_DISARM_REASON
                    imu_lost_reason = 'imu_timeout' if imu_timed_out else 'imu_invalid'
                    if self.servo_feedback_log:
                        # The MCU also clears imu_ok on stale samples. Keep the flag and
                        # classify by age first so a known timeout remains distinguishable.
                        self.servo_feedback_log.record('imu_feedback_disarm', fb, mode, now,
                            self.diagnostics.get('servo_bus_voltage_mv'), self.diagnostic_time,
                            reason=imu_lost_reason,
                            imu_ok=fb.imu_ok, imu_age_ms=round(imu_age * 1000, 2),
                            feedback_age_ms=round(age * 1000, 2),
                            feedback_interval_ms=round(self.rx_intervals[-1], 2) if self.rx_intervals else None,
                            mcu_period_ms=fb.period_us / 1000)
                elif self.fault_hold:
                    if not fb.enabled:
                        lost = MCU_DISARM_PAUSE_REASON
                    elif not self.bridge_recovery:
                        if mode == 'policy' and not (filt and filt['imu_fusion_ready']):
                            return
                        if mode == 'hold' and self._hold_ramp is not None:
                            # The last few host targets may never have reached the MCU.
                            self._hold_ramp = DefaultPoseRamp(fb.targets, self.policy.default_deg, now)
                        self.fault_hold = False
                        if self.last_error in (FEEDBACK_HOLD_REASON, BRIDGE_RECOVERY_REASON):
                            self.last_error = ''
                        print(f'[motion] STM32 feedback restored; resuming {mode}', flush=True)
                if lost:
                    previous_mode = mode
                    self.mode = mode = 'shadow'; self.generation += 1
                    self.arm_pending = False; self.last_error = lost
                    generation = self.generation
                    self.recovery.reset(); self.policy_needs_reset = True
                    self._cancel_actions_locked()
                    if previous_mode == 'policy' and self.battery_phase == 'normal':
                        if lost == IMU_DISARM_REASON:
                            window_s = (FEEDBACK_PAUSE_RECOVERY_WINDOW_S
                                        if self.bridge_recovery else IMU_RECOVERY_WINDOW_S)
                            self._begin_imu_recovery_locked(fb, now, imu_lost_reason, window_s=window_s)
                        elif lost == MCU_DISARM_PAUSE_REASON:
                            self._begin_imu_recovery_locked(
                                fb, now, 'feedback_pause_disarm',
                                window_s=FEEDBACK_PAUSE_RECOVERY_WINDOW_S)
                elif time.monotonic()-self.web_time > MANUAL_INPUT_TIMEOUT_S:
                    # Browser inactivity stops travel without releasing torque.
                    self.twist = [0.0]*3
            elif mode in EXCLUSIVE_MODES:
                if time.monotonic()-self.web_time > 2.0:
                    previous = mode
                    self.mode = mode = 'shadow'; self.generation += 1
                    self.last_error = 'calibrate/servo_debug heartbeat lost; exited'
                    generation = self.generation
                    if previous == 'calibrate':
                        self.cal_done = [False]*15
                        self.cal_expected_index = None
                        self.cal_reply_event.set()
                        self.bridge.notify('duck_cal', encode_cal(CAL_EXIT))
                    else:
                        self.bridge.notify('duck_servo', encode_servo(SERVO_EXIT, 10))
                    self._disarm_now()
            if mode not in ('hold', 'policy'):
                self.fault_hold = False
            if self._imu_recovery is not None and self._step_imu_recovery_locked(fb, filt, now, age):
                mode, generation = self.mode, self.generation
            if self.bridge_recovery and fb and age < FEEDBACK_HOLD_S:
                if not self._confirm_bridge_recovery_locked(fb, mode) or self.fault_hold:
                    return
            valid = bool(fb and age < FEEDBACK_HOLD_S and fb.imu_ok and filt
                         and filt['imu_fusion_ready']
                         and age + elapsed_us(fb.sample_us, fb.imu_us)/1e6 <= IMU_STALE_S)
            if valid and self.last_error == IMU_DISARM_REASON:
                self.last_error = ''
            now = time.monotonic()
            sitstand_handoff = False
            if self.sitstand_phase == 'stand' and self.action_preparation is None:
                started = getattr(self, '_stand_started_at', 0.0)
                settle_cnt = getattr(self, '_stand_settle_count', 0)
                can_check = (valid and filt is not None and mode in ('shadow', 'policy')
                             and self.recovery.phase == 'walk')
                if can_check and started > 0.0:
                    elapsed_s = max(0.0, now - started)
                    grav_s = filt.get('grav')
                    gyro_s = filt.get('gyro_rad')
                    angles_s = filt.get('angles_deg')
                    vels_s = filt.get('vels_deg')
                    standing_enough = False
                    if (elapsed_s >= SITSTAND_STAND_MIN_S - 1e-6
                            and grav_s is not None and len(grav_s) >= 3
                            and gyro_s is not None and len(gyro_s) >= 2):
                        pitch_s = math.degrees(math.atan2(grav_s[0], -grav_s[2]))
                        roll_s = math.degrees(math.atan2(-grav_s[1], -grav_s[2]))
                        lkn_i, rkn_i = SITSTAND_KNEE_INDICES
                        lhp_i, rhp_i = ROULADE_HIP_PITCH_INDICES
                        lak_i, rak_i = ROULADE_ANKLE_INDICES
                        legs_ok = (angles_s is None or len(angles_s) <= max(rkn_i, rhp_i, rak_i)
                                   or (abs(angles_s[lkn_i]) <= SITSTAND_SETTLE_KNEE_DEG
                                       and abs(angles_s[rkn_i]) <= SITSTAND_SETTLE_KNEE_DEG
                                       and abs(angles_s[lhp_i]) <= SITSTAND_SETTLE_HIP_DEG
                                       and abs(angles_s[rhp_i]) <= SITSTAND_SETTLE_HIP_DEG
                                       and abs(angles_s[lhp_i] + angles_s[rhp_i]) <= SITSTAND_SETTLE_HIP_ASYM_DEG
                                       and abs(angles_s[lak_i] - DEFAULT_DEG[lak_i]) <= SITSTAND_SETTLE_ANKLE_ERR_DEG
                                       and abs(angles_s[rak_i] - DEFAULT_DEG[rak_i]) <= SITSTAND_SETTLE_ANKLE_ERR_DEG))
                        leg_vels_ok = (vels_s is None or len(vels_s) <= max(rhp_i, rak_i)
                                       or (abs(vels_s[lhp_i]) <= SITSTAND_SETTLE_JOINT_VEL_DEG_S
                                           and abs(vels_s[rhp_i]) <= SITSTAND_SETTLE_JOINT_VEL_DEG_S
                                           and abs(vels_s[lak_i]) <= SITSTAND_SETTLE_JOINT_VEL_DEG_S
                                           and abs(vels_s[rak_i]) <= SITSTAND_SETTLE_JOINT_VEL_DEG_S))
                        upright_calm = (grav_s[2] < -0.94
                                        and abs(pitch_s) <= SITSTAND_SETTLE_PITCH_DEG
                                        and abs(roll_s) <= SITSTAND_SETTLE_ROLL_DEG
                                        and abs(gyro_s[1]) <= SITSTAND_SETTLE_GYRO_RAD_S
                                        and abs(gyro_s[0]) <= SITSTAND_SETTLE_ROLL_GYRO_RAD_S
                                        and legs_ok and leg_vels_ok)
                        knees_upright = (angles_s is not None and len(angles_s) > max(lkn_i, rkn_i)
                                         and abs(angles_s[lkn_i]) <= SITSTAND_TIMEOUT_HANDOFF_KNEE_DEG
                                         and abs(angles_s[rkn_i]) <= SITSTAND_TIMEOUT_HANDOFF_KNEE_DEG)
                        standing_enough = (grav_s[2] < -0.94
                                           and abs(pitch_s) <= SITSTAND_TIMEOUT_HANDOFF_PITCH_DEG
                                           and abs(roll_s) <= SITSTAND_TIMEOUT_HANDOFF_ROLL_DEG
                                           and abs(gyro_s[1]) <= SITSTAND_TIMEOUT_HANDOFF_GYRO_RAD_S
                                           and abs(gyro_s[0]) <= SITSTAND_TIMEOUT_HANDOFF_GYRO_RAD_S
                                           and knees_upright)
                        settle_cnt = settle_cnt + 1 if upright_calm else 0
                    else:
                        settle_cnt = 0
                    self._stand_settle_count = settle_cnt
                    hard_timeout = elapsed_s >= SITSTAND_STAND_S + SITSTAND_STAND_MAX_EXTRA_S - 1e-6
                    if settle_cnt >= SITSTAND_SETTLE_FRAMES or (hard_timeout and standing_enough):
                        sitstand_handoff = True
                        self._stand_timed_out = False
                        self._stop_sitstand_locked()
                    elif hard_timeout:
                        self._abort_sitstand_stand_to_sit_locked(now)
                elif self.sitstand_until > 0.0 and now >= self.sitstand_until:
                    if mode in ('shadow', 'policy') and self.recovery.phase == 'walk':
                        self._abort_sitstand_stand_to_sit_locked(now)
                    else:
                        self._stop_sitstand_locked()
            if self.kick_until and now >= self.kick_until:
                self._stop_kick_locked()
            if self._roulade_started_at is not None and not self.roulade_pending and self.action_preparation is None:
                last_obs_at = getattr(self, '_roulade_last_obs_at', None)
                pitch_accum = getattr(self, '_roulade_pitch_accum', 0.0)
                max_pitch_accum = getattr(self, '_roulade_max_pitch_accum', pitch_accum)
                inverted = getattr(self, '_roulade_inverted', False)
                settle_count = getattr(self, '_roulade_settle_count', 0)
                if valid and filt:
                    dt_r = (CONTROL_PERIOD if last_obs_at is None
                            else min(0.05, max(0.0, now - last_obs_at)))
                    self._roulade_last_obs_at = now
                    grav_r = filt.get('grav')
                    gyro_r = filt.get('gyro_rad')
                    angles_r = filt.get('angles_deg')
                    vels_r = filt.get('vels_deg')
                    if gyro_r is not None and len(gyro_r) >= 2:
                        pitch_accum += float(gyro_r[1]) * dt_r
                        self._roulade_pitch_accum = pitch_accum
                        if pitch_accum > max_pitch_accum:
                            max_pitch_accum = pitch_accum
                            self._roulade_max_pitch_accum = max_pitch_accum
                    if grav_r is not None and len(grav_r) >= 3 and grav_r[2] > 0.20:
                        inverted = True
                        self._roulade_inverted = True
                    if (getattr(self, '_roulade_stand_at', None) is None
                            and inverted and max_pitch_accum >= ROULADE_STAND_PHASE_RAD
                            and grav_r is not None and len(grav_r) >= 3
                            and grav_r[2] < ROULADE_STAND_PHASE_GZ):
                        self._roulade_stand_at = now
                    elapsed_r = now - self._roulade_started_at
                    if (elapsed_r >= ROULADE_MIN_S and inverted
                            and max_pitch_accum >= ROULADE_COMPLETE_RAD
                            and grav_r is not None and gyro_r is not None):
                        pitch_r = math.degrees(math.atan2(grav_r[0], -grav_r[2]))
                        roll_r = math.degrees(math.atan2(-grav_r[1], -grav_r[2]))
                        lkn_i, rkn_i = SITSTAND_KNEE_INDICES
                        lhp_i, rhp_i = ROULADE_HIP_PITCH_INDICES
                        lak_i, rak_i = ROULADE_ANKLE_INDICES
                        legs_ok = (angles_r is None or len(angles_r) <= max(rkn_i, rhp_i, rak_i)
                                   or (abs(angles_r[lkn_i]) <= ROULADE_SETTLE_KNEE_DEG
                                       and abs(angles_r[rkn_i]) <= ROULADE_SETTLE_KNEE_DEG
                                       and abs(angles_r[lhp_i]) <= ROULADE_SETTLE_HIP_DEG
                                       and abs(angles_r[rhp_i]) <= ROULADE_SETTLE_HIP_DEG
                                       and abs(angles_r[lhp_i] + angles_r[rhp_i]) <= ROULADE_SETTLE_HIP_ASYM_DEG
                                       and abs(angles_r[lak_i] - DEFAULT_DEG[lak_i]) <= ROULADE_SETTLE_ANKLE_ERR_DEG
                                       and abs(angles_r[rak_i] - DEFAULT_DEG[rak_i]) <= ROULADE_SETTLE_ANKLE_ERR_DEG))
                        leg_vels_ok = (vels_r is None or len(vels_r) <= max(rhp_i, rak_i)
                                       or (abs(vels_r[lhp_i]) <= ROULADE_SETTLE_JOINT_VEL_DEG_S
                                           and abs(vels_r[rhp_i]) <= ROULADE_SETTLE_JOINT_VEL_DEG_S
                                           and abs(vels_r[lak_i]) <= ROULADE_SETTLE_JOINT_VEL_DEG_S
                                           and abs(vels_r[rak_i]) <= ROULADE_SETTLE_JOINT_VEL_DEG_S))
                        upright_calm = (grav_r[2] < -0.92
                                        and abs(pitch_r) <= ROULADE_SETTLE_PITCH_DEG
                                        and abs(roll_r) <= ROULADE_SETTLE_ROLL_DEG
                                        and abs(gyro_r[1]) <= ROULADE_SETTLE_GYRO_RAD_S
                                        and abs(gyro_r[0]) <= ROULADE_SETTLE_ROLL_GYRO_RAD_S
                                        and legs_ok and leg_vels_ok)
                        settle_count = settle_count + 1 if upright_calm else 0
                    else:
                        settle_count = 0
                    self._roulade_settle_count = settle_count
                if settle_count >= ROULADE_SETTLE_FRAMES:
                    self._stop_roulade_locked('completed')
                    self.recovery.fall_elapsed = 0.0
                    self.policy_needs_reset = True
                elif (self.roulade_until and now >= self.roulade_until - CONTROL_PERIOD * 2.0
                      and inverted
                      and max_pitch_accum >= ROULADE_RISE_EXTEND_RAD
                      and valid and mode in ('shadow', 'policy') and self.recovery.phase == 'walk'
                      and now - self._roulade_started_at < ROULADE_S + ROULADE_MAX_EXTRA_S - 1e-6):
                    max_until = self._roulade_started_at + ROULADE_S + ROULADE_MAX_EXTRA_S
                    self.roulade_until = min(max_until, max(self.roulade_until, now + CONTROL_PERIOD * 3.0))
            self._expire_roulade_locked(now)
            rolling = self._roulade_on(now) and self.action_preparation is None
            headstanding = self.headstand_active and self.action_preparation is None
            getup_handoff = False
            if mode in ('shadow', 'policy') and not rolling and not headstanding:
                changed = self.recovery.update(filt['grav'] if filt else [0,0,0],
                                               now, valid)
                if (not changed and self.recovery.phase == 'walk'
                        and self.recovery.angle_deg is not None
                        and self.recovery.angle_deg >= SEVERE_FALL_DEG
                        and self.recovery.fall_elapsed >= SEVERE_FALL_S - 1e-6):
                    self.recovery.phase = 'getup'
                    self.recovery.stand_elapsed = 0.0
                    self.recovery.transitions += 1
                    changed = True
                if changed and self.recovery.phase == 'walk':
                    gyro_g = filt.get('gyro_rad') if filt else None
                    gyro_xy = (math.hypot(float(gyro_g[0]), float(gyro_g[1]))
                               if gyro_g is not None and len(gyro_g) >= 2 else 0.0)
                    ang_g = self.recovery.angle_deg
                    angles_g = filt.get('angles_deg') if filt else None
                    lkn_i, rkn_i = SITSTAND_KNEE_INDICES
                    lhp_i, rhp_i = ROULADE_HIP_PITCH_INDICES
                    lak_i, rak_i = ROULADE_ANKLE_INDICES
                    handoff_default = self.policy.default_deg
                    legs_ok = (angles_g is None or len(angles_g) <= max(rkn_i, rhp_i, rak_i)
                               or (abs(angles_g[lkn_i]) <= GETUP_HANDOFF_MAX_KNEE_DEG
                                   and abs(angles_g[rkn_i]) <= GETUP_HANDOFF_MAX_KNEE_DEG
                                   and abs(angles_g[lhp_i]) <= GETUP_HANDOFF_MAX_HIP_DEG
                                   and abs(angles_g[rhp_i]) <= GETUP_HANDOFF_MAX_HIP_DEG
                                   and abs(angles_g[lak_i] - handoff_default[lak_i]) <= GETUP_HANDOFF_MAX_ANKLE_ERR_DEG
                                   and abs(angles_g[rak_i] - handoff_default[rak_i]) <= GETUP_HANDOFF_MAX_ANKLE_ERR_DEG))
                    max_tilt_deg = (ROLLER_GETUP_HANDOFF_MAX_TILT_DEG
                                    if self.roller_mode else GETUP_HANDOFF_MAX_TILT_DEG)
                    max_gyro_rad_s = (ROLLER_GETUP_HANDOFF_MAX_GYRO_RAD_S
                                      if self.roller_mode else GETUP_HANDOFF_MAX_GYRO_RAD_S)
                    calm_handoff = (ang_g is not None and ang_g <= max_tilt_deg
                                    and gyro_xy <= max_gyro_rad_s
                                    and legs_ok)
                    if not calm_handoff and self._getup_handoff_wait_s < GETUP_HANDOFF_MAX_EXTRA_S - 1e-6:
                        self.recovery.phase = 'getup'
                        self.recovery.stand_elapsed = Recovery.STAND_SECONDS
                        self.recovery.transitions = max(0, self.recovery.transitions - 1)
                        self._getup_handoff_wait_s += CONTROL_PERIOD
                        changed = False
                    else:
                        self._getup_handoff_wait_s = 0.0
                        getup_handoff = True
                elif self.recovery.phase == 'getup' and self.recovery.stand_elapsed < Recovery.STAND_SECONDS - 1e-6:
                    self._getup_handoff_wait_s = 0.0
                elif self.recovery.phase != 'getup':
                    self._getup_handoff_wait_s = 0.0
                self.policy_needs_reset |= changed
                if changed and self.recovery.phase != 'walk':
                    self._record_fall_blackbox_locked('fall_detected', fb, mode, now)
                    self._cancel_actions_locked()
                    if self.battery_phase == 'warning':
                        self._battery_step_locked(now)
                        return
                elif changed and self.recovery.phase == 'walk':
                    self._record_fall_blackbox_locked('fall_recovered', fb, mode, now)
            elif mode in ('shadow', 'policy') and headstanding:
                hs_exit = self._update_headstand_guard_locked(now, filt, valid, fb, mode)
                if hs_exit == 'battery_return':
                    return
                if hs_exit is not None:
                    headstanding = False
            phase = self.recovery.phase
            if phase == 'walk':
                self._advance_preparation_locked(now, valid)
            elif self.action_preparation:
                self._cancel_preparation_locked()
            self._check_roller_glide_locked(now)
            mode, generation = self.mode, self.generation
            drive_source = self.input_source
            twist, head, mouth = list(self.twist), list(self.head), self.mouth
            rolling = self._roulade_on(now) and self.action_preparation is None
            if rolling and phase != 'walk':
                self._stop_roulade_locked()
                rolling = False
            headstanding = self.headstand_active and self.action_preparation is None
            if headstanding and phase != 'walk':
                self._stop_headstand_locked()
                headstanding = False
            picking = self.pick_active and phase == 'walk' and not rolling and not headstanding
            sitting = self.sitstand_phase != 'idle' and phase == 'walk'
            kicking = bool(self.kick_until) and phase == 'walk'
            active_getup = self._active_getup_policy_locked()
            if kicking:
                twist, head, mouth = [0.0]*3, [0.0]*4, 0.0
                selected = self.kick_policies[self.kick_side]
            elif sitting:
                twist = [1.0 if self.sitstand_phase == 'sit' else 0.0, 0.0, 0.0]
                selected = self.sitstand_policy
            elif headstanding:
                twist, head, mouth = [0.0]*3, [0.0]*4, 0.0
                selected = self.headstand_policy
            elif rolling:
                roul_stand = getattr(self, '_roulade_stand_at', None)
                twist = [1.0 if roul_stand is not None else 0.0, 0.0, 0.0]
                head = [0.0]*4
                selected = self.roulade_policy
            elif picking:
                phi = self.pick_phi
                angle = 2.0 * math.pi * phi
                twist = [math.cos(angle), math.sin(angle), 0.0]
                head = [0.0]*4
                mouth = MOUTH_MAX_DEG if phi < PICK_MOUTH_CLOSE_PHI else 0.0
                self.mouth = mouth
                selected = self.pick_policy
            else:
                selected = self.policy if phase == 'walk' else active_getup
                if drive_source == 'voice' and mode == 'policy' and phase == 'walk':
                    prev_voice = [0.0, 0.0, 0.0] if self.policy_needs_reset else list(getattr(self, '_voice_twist_cmd', (0.0, 0.0, 0.0)))
                    smoothed = []
                    for prev_v, target_v in zip(prev_voice, twist):
                        if target_v == 0.0 or prev_v * target_v < 0.0:
                            smoothed.append(0.0 if target_v == 0.0 else (1.0 - VOICE_TWIST_KEEP) * target_v)
                        else:
                            smoothed.append(VOICE_TWIST_KEEP * prev_v + (1.0 - VOICE_TWIST_KEEP) * target_v)
                    self._voice_twist_cmd = smoothed
                    twist = list(smoothed)
                else:
                    self._voice_twist_cmd = [0.0, 0.0, 0.0]
                if selected is self.roller_policy:
                    head = [0.0]*4
                    target_vx = twist[0]
                    if mode != 'policy':
                        self._roller_vx_cmd = 0.0
                    else:
                        prev_vx = 0.0 if self.policy_needs_reset else getattr(self, '_roller_vx_cmd', 0.0)
                        if prev_vx * target_vx < 0.0:
                            prev_vx = 0.0
                        if abs(target_vx) < abs(prev_vx):
                            if (target_vx == 0.0
                                    and self._roller_glide_result in ('obstacle', 'protection', 'interrupted', 'input_timeout')):
                                self._roller_vx_cmd = 0.0
                            else:
                                max_decel = ROLLER_VX_DECEL_LIMIT * CONTROL_PERIOD
                                self._roller_vx_cmd = (max(target_vx, prev_vx - max_decel) if prev_vx > target_vx
                                                       else min(target_vx, prev_vx + max_decel))
                        elif abs(target_vx) > abs(prev_vx):
                            max_step = ROLLER_VX_ACCEL_LIMIT * CONTROL_PERIOD
                            self._roller_vx_cmd = (min(target_vx, prev_vx + max_step) if target_vx > prev_vx
                                                   else max(target_vx, prev_vx - max_step))
                        else:
                            self._roller_vx_cmd = target_vx
                    twist[0] = self._roller_vx_cmd
                else:
                    self._roller_vx_cmd = 0.0
            if selected is not self.roller_policy:
                self._roller_vx_cmd = 0.0
            sitstand_phase = self.sitstand_phase if selected is self.sitstand_policy else 'idle'
            if sitstand_phase != 'sit':
                self._sit_started_at = 0.0
            if sitstand_phase != 'stand':
                self._stand_started_at = 0.0
                self._stand_settle_count = 0
            if sitstand_phase == 'stand':
                ss_alphas, ss_scale = self._stand_smoothing_locked(now)
            elif sitstand_phase == 'sit':
                ss_alphas, ss_scale = self._sit_smoothing_locked(now), None
            else:
                ss_alphas, ss_scale = None, None
            if selected is self.roulade_policy:
                roul_stand = getattr(self, '_roulade_stand_at', None)
                if roul_stand is not None:
                    u = min(1.0, max(0.0, (now - roul_stand) / ROULADE_STAND_ALPHA_RAMP_S))
                    ra = ROULADE_ALPHA + (ROULADE_STAND_ALPHA - ROULADE_ALPHA) * u
                else:
                    ra = ROULADE_ALPHA
                roulade_alphas = (ra, ra)
            else:
                roulade_alphas = None
            drive_twist = tuple(twist)
            twist[2] = self.heading.command(valid and self._heading_motion_locked(now), twist)
            reset_policy = self.policy_needs_reset
            sit_seed_deg = None
            if reset_policy and sitstand_phase == 'sit':
                last_act = getattr(self, 'last_action', None)
                src_deg = (last_act
                           if fb and fb.enabled and last_act and len(last_act) == len(MOTOR_IDS)
                           else (fb.angles if fb and len(fb.angles) == len(MOTOR_IDS) else None))
                if src_deg is not None:
                    sit_seed_deg = [float(src_deg[int(i)]) for i in POLICY_INDEX]
            inferring = mode in ('shadow','policy') and valid
            if inferring:
                self.policy_needs_reset = False
            exclusive = mode in EXCLUSIVE_MODES
        if exclusive:
            with self.lock:
                if self.generation == generation and self.mode in EXCLUSIVE_MODES:
                    self._disarm_now()  # Keep the MCU-side exclusive-mode watchdog alive.
            return
        target = self.policy.default_deg
        raw_action = None
        if inferring:
            if phase == 'getup':
                twist, head = [0.0]*3, [0.0]*4
            begin = time.monotonic()
            with self.policy_lock:
                acquired = time.monotonic()
                if reset_policy:
                    selected.reset_action_filter()
                    sel_filt = getattr(selected, '_act_filt', None)
                    ss_filt = getattr(self.sitstand_policy, '_act_filt', None)
                    gu_filt = getattr(active_getup, '_act_filt', None)
                    if (sitstand_handoff and selected is self.policy
                            and isinstance(getattr(selected, 'action_scale', None), (int, float))
                            and selected.action_scale > 0
                            and type(sel_filt).__module__ == 'numpy'
                            and type(ss_filt).__module__ == 'numpy'):
                        last_deg = (self.sitstand_policy.home_deg
                                    + math.degrees(1.0) * (self.sitstand_policy.action_scale * ss_filt))
                        sel_filt[:] = (last_deg - selected.home_deg) * (math.radians(1.0) / selected.action_scale)
                    elif (getup_handoff and selected is self.policy
                            and isinstance(getattr(selected, 'action_scale', None), (int, float))
                            and selected.action_scale > 0
                            and type(sel_filt).__module__ == 'numpy'
                            and type(gu_filt).__module__ == 'numpy'):
                        last_deg = (active_getup.home_deg
                                    + math.degrees(1.0) * (active_getup.action_scale * gu_filt))
                        sel_filt[:] = (last_deg - selected.home_deg) * (math.radians(1.0) / selected.action_scale)
                        sel_prev = getattr(selected, 'prev_action', None)
                        if type(sel_prev).__module__ == 'numpy' and sel_prev.shape == sel_filt.shape:
                            sel_prev[:] = sel_filt.clip(-GETUP_HANDOFF_PREV_ACTION_CLIP_RAD,
                                                        GETUP_HANDOFF_PREV_ACTION_CLIP_RAD)
                    elif (sit_seed_deg is not None and selected is self.sitstand_policy
                            and isinstance(getattr(selected, 'action_scale', None), (int, float))
                            and selected.action_scale > 0
                            and type(sel_filt).__module__ == 'numpy'):
                        k = math.radians(1.0) / selected.action_scale
                        sel_filt[:] = [(d - float(h)) * k for d, h in zip(sit_seed_deg, selected.home_deg)]
                observations = (filt['grav'], filt['gyro_rad'], filt['angles_deg'], filt['vels_deg'], twist, head)
                if sitstand_phase != 'idle':
                    action = selected.infer(*observations, action_alphas=ss_alphas)
                    target = selected.action_to_deg(action, action_scale=ss_scale)
                elif roulade_alphas is not None:
                    action = selected.infer(*observations, action_alphas=roulade_alphas)
                    target = selected.action_to_deg(action)
                else:
                    action = selected.infer(*observations)
                    target = selected.action_to_deg(action)
                raw_prev = getattr(selected, 'prev_action', None)
                if raw_prev is not None and hasattr(raw_prev, 'copy'):
                    raw_action = raw_prev.copy()
            finish = time.monotonic()
            with self.lock:
                self.inferred += 1; self.infer_times.append(finish)
                self.infer_ms.append((finish-begin)*1000)
        with self.lock:
            self._check_roller_glide_locked(time.monotonic())
            # A stop arriving during ONNX always wins; never send its obsolete action.
            if self.generation != generation:
                return
            mode = self.mode
            if mode in EXCLUSIVE_MODES:
                return
            if rolling and self._expire_roulade_locked(time.monotonic()):
                return  # An inference finishing late must not submit an expired action.
            command_mode = {'shadow':DISARM,'off':DISARM,'hold':HOLD,'policy':POLICY}[mode]
            if mode == 'hold' and self._hold_ramp is None:
                # Seed at ARM (or the first HOLD if already enabled), not at click time.
                self._hold_ramp = DefaultPoseRamp(fb.angles, target, now)
            if self.arm_pending:
                command_mode = ARM
                # Initial enable always uses measured angles.
                target = list(fb.angles)
                self.arm_pending = False
                if inferring and (rolling or picking or sitting or kicking or headstanding):
                    self.policy_needs_reset = True
            else:
                target = list(target)
                if inferring and selected is not self.roulade_policy:
                    for idx, (lo_deg, hi_deg) in enumerate(POLICY_TARGET_LIMITS_DEG):
                        if idx == MOUTH_INDEX:
                            continue
                        val = float(target[idx])
                        if val < lo_deg:
                            target[idx] = lo_deg
                        elif val > hi_deg:
                            target[idx] = hi_deg
                if self._roller_pose and selected is self.roller_policy:
                    self._roller_pose.apply(target, time.monotonic())
                target[MOUTH_INDEX] = mouth
                if mode == 'hold':
                    self._hold_ramp.apply(target, now, fb.enabled)
            if fb is None: return
            if (GETUP_STALL_RELIEF_ENABLED and inferring and command_mode == POLICY
                    and phase == 'getup' and fb.enabled and selected is active_getup):
                self._apply_getup_stall_relief_locked(fb, filt, time.monotonic(), target, selected)
            elif phase != 'getup' or mode != 'policy' or not GETUP_STALL_RELIEF_ENABLED:
                self._reset_getup_stall_locked()
            self.last_action = list(target)
            if inferring and command_mode == POLICY:
                self._last_policy_file = selected.file
            self._send_motion_locked(fb, command_mode, target)
            recorder = getattr(self, 'roulade_recorder', None)
            if recorder is not None:
                now_rec = time.monotonic()
                vpkt = self.voltage_packet
                walking = bool(inferring and mode == 'policy' and phase == 'walk'
                               and selected in (self.policy, self.roller_policy)
                               and any(abs(float(v)) > 0.01 for v in drive_twist))
                recorder.sample(now_rec, rolling=rolling, pending=self.roulade_pending, mode=mode,
                    phase=phase, policy_file=getattr(selected, 'file', None), fb=fb, filt=filt,
                    action=action if inferring else None,
                    raw_action=raw_action if inferring else None,
                    target=target,
                    voltage_mv=self.diagnostics.get('servo_bus_voltage_mv'),
                    voltage_age_s=now_rec - self.diagnostic_time,
                    servo_volts=vpkt['volts'] if vpkt else None,
                    timing_state=self._roulade_timing.get('state'),
                    sitstand_phase=self.sitstand_phase,
                    walking=walking,
                    twist=twist if inferring else None,
                    drive_twist=drive_twist,
                    head_cmd=head if inferring else None)
            if (inferring and command_mode == POLICY and selected is self.roller_policy
                    and self._roller_pose is None):
                self._roller_stride = (drive_source, time.monotonic(), drive_twist)
            if inferring and command_mode in (DISARM, POLICY):
                submitted = time.monotonic()
                if rolling:
                    self._record_roulade_frame_locked(submitted, (finish-begin)*1000,
                        (acquired-begin)*1000, (submitted-step_started)*1000)
                if picking:
                    self.pick_phi += CONTROL_PERIOD / PICK_PERIOD_S
                    if self.pick_phi >= 1.0:
                        self._stop_pick_locked()
                        self.policy_needs_reset = True
                if sitting and self._action_first_target == 'stand':
                    self.sitstand_until = submitted+SITSTAND_STAND_S
                if kicking and self._action_first_target == self.kick_side+'_kick':
                    self.kick_until = submitted+KICK_S
                self._action_first_target = None

    def _keep_warm_idle(self):
        """Run one dummy pass on an idle session so all policy sessions stay hot."""
        with self.lock:
            phase = self.recovery.phase
            pending = self.action_preparation
            if pending:
                idle = pending['policy']
            else:
                if (self._roulade_on(time.monotonic()) or self.pick_active
                        or self.kick_until or self.sitstand_phase == 'stand'):
                    return
                active = self.sitstand_policy if self.sitstand_phase == 'sit' else (
                    self.policy if phase == 'walk' else self.getup_policy)
                candidates = [p for p in self._models() if p is not active]
                self._warm_index = (self._warm_index + 1) % len(candidates)
                idle = candidates[self._warm_index]
            if not self.policy_lock.acquire(blocking=False):
                return
        try:
            idle.warm(1)
        finally:
            self.policy_lock.release()
        if pending:
            with self.lock:
                if self.action_preparation is pending:
                    pending['warm_passes'] += 1

    def run(self):
        # Pin the 50 Hz balance control thread to core 0 (isolated from WebUI/Bridge on core 1 and voice on cores 2..3).
        try:
            policy_cpu = getattr(self, '_policy_cpu', None)
            if policy_cpu is not None:
                os.sched_setaffinity(0, {policy_cpu})
            else:
                cpus = sorted(os.sched_getaffinity(0))
                if len(cpus) >= 2:
                    os.sched_setaffinity(0, {cpus[0]})
        except (AttributeError, OSError):
            pass
        deadline = time.monotonic()
        while not self.stop_event.is_set():
            try:
                self.step()
            except Exception as exc:
                with self.lock:
                    self.last_error = str(exc); self.mode = 'off'; self.generation += 1; self.arm_pending = False
                    self._cancel_imu_recovery_locked('fault')
                    self._cancel_actions_locked()
            deadline += CONTROL_PERIOD
            now = time.monotonic()
            if deadline <= now:
                missed = int((now-deadline)/CONTROL_PERIOD)+1
                self.loop_missed += missed; deadline += missed*CONTROL_PERIOD
            else:
                # Use spare budget to keep inactive ONNX sessions warm; run every tick only during
                # action preparation, otherwise throttle to 5 Hz so background dummy passes don't
                # double 50 Hz CPU load, steal L1/L2 cache, or push ticks over budget.
                self._warm_tick += 1
                preparing = self.action_preparation is not None
                need_warm = (preparing and deadline - now > 0.008) or (
                    not preparing and (self._warm_tick % 10 == 0) and deadline - now > 0.012
                )
                if need_warm:
                    try:
                        self._keep_warm_idle()
                    except Exception:
                        pass
            self.stop_event.wait(max(0.0,deadline-time.monotonic()))

    def stop(self):
        self.stop_event.set()
        with self.lock:
            if self._imu_job['active']:
                self._imu_job_token += 1
                self._imu_job.update(state='cancelled', active=False, message='App stopped. Calibration cancelled.')
            previous = self.mode
            self.mode = 'off'; self.generation += 1; self.arm_pending = False
            self._cancel_actions_locked()
            if previous == 'calibrate':
                self.cal_done = [False]*15
                self.cal_expected_index = None
                self.cal_reply_event.set()
                self.bridge.notify('duck_cal', encode_cal(CAL_EXIT))
            elif previous == 'servo_debug':
                self.bridge.notify('duck_servo', encode_servo(SERVO_EXIT, 10))
            self.seq += 1
            self.bridge.notify('duck_command', encode_command(self.seq, 0, DISARM, self.policy.default_deg))

    def lease_status(self):
        """Lightweight status snapshot for high-rate internal lease and speech checks."""
        now = time.monotonic()
        with self.lock:
            fb = self.feedback
            pending = self.action_preparation
            recovery = self.recovery.status()
            recovery['active'] = self.mode in ('shadow', 'policy')
            result = dict(
                mode=self.mode,
                feedback_age_ms=(now - self.rx_time) * 1000 if fb else None,
                last_error=self.last_error,
                fault_hold=self.fault_hold and self.mode in ('hold', 'policy'),
                bridge_recovery=self.bridge_recovery,
                full_robot_ready=bool(fb and fb.imu_ok and fb.mask == ALL_MASK and now - self.rx_time < .15),
                action_preparation=dict(active=bool(pending),
                    action=pending['name'] if pending else None),
                recovery=recovery,
                pick=dict(active=self.pick_active),
                roulade=dict(active=self._roulade_on(now)),
                sitstand=dict(active=self.sitstand_phase != 'idle', phase=self.sitstand_phase),
                right_kick=dict(active=bool(self.kick_until) and self.kick_side == 'right'),
                left_kick=dict(active=bool(self.kick_until) and self.kick_side == 'left'),
            )
            if fb:
                motion_mask = fb.mask
                if motion_mask != ALL_MASK:
                    for seq, sample_us, received_at, mask in self._servo_feedback_history:
                        if (elapsed_us(fb.seq, seq) <= SERVO_FEEDBACK_GRACE_FRAMES
                                and elapsed_us(fb.sample_us, sample_us) <= SERVO_FEEDBACK_GRACE_US
                                and now <= received_at + SERVO_FEEDBACK_GRACE_US / 1e6):
                            motion_mask |= mask
                if fb.mask == ALL_MASK:
                    servo_ids = ALL_SERVO_IDS
                    motion_servo_ids = ALL_SERVO_IDS
                    missing_joint_ids = ()
                else:
                    servo_ids = tuple(i for j, i in enumerate(MOTOR_IDS) if fb.mask & (1 << j))
                    motion_servo_ids = (ALL_SERVO_IDS if motion_mask == ALL_MASK else
                                        tuple(i for j, i in enumerate(MOTOR_IDS) if motion_mask & (1 << j)))
                    missing_joint_ids = tuple(i for j, i in enumerate(MOTOR_IDS) if not fb.mask & (1 << j))
                result.update(
                    servo_ids=servo_ids,
                    motion_servo_ids=motion_servo_ids,
                    missing_joint_ids=missing_joint_ids,
                    imu_ok=fb.imu_ok,
                    enabled=fb.enabled,
                    mcu_watchdog=bool(fb.flags & 4),
                    mcu_command_age_us=fb.command_age_us,
                    gravity=self.filtered['grav'] if self.filtered else None,
                )
            return result

    def status(self):
        now = time.monotonic()
        def hz(times):
            if len(times) < 2:
                return 0.0
            cutoff = now - 5.0
            last = times[-1]
            if last <= cutoff:
                return 0.0
            first = last
            count = 0
            for t in reversed(times):
                if t <= cutoff:
                    break
                first = t
                count += 1
            if count < 2:
                return 0.0
            span = last - first
            return (count - 1) / span if span > 1e-9 else 0.0
        def summary(samples, cache_attr, token):
            if not samples:
                return {}
            key = (token, len(samples), samples[-1])
            cached = getattr(self, cache_attr, None)
            if cached is not None and cached[0] == key:
                return dict(cached[1])
            vals = sorted(samples)
            res = {'mean': sum(vals) / len(vals), 'p99': vals[min(len(vals) - 1, int(len(vals) * .99))], 'max': vals[-1]}
            setattr(self, cache_attr, (key, res))
            return dict(res)
        with self.lock:
            fb = self.feedback
            result = dict(mode=self.mode, model=self.model_message, bridge_baud=2000000,
                feedback_hz=hz(self.rx_times), inference_hz=hz(self.infer_times),
                received=self.received, inferred=self.inferred, sent=self.sent,
                bad_frames=self.bad_frames, sequence_gaps=self.gaps, loop_missed=self.loop_missed,
                inference_ms=summary(self.infer_ms, '_infer_summary_cache', self.inferred),
                receive_interval_ms=summary(self.rx_intervals, '_rx_summary_cache', self.received),
                feedback_age_ms=(now-self.rx_time)*1000 if fb else None,
                uptime_s=now-self.started, last_error=self.last_error, command=self.twist, input_source=self.input_source,
                fault_hold=self.fault_hold and self.mode in ('hold', 'policy'), fault_hold_supported=True,
                bridge_recovery=self.bridge_recovery,
                head=self.head, mouth=self.mouth, policy_targets=self.last_action, motors=MOTOR_IDS, boot_pd=self.boot_pd,
                full_robot_ready=bool(fb and fb.imu_ok and fb.mask==ALL_MASK and now-self.rx_time<.15),
                raw_pos=list(self.raw_pos), encoder_center=SERVO_CENTER_POS,
                cal_done=list(self.cal_done), cal_hold_pos=CAL_HOLD_POS, raw_mask=self.raw_mask)
            result['control_ready'] = bool(fb and fb.imu_ok and now-self.rx_time < FEEDBACK_HOLD_S
                                           and not self.bridge_recovery and self.mode not in EXCLUSIVE_MODES)
            result['servo_scan_version'] = 2
            pending = self.action_preparation
            result['action_preparation'] = dict(active=bool(pending),
                action=pending['name'] if pending else None,
                remaining_s=max(0.0, pending['ready_at']-now) if pending else 0.0,
                warm_passes=pending['warm_passes'] if pending else 0)
            voltage_age = (now-self.voltage_rx_time)*1000 if self.voltage_packet else None
            voltage_fresh = voltage_age is not None and 0 <= voltage_age <= VOLTAGE_TIMEOUT_S*1000
            volts = self.voltage_packet['volts'] if voltage_fresh else []
            valid_volts = [v for v in volts if v is not None]
            result['voltage_v'] = median(valid_volts) if valid_volts else None
            result['voltage_age_ms'] = voltage_age
            result['servo_voltage_v'] = {str(MOTOR_IDS[i]): v for i, v in enumerate(volts) if v is not None}
            result['imu_calibration'] = self._imu_status_locked()
            if self.sitting_calibration_retry is not None and self.mode == 'calibrate':
                result['sitting_calibration'] = dict(retry=self.sitting_calibration_retry,
                                                     max_retries=SITTING_CALIBRATION_RETRIES)
            result['heading_hold'] = self.heading.status()
            result['robot_profile'] = profile_info(getattr(self, 'robot_profile', DEFAULT_PROFILE))
            result['roller'] = dict(enabled=self.roller_mode, model=self.roller_policy.file,
                                    getup_model=(self.roller_getup_policy.file
                                                 if getattr(self, 'roller_getup_policy', None) and self.roller_getup_policy.loaded
                                                 else self.getup_policy.file),
                                    stop_pose_active=bool(self._roller_pose and self._roller_pose.phase != 'holding'),
                                    stop_phase=self._roller_pose.phase if self._roller_pose else 'idle',
                                    glide_result=self._roller_glide_result,
                                    walk_model=self.policy.file, default_deg=self.roller_policy.default_deg,
                                    yaw_limit=ROLLER_YAW_LIMIT,
                                    action_scale=self.roller_policy.action_scale,
                                    action_alpha=self.roller_policy.action_alpha,
                                    action_alpha_head=self.roller_policy.action_alpha_head)
            result['deployment'] = dict(reference='rl/raspi_deploy', control_hz=1.0 / CONTROL_PERIOD,
                home_deg=self.policy.home_deg.tolist(), default_deg=self.policy.default_deg,
                action_scale=self.policy.action_scale, action_alpha=self.policy.action_alpha,
                action_alpha_head=self.policy.action_alpha_head,
                gyro_alpha=self.filter.gyro_alpha, velocity_alpha=self.filter.vel_alpha,
                gravity_tau_s=self.filter.gravity_tau_s,
                imu_bias_deg=[0., 0., 0.] if self._imu_record else list(IMU_BIAS_DEG),
                imu_acc_offset_ms2=self._imu_record['acc_offset_ms2'] if self._imu_record else [0., 0., 0.],
                command_acc_x_bias_ms2=self.filter.command_acc_x_bias_ms2,
                filter_clock='mcu_imu', snapshot='latest',
                command_timeout_enabled=False, imu_stale_ms=IMU_STALE_S*1000)
            result['mcu_runtime'] = dict(self.diagnostics)
            voltage = self._battery_voltage(now)
            # The protection can stay latched after the measured voltage recovers.
            result['battery'] = dict(voltage_v=voltage / 1000 if voltage is not None else None,
                                     below_threshold=voltage is not None and voltage <= LOW_BATTERY_MV,
                                     low=self.battery_phase != 'normal',
                                     phase=self.battery_phase)
            if self.diagnostics.get('imu_period_us'):
                result['mcu_runtime']['imu_hz'] = 1e6/self.diagnostics['imu_period_us']
            result['recovery'] = self.recovery.status()
            result['last_fall'] = getattr(self, '_last_fall_event', None)
            result['stall_recovery'] = dict(phase=self.stall.phase,
                servo_ids=[MOTOR_IDS[i] for i in self.stall.indices])
            rec_imu = self._imu_recovery
            result['imu_recovery'] = dict(
                active=bool(rec_imu),
                remaining_s=max(0.0, rec_imu['deadline'] - now) if rec_imu else 0.0,
                stable_s=max(0.0, now - rec_imu['stable_since']) if (rec_imu and rec_imu['stable_since'] is not None) else 0.0,
                count=self._imu_recovery_count,
                recent_count=sum(1 for t in self._imu_recovery_history if now - t <= IMU_RECOVERY_BREAKER_WINDOW_S),
                max_recent=IMU_RECOVERY_BREAKER_MAX,
                last_outcome=self._imu_recovery_last_outcome,
            )
            result['getup_stall_relief'] = dict(
                enabled=bool(GETUP_STALL_RELIEF_ENABLED),
                active_ids=[MOTOR_IDS[POLICY_INDEX[j]] for j in range(len(POLICY_INDEX))
                            if now < self._getup_relief_until[j]],
                count=self._getup_relief_count,
                last_id=self._getup_relief_last_id,
            )
            result['recovery']['active'] = self.mode in ('shadow','policy')
            result['pick'] = dict(active=self.pick_active, phi=self.pick_phi,
                                 period_s=PICK_PERIOD_S, mouth_close_phi=PICK_MOUTH_CLOSE_PHI,
                                 model=self.pick_policy.file)
            remain = ROULADE_S if self.roulade_pending else max(0.0, self.roulade_until - now)
            result['roulade'] = dict(active=self._roulade_on(now), remaining_s=remain,
                                    seconds=ROULADE_S, model=self.roulade_policy.file,
                                    timing=self._roulade_timing_locked(now))
            result['sitstand'] = self._sitstand_status_locked(now)
            result['headstand'] = self._headstand_status_locked(now)
            result['right_kick'] = self._kick_status_locked(now, 'right')
            result['left_kick'] = self._kick_status_locked(now, 'left')
            if self.mode in ('shadow','policy'):
                if self.kick_until and self.recovery.phase == 'walk':
                    result['active_model'] = self.kick_policies[self.kick_side].file
                elif self.sitstand_phase != 'idle' and self.recovery.phase == 'walk':
                    result['active_model'] = self.sitstand_policy.file
                elif self.headstand_active and not pending and self.recovery.phase == 'walk':
                    result['active_model'] = self.headstand_policy.file
                elif remain > 0 and not pending and self.recovery.phase == 'walk':
                    result['active_model'] = self.roulade_policy.file
                elif self.pick_active and self.recovery.phase == 'walk':
                    result['active_model'] = self.pick_policy.file
                elif self.recovery.phase == 'walk':
                    result['active_model'] = self.policy.file
                else:
                    result['active_model'] = self._active_getup_policy_locked().file
            else:
                result['active_model'] = None
            if fb:
                result['servo_alarms'] = {
                    str(MOTOR_IDS[index]): dict(code=code, active=bool(
                        now - self.rx_time < FEEDBACK_HOLD_S and fb.servo_errors and fb.servo_errors[index]))
                    for index, (code, seen) in self._servo_alarm_seen.items()
                    if now - seen < SERVO_ALARM_DISPLAY_S}
                result['servo_encoder_alarms'] = {
                    str(MOTOR_IDS[index]): dict(
                        active=bool(now - self.rx_time < FEEDBACK_HOLD_S and fb.servo_errors
                                    and fb.servo_errors[index] & EncoderAlarm.BIT),
                        level=state.level if now - state.last < SERVO_ALARM_DISPLAY_S else 'brief')
                    for index, state in self._encoder_alarms.items()
                    if now - state.last < EncoderAlarm.DETAIL_S}
                motion_mask = fb.mask
                if motion_mask != ALL_MASK:
                    for seq, sample_us, received_at, mask in self._servo_feedback_history:
                        if (elapsed_us(fb.seq, seq) <= SERVO_FEEDBACK_GRACE_FRAMES
                                and elapsed_us(fb.sample_us, sample_us) <= SERVO_FEEDBACK_GRACE_US
                                and now <= received_at + SERVO_FEEDBACK_GRACE_US / 1e6):
                            motion_mask |= mask
                acc_corrected, gyro_corrected = self.filter.correct_imu(fb.acc, fb.gyro)
                result.update(servo_ids=[i for j,i in enumerate(MOTOR_IDS) if fb.mask & (1<<j)],
                    motion_servo_ids=[i for j,i in enumerate(MOTOR_IDS) if motion_mask & (1<<j)],
                    imu_ok=fb.imu_ok, enabled=fb.enabled, mcu_watchdog=bool(fb.flags&4),
                    mcu_calibrating=fb.calibrating, mcu_servo_debug=fb.servo_debugging,
                    mcu_seq=fb.seq, mcu_period_us=fb.period_us, mcu_work_us=fb.work_us,
                    mcu_overruns=fb.overruns, mcu_report_drops=fb.report_drops,
                    mcu_invalid_commands=fb.invalid_commands, mcu_command_seq=fb.command_seq,
                    mcu_command_age_us=fb.command_age_us, angles=fb.angles,
                    velocities=fb.velocities, targets=fb.targets, acc=fb.acc, gyro=fb.gyro,
                    acc_corrected=acc_corrected, gyro_corrected=gyro_corrected,
                    gravity=self.filtered['grav'] if self.filtered else None,
                    missing_joint_ids=[i for j,i in enumerate(MOTOR_IDS) if not fb.mask&(1<<j)])
            return result
