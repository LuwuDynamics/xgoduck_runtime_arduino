"""Version 1 binary payloads carried by official Arduino Bridge MessagePack RPC."""
from dataclasses import dataclass
import math
import struct

STATE = struct.Struct('<4sBBH10I6h45f')
STATE_REPLY_DETAIL = struct.Struct('<HH15s')
POSITION_FAULTS = struct.Struct('<H')
NO_SERVO_ERRORS = bytes(15)
DIAGNOSTIC = struct.Struct('<4s16I')
DIAGNOSTIC_V2 = struct.Struct('<4s17I')
VOLTAGE = struct.Struct('<4sIIH15B')
COMMAND = struct.Struct('<4sIIIBBH15f')
CAL = struct.Struct('<4sIBB')
CAL_POSITIONS = struct.Struct('<4sIBB15H')
CAL_REPLY = struct.Struct('<4sIBB')
SERVO = struct.Struct('<4sBBBBBBH')
RAW = struct.Struct('<4sHH15H')
SERVO_REPLY = struct.Struct('<4sBBBBHHBB')
IMU_COD_REQUEST = struct.Struct('<4sBBH3H')
IMU_COD_PACKET = struct.Struct('<4sBBBBBBBB3BB6sH3HH')
IMU_COD_STATUS, IMU_COD_RUN, IMU_COD_APPLY = range(3)
ALL_MASK = 0x7fff  # hardware order: 10..14,20..24,30..34
IMU_STALE_S = 0.5  # Mirrored by protocol.h IMU_STALE_US.
DISARM, ARM, POLICY, HOLD = range(4)

CAL_ENTER, CAL_EXIT, CAL_CENTER_ONE, CAL_CENTER_ALL, CAL_SET_POSITIONS = range(5)
CAL_ALL_JOINTS = 0xff
SERVO_CENTER_POS = 2047
CAL_HOLD_POS = 2048
SERVO_ENTER, SERVO_EXIT, SERVO_UNLOCK, SERVO_SET_ID = range(4)
SERVO_SET_PERM_KP_KD, SERVO_READ, SERVO_PING, SERVO_RESET_MID = range(5, 9)
SERVO_SET_PROTECTION = 9
SERVO_SET_PROTECTION_CURRENT = 10
SERVO_APPLY_RUN_GAINS = 11  # Retired fixed profile; never sent or accepted.
SERVO_READ_RUN_GAINS = 12
SERVO_TEST_START, SERVO_TEST_MOVE, SERVO_TEST_STOP = range(13, 16)
SERVO_READ_PROTECTION = 16
SERVO_SET_PROTECTION_SWITCH = 17
SERVO_INIT_ID_PROTECTION = 18
SERVO_TEST_OFFSET_DEG = 30
SERVO_TEST_OFFSET_BIAS = 10
SERVO_TEST_OPS = (SERVO_TEST_START, SERVO_TEST_MOVE, SERVO_TEST_STOP)
BROADCAST_ID = 254
PROTECTION_CURRENT_UNIT_A = 0.0065
PROTECTION_VOLTAGE, PROTECTION_OVERHEAT, PROTECTION_OVERCURRENT = 0x01, 0x04, 0x08
PROTECTION_DISABLED, PROTECTION_ENABLED = PROTECTION_OVERHEAT, 0x0D
SERVO_OPS = (SERVO_ENTER, SERVO_EXIT, SERVO_UNLOCK, SERVO_SET_ID,
             SERVO_SET_PERM_KP_KD, SERVO_READ, SERVO_PING, SERVO_RESET_MID,
             SERVO_SET_PROTECTION, SERVO_SET_PROTECTION_CURRENT,
             SERVO_READ_RUN_GAINS, *SERVO_TEST_OPS, SERVO_READ_PROTECTION, SERVO_SET_PROTECTION_SWITCH,
             SERVO_INIT_ID_PROTECTION)

assert STATE.size == 240
assert DIAGNOSTIC.size == 68
assert VOLTAGE.size == 29
assert COMMAND.size == 80
assert CAL.size == 10
assert CAL_POSITIONS.size == 40
assert CAL_REPLY.size == 10
assert SERVO.size == 12
assert RAW.size == 38
assert SERVO_REPLY.size == 14
assert IMU_COD_REQUEST.size == 14
assert IMU_COD_PACKET.size == 32

