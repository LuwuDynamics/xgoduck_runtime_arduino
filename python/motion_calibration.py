"""Keep legacy software-center files without applying them to hardware centers.

The web and sketch calibrate hardware centers. A robot with nondefault
software zeros must calibrate all servos before the App enables motion.
Standing IMU calibration uses the upstream offset workflow and the App's
persistent data directory.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from app_paths import DATA
from controller import Controller
from rl_core import MOTOR_IDS
from wire import (PROTECTION_OVERCURRENT, PROTECTION_VOLTAGE, SERVO_CENTER_POS,
                  SERVO_READ_PROTECTION, SERVO_SET_PROTECTION_SWITCH, encode_servo,
                  encode_servo_protection_switch)
from runtime_gains import ServoParameterReader
from forward_avoidance import GuardedWalkingPolicy

ARM_CONFIRM_S = 1.
IMU_LOAD_ERROR = 'IMU 标定文件无效或为旧版。请在 9527 的 Control 页重新标定 IMU。'
PROTECTION_SWITCHES = {
    'set_voltage_protection': PROTECTION_VOLTAGE,
    'set_overcurrent_protection': PROTECTION_OVERCURRENT,
}


class AppController(Controller):
    def __init__(self, bridge, *, data_dir=None):
        data = Path(DATA if data_dir is None else data_dir)
        self.forward_avoidance = None
        super().__init__(bridge, imu_calibration_path=data / 'imu-calibration.json',
                         profile_path=data / 'robot_profile.json')
        self.servo_parameters = ServoParameterReader(self)
        self._forward_release = set()
        self._arm_deadline = None
        self._arm_failed = False
        self._center_lock = threading.Lock()
        self._center_path = data / 'hardware-centers.json'
        self._legacy_path = self._center_path.with_name('zero_pos.json')
        self._legacy_digest = None
        self._legacy_present = False
        self._needs_centering = False
        self._centered_ids = frozenset()
        try:
            raw = self._legacy_path.read_bytes()
        except FileNotFoundError:
            return
        except OSError:
            self._legacy_present = self._needs_centering = True
            self._legacy_digest = 'unreadable'
        else:
            self._legacy_present = True
            self._legacy_digest = hashlib.sha256(raw).hexdigest()
            try:
                old = json.loads(raw)
                zeros = old['zero_pos']
                valid = (isinstance(zeros, list) and len(zeros) == len(MOTOR_IDS)
                         and all(type(v) is int and 0 <= v <= 4095 for v in zeros)
                         and old.get('ids', MOTOR_IDS) == MOTOR_IDS)
                self._needs_centering = not valid or any(v != SERVO_CENTER_POS for v in zeros)
            except (TypeError, ValueError, KeyError):
                self._needs_centering = True
        if self._needs_centering:
            try:
                marker = json.loads(self._center_path.read_text())
                ids = marker['centered_ids']
                if (marker.get('version') == 1 and marker.get('encoder_center') == SERVO_CENTER_POS
                        and marker.get('legacy_sha256') == self._legacy_digest
                        and isinstance(ids, list) and all(type(i) is int and i in MOTOR_IDS for i in ids)):
                    self._centered_ids = frozenset(ids)
                    self._needs_centering = self._centered_ids != frozenset(MOTOR_IDS)
            except (OSError, TypeError, ValueError, KeyError):
                pass

    def _center_message(self):
        remaining = [sid for sid in MOTOR_IDS if sid not in self._centered_ids]
        return ('旧版软件零位不能直接用于当前硬件中点协议。请在 9527 的标定页按参考图'
                '完成 15 个舵机的统一标定；尚未完成的 ID：'
                + ', '.join(map(str, remaining)) + '。原零位文件已保留，不会自动套用。')

    def set_mode(self, mode):
        with self.lock:
            active = mode in ('hold', 'policy')
            if active and self._imu_load_failed:
                raise ValueError(IMU_LOAD_ERROR)
            if active and self._needs_centering:
                raise ValueError(self._center_message())
            same_mode = mode == self.mode
            needs_arm = active and (self.feedback is None or not self.feedback.enabled)
            if same_mode and needs_arm:
                self._require_feedback(0)
            result = super().set_mode(mode)
            self._arm_failed = False
            if needs_arm:
                if self._arm_deadline is None or not same_mode:
                    self._arm_deadline = time.monotonic() + ARM_CONFIRM_S
                    if same_mode:
                        self.generation += 1
                        self.twist, self.head, self.mouth = [0.] * 3, [0.] * 4, 0.
                    self.arm_pending = True
            else:
                self._arm_deadline = None
            return result

    def cancel_arming(self):
        with self.lock:
            if self._arm_deadline is not None and (not self.feedback or not self.feedback.enabled):
                self.set_mode('shadow')
                self._disarm_now()

    def _confirm_arm_locked(self):
        if self._arm_deadline is None:
            return
        if (self.mode not in ('hold', 'policy') or self.fault_hold or self.battery_phase != 'normal'
                or self.feedback and self.feedback.enabled):
            self._arm_deadline = None
            self.arm_pending = False
        elif time.monotonic() >= self._arm_deadline:
            self.cancel_arming()
            self._arm_failed = True
            self.last_error = 'STM32 未确认舵机使能，请重新点击「站起来」。'
        else:
            # Keep sending the existing measured-position ARM until feedback
            # confirms it. A following POLICY packet could replace a lost ARM.
            self.arm_pending = True

    def set_sitstand(self, action):
        with self.lock:
            if self._imu_load_failed:
                raise ValueError(IMU_LOAD_ERROR)
            if self._needs_centering:
                raise ValueError(self._center_message())
            return super().set_sitstand(action)

    def _remember_centers(self, ids):
        centered = self._centered_ids.union(ids)
        self._center_path.parent.mkdir(parents=True, exist_ok=True)
        marker = dict(version=1, encoder_center=SERVO_CENTER_POS,
                      legacy_sha256=self._legacy_digest, centered_ids=sorted(centered))
        fd, name = tempfile.mkstemp(prefix='.hardware-centers-', dir=self._center_path.parent)
        try:
            with os.fdopen(fd, 'w') as output:
                json.dump(marker, output, indent=2)
                output.write('\n')
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self._center_path)
        finally:
            Path(name).unlink(missing_ok=True)
        # A failed write never marks the migration complete in memory.
        self._centered_ids = centered
        self._needs_centering = self._needs_centering and centered != frozenset(MOTOR_IDS)

    def _record_centering(self, ids):
        try:
            self._remember_centers(ids)
        except OSError as exc:
            raise ValueError('舵机中点指令已执行，但校准记录保存失败；请检查板端存储后重新校准。') from exc

    def cal_center(self, index):
        with self._center_lock:
            reply = super().cal_center(index)
            self._record_centering((reply['id'],))
            return reply

    def cal_sitting(self, positions):
        with self._center_lock:
            reply = super().cal_sitting(positions)
            self._record_centering(MOTOR_IDS)
            return reply

    def servo_op(self, action, target_id=None, *args, **kwargs):
        if action == 'read_runtime_gains':
            return self.servo_parameters.read(target_id)
        if action == 'read_protection' or action in PROTECTION_SWITCHES:
            if type(target_id) is not int or not 0 <= target_id <= 253:
                raise ValueError('Servo ID must be between 0 and 253')
            if action == 'read_protection':
                op = SERVO_READ_PROTECTION
                payload = encode_servo(op, target_id, kp=0, kd=0)
            else:
                op = SERVO_SET_PROTECTION_SWITCH
                payload = encode_servo_protection_switch(
                    target_id, PROTECTION_SWITCHES[action], kwargs.get('protection_enabled'))
            with self.servo_op_lock:
                with self.lock:
                    self._require_servo_debug()
                return self._exchange_servo(op, target_id, payload)
        with self._center_lock:
            reply = super().servo_op(action, target_id, *args, **kwargs)
            sid = reply.get('target_id')
            if action == 'reset_mid' and reply.get('ok') and sid in MOTOR_IDS:
                self._record_centering((sid,))
            return reply

    def _install_model_bundle_locked(self, bundle):
        super()._install_model_bundle_locked(bundle)
        guard = getattr(self, 'forward_avoidance', None)
        if guard is not None:
            self.walk_policy = GuardedWalkingPolicy(self.walk_policy, guard)
            self.roller_policy = GuardedWalkingPolicy(self.roller_policy, guard)
            self.policy = self.roller_policy if self.roller_mode else self.walk_policy

    def attach_forward_avoidance(self, guard):
        # Installed before the controller worker starts; also re-applied on profile switch.
        if self.forward_avoidance is not None:
            raise ValueError('Forward avoidance is already attached')
        self.forward_avoidance = guard
        self.walk_policy = GuardedWalkingPolicy(self.walk_policy, guard)
        self.roller_policy = GuardedWalkingPolicy(self.roller_policy, guard)
        self.policy = self.roller_policy if self.roller_mode else self.walk_policy

    def _stop_forward_locked(self, decision):
        self.forward_avoidance.stopped(self.twist[0], self.input_source, decision)
        self._finish_roller_glide_locked('obstacle')
        self._forward_release.add(self.input_source)
        self.twist[0] = 0.
        self.generation += 1  # Drop an obsolete positive action still in ONNX.

    def command(self, twist=None, head=None, mouth=None, source='web', roller_release=False):
        with self.lock:
            result = super().command(twist, head, mouth, source, roller_release)
            if 'ignored' in result or twist is None or self.forward_avoidance is None:
                return result
            # A held joystick/key must return to neutral before forward travel
            # can resume. Voice cancellation sends zero and retires its job.
            if float(twist[0]) <= 0 and not roller_release and not result.get('roller_gliding'):
                self._forward_release.discard(source)
            elif self.mode == 'policy' and self.twist[0] > 0:
                decision = self.forward_avoidance.preview(self.twist[0])
                if source in self._forward_release:
                    self._finish_roller_glide_locked('obstacle')
                    self.twist[0] = 0.
                    return dict(result, roller_gliding=False, forward_blocked=True,
                                reason='前进已停止，请先松开方向键/摇杆，再重新发出前进指令。')
                if not decision['forward_ready']:
                    self._stop_forward_locked(decision)
                    return dict(result, roller_gliding=False, forward_blocked=True, reason=decision['blocking_reason'])
            return result

    def step(self):
        with self.lock:
            self._confirm_arm_locked()
            guard = self.forward_avoidance
            forward_glide = (self._roller_pose is not None
                             and self._roller_pose.phase == 'gliding'
                             and self._roller_pose.forward_stride)
            if guard is not None and self.mode == 'policy' and (self.twist[0] > 0 or forward_glide):
                decision = guard.preview(max(self.twist[0], 0.1 if forward_glide else 0.0))
                if not decision['forward_ready']:
                    self._stop_forward_locked(decision)
        # Do not hold the controller lock across ONNX or invert policy_lock.
        return super().step()

    def lease_status(self):
        with self.lock:
            result = super().lease_status()
            result['arming'] = self._arm_deadline is not None and result.get('enabled') is not True
            if self._imu_load_failed:
                result['last_error'] = IMU_LOAD_ERROR
        if self.forward_avoidance is not None:
            result['obstacle_avoidance'] = self.forward_avoidance.status()
        if self._needs_centering and not result['last_error']:
            result['last_error'] = self._center_message()
        return result

    def status(self):
        with self.lock:
            result = super().status()
            result['arming'] = self._arm_deadline is not None and result.get('enabled') is not True
            result['arm_failed'] = self._arm_failed
            imu = result['imu_calibration']
            imu_error = IMU_LOAD_ERROR if self._imu_load_failed else ''
            result['gravity_calibration'] = dict(
                state='invalid' if imu_error else 'loaded' if imu['calibrated'] else 'not_calibrated',
                file=str(self._imu_path), rotation_deg=None,
                acc_offset_ms2=imu['acc_offset_ms2'], gyro_zero_dps=imu['gyro_zero_dps'],
                calibrated_at=imu['calibrated_at'], measurement=imu['measurement'], error=imu_error)
            if imu['calibrated']:
                result['deployment']['gyro_zero_dps'] = list(imu['gyro_zero_dps'])
                if 'gyro_corrected' in result:
                    result['gravity_calibration']['corrected_gyro_dps'] = result['gyro_corrected']
            if imu_error:
                result['last_error'] = imu_error
        result['runtime_gains'] = self.servo_parameters.status()
        if self.forward_avoidance is not None:
            result['obstacle_avoidance'] = self.forward_avoidance.status()
            with self.lock:
                result['obstacle_avoidance']['awaiting_new_command_sources'] = sorted(self._forward_release)
        result['calibration'] = dict(mode='hardware_center', encoder_center=SERVO_CENTER_POS,
                                    legacy_software_file=self._legacy_present,
                                    requires_centering=self._needs_centering,
                                    centered_ids=sorted(self._centered_ids))
        if self._needs_centering and not result['last_error']:
            result['last_error'] = self._center_message()
        return result