@dataclass(frozen=True)
class Feedback:
    flags: int
    mask: int
    seq: int
    sample_us: int
    imu_us: int
    command_seq: int
    command_age_us: int
    period_us: int
    work_us: int
    overruns: int
    report_drops: int
    invalid_commands: int
    acc: tuple
    gyro: tuple
    angles: tuple
    velocities: tuple
    targets: tuple
    servo_errors: bytes | None = None  # None for firmware without reply diagnostics.
    bad_checksum_mask: int = 0
    unexpected_length_mask: int = 0
    invalid_position_mask: int = 0

    @property
    def imu_ok(self):
        return bool(self.flags & 1)

    @property
    def enabled(self):
        return bool(self.flags & 2)

    @property
    def calibrating(self):
        return bool(self.flags & 8)

    @property
    def servo_debugging(self):
        return bool(self.flags & 16)

def decode_state(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) < STATE.size:
        raise ValueError('incomplete state')
    x = STATE.unpack_from(data)
    checksum = length = invalid_position = 0
    acc_lsb_per_g = 16384
    if x[:2] == (b'DQS1', 1) and len(data) == STATE.size:
        errors = None
    elif x[:2] in ((b'DQS2', 2), (b'DQS2', 3)) and len(data) == STATE.size and x[3] == ALL_MASK:
        errors = NO_SERVO_ERRORS
        if x[1] == 3:
            acc_lsb_per_g = 4096
    elif x[:2] in ((b'DQS2', 2), (b'DQS2', 3)) and len(data) - STATE.size in (
            STATE_REPLY_DETAIL.size, STATE_REPLY_DETAIL.size + POSITION_FAULTS.size):
        checksum, length, errors = STATE_REPLY_DETAIL.unpack_from(data, STATE.size)
        if len(data) > STATE.size + STATE_REPLY_DETAIL.size:
            invalid_position, = POSITION_FAULTS.unpack_from(data, STATE.size + STATE_REPLY_DETAIL.size)
        if x[1] == 3:
            acc_lsb_per_g = 4096
    else:
        raise ValueError('invalid state ABI')
    if (x[3] | checksum | length | invalid_position) & ~ALL_MASK:
        raise ValueError('invalid state ABI')
    if not all(math.isfinite(v) for v in x[20:]):
        raise ValueError('non-finite state')
    return Feedback(x[2], x[3], *x[4:14], tuple(v*9.8/acc_lsb_per_g for v in x[14:17]),
                    tuple(v/32 for v in x[17:20]), tuple(x[20:35]),
                    tuple(x[35:50]), tuple(x[50:65]), errors, checksum, length, invalid_position)

def decode_diagnostics(data):
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError('invalid diagnostic ABI')
    if len(data) == DIAGNOSTIC.size and data[:4] == b'DQD1':
        values = DIAGNOSTIC.unpack(data)
    elif len(data) == DIAGNOSTIC_V2.size and data[:4] == b'DQD2':
        values = DIAGNOSTIC_V2.unpack(data)
    else:
        raise ValueError('invalid diagnostic ABI')
    names = ('bridge_state', 'bridge_attempts', 'bridge_failures', 'notify_drops',
             'imu_seq', 'imu_us', 'imu_period_us', 'imu_work_us', 'imu_overruns',
             'imu_errors', 'imu_init_attempts', 'servo_writes', 'servo_reads',
             'servo_wait_us', 'reconnects', 'bridge_ready_us', 'servo_bus_voltage_mv')
    return dict(zip(names, values[1:]))


def decode_voltage(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) != VOLTAGE.size:
        raise ValueError('expected 29-byte voltage report')
    magic, seq, sample_us, mask, *raw = VOLTAGE.unpack(data)
    if magic != b'DQV1' or mask & ~ALL_MASK:
        raise ValueError('invalid voltage ABI')
    return dict(seq=seq, sample_us=sample_us, mask=mask,
                volts=[v/10.0 if mask & (1 << i) and v else None for i, v in enumerate(raw)])

def encode_command(seq, sample_us, mode, targets, ttl_us=0):
    if mode not in range(4):
        raise ValueError('invalid command mode/mask')
    if len(targets) != 15 or not all(math.isfinite(v) for v in targets):
        raise ValueError('15 finite targets required')
    # Legacy ABI field, ignored by the MCU; movement commands do not expire.
    if not isinstance(ttl_us, int) or not 0 <= ttl_us <= 0xffffffff:
        raise ValueError('invalid legacy command lifetime field')
    return COMMAND.pack(b'DQC1', seq & 0xffffffff, sample_us & 0xffffffff,
                        ttl_us, mode, 0, 0, *targets)

def encode_cal(op, index=0, seq=0):
    if op not in (CAL_ENTER, CAL_EXIT, CAL_CENTER_ONE, CAL_CENTER_ALL):
        raise ValueError('invalid cal op')
    if op == CAL_CENTER_ALL:
        return CAL.pack(b'DQL2', seq & 0xffffffff, op, CAL_ALL_JOINTS)
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < 15:
        raise ValueError('joint index out of range')
    return CAL.pack(b'DQL2', seq & 0xffffffff, op, index)

def encode_cal_positions(positions, seq):
    if (len(positions) != 15 or
            any(type(value) is not int or not 0 <= value <= 4095 for value in positions)):
        raise ValueError('Calibration requires 15 integer encoder positions in 0–4095')
    return CAL_POSITIONS.pack(b'DQL2', seq & 0xffffffff, CAL_SET_POSITIONS, CAL_ALL_JOINTS, *positions)

def decode_cal_reply(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) != CAL_REPLY.size:
        raise ValueError('expected 10-byte calibration reply')
    magic, seq, index, ok = CAL_REPLY.unpack(data)
    if magic != b'DQA1' or (index >= 15 and index != CAL_ALL_JOINTS) or ok not in (0, 1):
        raise ValueError('invalid calibration reply ABI')
    return {'seq': seq, 'index': index, 'ok': bool(ok)}

def encode_servo(op, target_id, new_id=0, kp=5, kd=20, *, protection_flags=0, protection_current_raw=0):
    if op not in SERVO_OPS:
        raise ValueError('invalid servo op')
    if op in (SERVO_SET_PROTECTION, SERVO_SET_PROTECTION_CURRENT):
        if target_id != BROADCAST_ID:
            raise ValueError('protection settings must broadcast')
        if (not isinstance(protection_current_raw, int) or isinstance(protection_current_raw, bool)
                or not 0 <= protection_current_raw <= 65535):
            raise ValueError('protection current out of range')
        if op == SERVO_SET_PROTECTION:
            if protection_flags not in (PROTECTION_DISABLED, PROTECTION_ENABLED) or protection_current_raw:
                raise ValueError('protection switch cannot set current')
        elif protection_flags:
            raise ValueError('protection current cannot change the switch')
        return SERVO.pack(b'DQV2', op, BROADCAST_ID, 0, 0, 0, protection_flags, protection_current_raw)
    if not 0 <= int(target_id) <= 253:
        raise ValueError('invalid target id')
    if op == SERVO_SET_ID and not 0 <= int(new_id) <= 253:
        raise ValueError('invalid new id')
    return SERVO.pack(b'DQV2', op, int(target_id) & 0xff, int(new_id) & 0xff,
                      int(kp) & 0xff, int(kd) & 0xff, 0, 0)

def encode_servo_protection(enabled):
    if not isinstance(enabled, bool):
        raise ValueError('protection_enabled must be true or false')
    flags = PROTECTION_ENABLED if enabled else PROTECTION_DISABLED
    return encode_servo(SERVO_SET_PROTECTION, BROADCAST_ID, protection_flags=flags)

def encode_servo_protection_switch(target_id, mask, enabled):
    if type(target_id) is not int or not 0 <= target_id <= 253:
        raise ValueError('Servo ID must be between 0 and 253')
    if mask not in (PROTECTION_VOLTAGE, PROTECTION_OVERCURRENT):
        raise ValueError('invalid protection switch')
    if not isinstance(enabled, bool):
        raise ValueError('protection_enabled must be true or false')
    return SERVO.pack(b'DQV2', SERVO_SET_PROTECTION_SWITCH, target_id, mask, 0, 0, mask if enabled else 0, 0)

def encode_servo_test(op, target_id, session, offset_deg=0):
    if op not in SERVO_TEST_OPS or type(target_id) is not int or not 0 <= target_id <= 253:
        raise ValueError('invalid servo test operation')
    if type(session) is not int or not 1 <= session <= 65535:
        raise ValueError('invalid servo test session')
    if (type(offset_deg) is not int or abs(offset_deg) > SERVO_TEST_OFFSET_DEG
            or (op != SERVO_TEST_MOVE and offset_deg != 0)):
        raise ValueError('invalid servo test angle')
    # Keep the original encoding at ±10°. Lower angles extend into the signed byte range.
    offset = (offset_deg + SERVO_TEST_OFFSET_BIAS) & 0xff if op == SERVO_TEST_MOVE else 0
    return SERVO.pack(b'DQV2', op, target_id, offset, 0, 0, 0, session)

def encode_servo_protection_current(current_a):
    if isinstance(current_a, bool):
        raise ValueError('protection current must be amperes')
    current = float(current_a)
    if not math.isfinite(current) or not 0 <= current <= 65535 * PROTECTION_CURRENT_UNIT_A:
        raise ValueError('protection current out of range')
    raw = round(current / PROTECTION_CURRENT_UNIT_A)
    return encode_servo(SERVO_SET_PROTECTION_CURRENT, BROADCAST_ID, protection_current_raw=raw)

def decode_raw(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) != RAW.size:
        raise ValueError('expected 38-byte raw')
    x = RAW.unpack(data)
    if x[0] != b'DQR2' or (x[1] | x[2]) & ~ALL_MASK:
        raise ValueError('invalid raw ABI')
    return {'mask': x[1], 'held_mask': x[2], 'pos': list(x[3:18])}

def decode_servo_reply(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) != SERVO_REPLY.size:
        raise ValueError('expected 14-byte servo reply')
    x = SERVO_REPLY.unpack(data)
    if x[0] != b'DQS3' or x[1] not in SERVO_OPS or x[3] not in (0, 1):
        raise ValueError('invalid servo reply ABI')
    if x[1] == SERVO_SET_PROTECTION:
        if x[2] != BROADCAST_ID or x[5] or (x[3] and x[4] not in (PROTECTION_DISABLED, PROTECTION_ENABLED)):
            raise ValueError('invalid protection reply ABI')
        return {'op': x[1], 'target_id': x[2], 'ok': bool(x[3]), 'broadcast': True,
                'protection_enabled': x[4] == PROTECTION_ENABLED,
                'protection_flags': x[4]}
    if x[1] == SERVO_SET_PROTECTION_CURRENT:
        if x[2] != BROADCAST_ID or x[4]:
            raise ValueError('invalid protection current reply ABI')
        return {'op': x[1], 'target_id': x[2], 'ok': bool(x[3]), 'broadcast': True,
                'current_raw': x[5], 'current_a': x[5] * PROTECTION_CURRENT_UNIT_A}
    if x[2] > 253:
        raise ValueError('invalid servo reply ID')
    if x[1] in (SERVO_READ_PROTECTION, SERVO_SET_PROTECTION_SWITCH, SERVO_INIT_ID_PROTECTION):
        return {'op': x[1], 'target_id': x[2], 'ok': bool(x[3]),
                'protection_flags': x[4], 'voltage_protection': bool(x[4] & PROTECTION_VOLTAGE),
                'overcurrent_protection': bool(x[4] & PROTECTION_OVERCURRENT),
                'current_raw': x[5], 'current_a': x[5] * PROTECTION_CURRENT_UNIT_A}
    if x[1] in SERVO_TEST_OPS:
        reply = {'op': x[1], 'target_id': x[2], 'ok': bool(x[3]), 'raw_pos': x[5], 'session': x[6]}
        if x[1] == SERVO_TEST_STOP:
            reply['torque_off'] = bool(x[3] and x[4] == 1)
        # A guarded start advertises the limits. A rejected move reports the one that ended the test.
        if (x[1] == SERVO_TEST_START and x[3]) or (x[1] == SERVO_TEST_MOVE and not x[3]):
            if x[4]:
                reply['feedback_limit'] = x[4]
            if x[8]:
                reply['idle_timeout_s'] = x[8]
        if x[1] == SERVO_TEST_START and x[3] and x[7]:
            reply['offset_limit_deg'] = x[7]
        return reply
    return {'op': x[1], 'target_id': x[2], 'ok': bool(x[3]),
            'raw_pos': None if (x[1] == SERVO_READ and (x[4] & 1)) else x[5],
            'center_pos': x[6], 'kp': x[7], 'kd': x[8]}

def encode_imu_cod(op, seq=0, gains=(0, 0, 0)):
    if op not in (IMU_COD_STATUS, IMU_COD_RUN, IMU_COD_APPLY):
        raise ValueError('invalid IMU COD op')
    if (not isinstance(gains, (list, tuple)) or len(gains) != 3 or
            any(type(v) is not int or not 0 <= v <= 0xffff for v in gains)):
        raise ValueError('IMU COD gains must be three uint16 integers')
    return IMU_COD_REQUEST.pack(b'DCQ1', op, 0, seq & 0xffff, *gains)


def decode_imu_cod(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) != IMU_COD_PACKET.size:
        raise ValueError('expected 32-byte IMU COD packet')
    x = IMU_COD_PACKET.unpack(data)
    if x[0] != b'DCI1' or x[1] != 1 or x[2] not in (IMU_COD_STATUS, IMU_COD_RUN, IMU_COD_APPLY):
        raise ValueError('invalid IMU COD ABI')
    return {
        'op': x[2],
        'ok': bool(x[3]),
        'busy': bool(x[4]),
        'cod_applied': bool(x[5]),
        'cod_status': x[6],
        'rev_id': x[7],
        'fw_ver': f'{x[9]}.{x[10]}.{x[11]}',
        'usid': x[13].hex(),
        'cod_ms': x[14],
        'gains': [x[15], x[16], x[17]],
        'seq': x[18],
    }


def elapsed_us(now, before):
    return (now-before) & 0xffffffff
