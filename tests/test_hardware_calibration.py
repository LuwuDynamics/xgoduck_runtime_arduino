"""Real stable controller/protocol, simulated MCU replies, no physical writes."""
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
import wire
from motion_calibration import AppController
from motion_access import MotionAccess
from rl_core import DEFAULT_DEG, MOTOR_IDS


class HardwareCalibrationTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name)
        self.legacy = self.data / 'zero_pos.json'
        self.legacy.write_text(json.dumps({'ids': MOTOR_IDS, 'zero_pos': [1800 + i * 7 for i in range(15)]}))
        self.original = self.legacy.read_bytes()
        self.reply_ok = True

    def controller(self, replies=None):
        bridge = Mock()
        c = AppController(bridge, data_dir=self.data)
        def notify(method, payload):
            if method != 'duck_cal':
                return
            _, seq, op, index = wire.CAL.unpack_from(payload)
            if op in (wire.CAL_CENTER_ONE, wire.CAL_CENTER_ALL, wire.CAL_SET_POSITIONS):
                # An old reply for the same joint cannot acknowledge this call.
                c.receive_cal_reply(wire.CAL_REPLY.pack(b'DQA1', seq - 1, index, 1))
                self.assertFalse(c.cal_reply_event.is_set())
                ok = next(replies) if replies is not None else self.reply_ok
                if ok is not None:
                    c.receive_cal_reply(wire.CAL_REPLY.pack(b'DQA1', seq, index, int(ok)))
        bridge.notify.side_effect = notify
        self.feedback(c)
        return c

    def feedback(self, c, flags=1, mask=wire.ALL_MASK):
        seq = c.received + 1
        raw = wire.STATE.pack(b'DQS1', 1, flags, mask,
            seq, seq * 10000, seq * 10000, c.seq, 0, 10000, 500, 0, 0, 0,
            0, 0, -16384, 0, 0, 0, *DEFAULT_DEG, *([0.] * 15), *DEFAULT_DEG)
        c.receive(raw)

    def test_sitting_calibration_confirms_both_phases_and_preserves_the_joint_order(self):
        c = self.controller()
        c.set_mode('calibrate')
        self.feedback(c, flags=9)
        c.bridge.notify.reset_mock()
        positions = [1024 + i * 17 for i in range(15)]
        self.assertEqual(c.cal_sitting(positions), {'ok': True, 'positions': positions})
        first, second = [call.args[1] for call in c.bridge.notify.call_args_list]
        self.assertEqual(wire.CAL.unpack(first), (b'DQL2', 1, wire.CAL_CENTER_ALL, 0xff))
        self.assertEqual(wire.CAL_POSITIONS.unpack(second), (b'DQL2', 2, wire.CAL_SET_POSITIONS, 0xff, *positions))
        self.assertFalse(any(c.cal_done))
        self.assertEqual(self.legacy.read_bytes(), self.original)
        self.assertFalse(c.status()['calibration']['requires_centering'])
        restarted = self.controller()
        self.assertEqual(restarted.status()['calibration']['centered_ids'], MOTOR_IDS)

    def test_sitting_calibration_never_continues_after_failed_centering(self):
        c = self.controller()
        c.set_mode('calibrate')
        self.feedback(c, flags=9)
        c.bridge.notify.reset_mock()
        self.reply_ok = False
        with patch('controller.SITTING_CALIBRATION_RETRY_DELAY_S', 0), self.assertRaisesRegex(
                ValueError, 'failed after 3 retries.*failed at 2048'):
            c.cal_sitting([2048] * 15)
        writes = [wire.CAL.unpack(call.args[1])[1:3] for call in c.bridge.notify.call_args_list]
        self.assertEqual(writes, [(seq, wire.CAL_CENTER_ALL) for seq in range(1, 5)])
        self.assertIsNone(c.cal_expected_index)
        self.assertTrue(c.status()['calibration']['requires_centering'])
        self.assertFalse((self.data / 'hardware-centers.json').exists())

    def test_sitting_calibration_retries_only_the_failed_phase_and_reports_progress(self):
        c = self.controller(iter([False, True, None, False, True]))
        c.set_mode('calibrate')
        self.feedback(c, flags=9)
        c.bridge.notify.reset_mock()
        progress = []

        def refresh_feedback(_delay):
            progress.append(c.status()['sitting_calibration']['retry'])
            self.assertIsNotNone(c.cal_expected_index)
            self.feedback(c, flags=9)

        with patch('controller.time.sleep', side_effect=refresh_feedback), patch(
                'controller.SITTING_CALIBRATION_ACK_TIMEOUT_S', 0):
            self.assertTrue(c.cal_sitting([2048] * 15)['ok'])
        writes = [wire.CAL.unpack_from(call.args[1])[1:3] for call in c.bridge.notify.call_args_list]
        self.assertEqual(writes, list(enumerate(
            [wire.CAL_CENTER_ALL] * 2 + [wire.CAL_SET_POSITIONS] * 3, 1)))
        self.assertEqual(progress, [1, 2, 3])
        self.assertNotIn('sitting_calibration', c.status())
        self.assertEqual(c.status()['calibration']['centered_ids'], MOTOR_IDS)

    def test_sitting_calibration_does_not_write_again_after_exit_during_retry_wait(self):
        c = self.controller(iter([False]))
        c.set_mode('calibrate')
        self.feedback(c, flags=9)
        c.bridge.notify.reset_mock()
        with patch('controller.time.sleep', side_effect=lambda _: c.set_mode('shadow')):
            with self.assertRaisesRegex(ValueError, 'calibration session changed'):
                c.cal_sitting([2048] * 15)
        ops = [wire.CAL.unpack_from(call.args[1])[2] for call in c.bridge.notify.call_args_list
               if call.args[0] == 'duck_cal']
        self.assertEqual(ops, [wire.CAL_CENTER_ALL, wire.CAL_EXIT])
        self.assertNotIn('sitting_calibration', c.status())
        self.assertFalse((self.data / 'hardware-centers.json').exists())

    def test_sitting_calibration_rejects_invalid_targets_and_loaded_or_missing_servos(self):
        c = self.controller()
        c.set_mode('calibrate')
        c.bridge.notify.reset_mock()
        self.feedback(c, flags=9)
        for positions in ([2048] * 14, [2048] * 14 + [4096], [2048] * 14 + [True]):
            with self.assertRaisesRegex(ValueError, '15 integer encoder positions'):
                c.cal_sitting(positions)
        self.feedback(c, flags=9, mask=wire.ALL_MASK ^ 1)
        with patch('controller.SITTING_CALIBRATION_RETRY_DELAY_S', 0), self.assertRaisesRegex(
                ValueError, 'failed after 3 retries.*15 servos must be online'):
            c.cal_sitting([2048] * 15)
        self.feedback(c, flags=9)
        c.cal_done[0] = True
        with self.assertRaisesRegex(ValueError, 'Unload all joints'):
            c.cal_sitting([2048] * 15)
        c.bridge.notify.assert_not_called()

    def test_nondefault_legacy_calibration_blocks_web_and_voice_arm_without_applying_offsets(self):
        c = self.controller()
        self.assertTrue(c.status()['calibration']['requires_centering'])
        for mode in ('hold', 'policy'):
            with self.assertRaisesRegex(ValueError, '统一标定'):
                c.set_mode(mode)
        for action in ('sit', 'stand'):
            with self.assertRaisesRegex(ValueError, '统一标定'):
                c.set_sitstand(action)
        self.assertEqual(c.mode, 'shadow')
        access = MotionAccess(c)
        access.heartbeat(101)
        with self.assertRaisesRegex(ValueError, '旧版软件零位'):
            access.start_action(kind='stand', session=101)
        c.receive_raw(wire.RAW.pack(b'DQR2', wire.ALL_MASK, 0, *([2047] * 15)))
        self.assertFalse(any(call.args[0] == 'duck_cal' for call in c.bridge.notify.call_args_list))
        self.assertEqual(self.legacy.read_bytes(), self.original)
        self.assertEqual(c.mode, 'shadow')

    def test_all_joint_acknowledgements_complete_migration_and_survive_restart(self):
        c = self.controller()
        c.set_mode('calibrate')
        for i, sid in enumerate(MOTOR_IDS):
            self.feedback(c)
            self.assertEqual(c.cal_center(i)['id'], sid)
            self.assertEqual(c.status()['calibration']['requires_centering'], i != 14)
        self.assertEqual(self.legacy.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE((self.data / 'hardware-centers.json').stat().st_mode), 0o600)
        c.set_mode('shadow')
        c.set_mode('policy')
        self.assertTrue(c.arm_pending)
        restarted = self.controller()
        self.assertFalse(restarted.status()['calibration']['requires_centering'])
        self.assertEqual(restarted.status()['calibration']['centered_ids'], MOTOR_IDS)

    def test_partial_calibration_resumes_but_changed_legacy_file_invalidates_marker(self):
        c = self.controller()
        c.set_mode('calibrate')
        c.cal_center(0)
        restarted = self.controller()
        self.assertEqual(restarted.status()['calibration']['centered_ids'], [10])
        self.assertTrue(restarted.status()['calibration']['requires_centering'])
        self.legacy.write_text(json.dumps({'zero_pos': [1900] * 15}))
        changed = self.controller()
        self.assertEqual(changed.status()['calibration']['centered_ids'], [])
        self.assertTrue(changed.status()['calibration']['requires_centering'])

    def test_failed_servo_acknowledgement_never_records_a_center(self):
        c = self.controller()
        c.set_mode('calibrate')
        self.reply_ok = False
        with self.assertRaisesRegex(ValueError, 'No servo replied'):
            c.cal_center(0)
        self.assertFalse((self.data / 'hardware-centers.json').exists())
        self.assertTrue(c.status()['calibration']['requires_centering'])

    def test_failed_last_marker_write_never_enables_motion_or_loses_legacy_file(self):
        c = self.controller()
        c.set_mode('calibrate')
        for i in range(14):
            self.feedback(c)
            c.cal_center(i)
        self.feedback(c)
        with patch('motion_calibration.os.replace', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(ValueError, '校准记录保存失败'):
                c.cal_center(14)
        self.assertTrue(c.status()['calibration']['requires_centering'])
        self.assertEqual(self.legacy.read_bytes(), self.original)
        self.assertEqual(list(self.data.glob('.hardware-centers-*')), [])

    def test_no_legacy_or_already_hardware_centered_robot_keeps_stable_workflow(self):
        for zeros in (None, [2047] * 15):
            if zeros is None:
                self.legacy.unlink()
            else:
                self.legacy.write_text(json.dumps({'zero_pos': zeros}))
            c = self.controller()
            self.assertFalse(c.status()['calibration']['requires_centering'])
            c.set_mode('hold')
            self.assertTrue(c.arm_pending)

    def test_invalid_legacy_and_marker_data_do_not_silently_allow_arm(self):
        for raw in ('not json', '[]', '{"zero_pos":[true]}', '{"zero_pos":null}'):
            self.legacy.write_text(raw)
            (self.data / 'hardware-centers.json').write_text('[]')
            c = self.controller()
            with self.assertRaisesRegex(ValueError, '旧版软件零位'):
                c.set_mode('policy')

    def test_invalid_joint_indices_cannot_write_a_migration_record(self):
        c = self.controller()
        c.set_mode('calibrate')
        for index in (-1, 15, True, 1.5, '1'):
            with self.assertRaises(ValueError):
                c.cal_center(index)
        self.assertFalse((self.data / 'hardware-centers.json').exists())

    def test_sitting_calibration_allows_out_of_range_encoder_while_blocking_arm(self):
        c = self.controller()
        c.set_mode('calibrate')
        bit31 = 1 << MOTOR_IDS.index(31)
        def send_out_of_range():
            seq = c.received + 1
            detail = wire.STATE_REPLY_DETAIL.pack(0, 0, bytes(15)) + wire.POSITION_FAULTS.pack(bit31)
            raw = wire.STATE.pack(b'DQS2', 3, 9, wire.ALL_MASK ^ bit31,
                seq, seq * 10000, seq * 10000, c.seq, 0, 10000, 500, 0, 0, 0,
                0, 0, -16384, 0, 0, 0, *DEFAULT_DEG, *([0.] * 15), *DEFAULT_DEG) + detail
            c.receive(raw)
        send_out_of_range()
        # Motion readiness stays strict: an out-of-range servo is never full_robot_ready.
        self.assertFalse(c.status()['full_robot_ready'])
        self.assertEqual(c.feedback.invalid_position_mask, bit31)
        # If Stage 1 fails to bring the broken encoder back into 0..4095, Stage 2 must refuse.
        with patch('controller.SITTING_CALIBRATION_RETRY_DELAY_S', 0), self.assertRaisesRegex(
                ValueError, 'failed after 3 retries.*15 servos must be online'):
            c.cal_sitting([2048] * 15)
        self.assertFalse((self.data / 'hardware-centers.json').exists())

        # Normal case: Stage 1 (CAL_CENTER_ALL) resets the encoder to 2048, so Stage 2 sees ALL_MASK and succeeds.
        send_out_of_range()
        orig_notify = c.bridge.notify.side_effect
        def notify_clearing_wrap(method, payload):
            if method == 'duck_cal' and wire.CAL.unpack_from(payload)[2] == wire.CAL_CENTER_ALL:
                self.feedback(c, flags=9, mask=wire.ALL_MASK)
            return orig_notify(method, payload)
        c.bridge.notify.side_effect = notify_clearing_wrap
        c.bridge.notify.reset_mock()
        positions = [2048] * 15
        self.assertEqual(c.cal_sitting(positions), {'ok': True, 'positions': positions})
        self.assertEqual(len(c.bridge.notify.call_args_list), 2)

    @unittest.skipUnless(shutil.which('c++'), 'A host C++ compiler is required')
    def test_mcu_calibration_accepts_invalid_position_reply_only_in_cal_mode(self):
        sketch = (ROOT / 'sketch/sketch.ino').read_text()
        bus = (ROOT / 'sketch/scs_bus.h').read_text()
        parser_src = bus[:bus.index('static void waitServoReply(')].replace('#pragma once', '', 1)
        cal_src = sketch[sketch.index('static void fillRawPacket('):sketch.index('static void advanceBatchCalibration(')]
        harness = r'''
#include <cassert>
#include <cstdint>
#include <cstring>
#include <deque>
#include <vector>
#include "duck_config.h"
#include "protocol.h"

struct k_mutex {};
struct k_mutex motorsMu, hostMu;
constexpr int K_FOREVER = -1;
void k_mutex_lock(struct k_mutex*, int) {}
void k_mutex_unlock(struct k_mutex*) {}
uint32_t clockUs = 1000;
uint32_t micros() { return clockUs; }
void k_msleep(int) {}

struct FakeSerial {
  std::deque<uint8_t> rx;
  int available() const { return (int)rx.size(); }
  int read() { uint8_t b = rx.front(); rx.pop_front(); return b; }
  void write(const uint8_t*, size_t) {}
  void flush() {}
} Serial1;

Motor motors[NUM_MOTORS];
''' + parser_src + r'''
static HostBusMode hostMode = HOST_NORMAL;
static bool rawNotifyEveryTick = false;
static uint8_t calIndex = 0xFF, calMidCount = 0;
static uint32_t calSeq = 0, calNextUs = 0;
static uint16_t calHeldMask = 0;
static CalPositionsPacket calBatch = {};
static uint8_t calBatchIndex = 0;
static uint32_t calBatchNextUs = 0;
static constexpr uint32_t CAL_BATCH_INTERVAL_US = 100000;
static CalReplyPacket calReply = {};
static bool calReplyReady = false;
''' + cal_src + r'''
static void pushStatusReply(uint8_t id, uint16_t pos, bool corruptChecksum = false) {
  uint8_t frame[12] = {0xFF, 0xFF, id, 8, 0, (uint8_t)(pos & 0xFF), (uint8_t)(pos >> 8), 0, 0, 0, 0, 0};
  uint8_t sum = 0;
  for (int i = 2; i <= 10; ++i) sum = (uint8_t)(sum + frame[i]);
  frame[11] = corruptChecksum ? (uint8_t)(sum) : (uint8_t)~sum;
  for (uint8_t b : frame) Serial1.rx.push_back(b);
}

int main() {
  for (int i = 0; i < NUM_MOTORS; ++i) { motors[i] = {}; motors[i].id = MOTOR_IDS[i]; motors[i].sign = 1; }
  // 14 servos report valid 2048; ID 31 (index 11) reports sign-magnitude negative 0x812C (33068 > 4095).
  const uint16_t bit31 = (uint16_t)(1u << 11);
  beginStateRead();
  for (int i = 0; i < NUM_MOTORS; ++i) {
    pushStatusReply(MOTOR_IDS[i], i == 11 ? 0x812Cu : 2048u);
  }
  parseServoRx();
  collectingStateReplies = false;
  assert(servoRxMask == (uint16_t)(0x7FFFu ^ bit31));
  assert(servoReplyDetail.invalidPositionMask == bit31);
  assert(servoCalibrationMask() == 0x7FFFu);

  // In HOST_NORMAL, RawPacket keeps strict servoRxMask.
  RawPacket raw = {};
  hostMode = HOST_NORMAL;
  fillRawPacket(raw);
  assert(raw.mask == (uint16_t)(0x7FFFu ^ bit31));

  // In HOST_CAL, RawPacket exposes servoCalibrationMask and both single/batch cal accept.
  hostMode = HOST_CAL;
  fillRawPacket(raw);
  assert(raw.mask == 0x7FFFu);

  CalPositionsPacket req = {};
  req.command.seq = 1; req.command.op = CAL_CENTER_ONE; req.command.index = 11;
  calReplyReady = false;
  applyCalOp(req);
  assert(!calReplyReady && calIndex == 11);
  calIndex = 0xFF;

  req = {};
  req.command.seq = 2; req.command.op = CAL_CENTER_ALL; req.command.index = CAL_ALL_JOINTS;
  calReplyReady = false;
  applyCalOp(req);
  assert(!calReplyReady && calBatch.command.op == CAL_CENTER_ALL);
  calBatch = {};

  // Stage 2 (CAL_SET_POSITIONS) must reject if invalidPositionMask was NOT cleared by Stage 1.
  req = {};
  req.command.seq = 20; req.command.op = CAL_SET_POSITIONS; req.command.index = CAL_ALL_JOINTS;
  calReplyReady = false;
  applyCalOp(req);
  assert(calReplyReady && calReply.ok == 0);

  // A bad-checksum or truly missing servo must still be rejected in HOST_CAL.
  beginStateRead();
  for (int i = 0; i < NUM_MOTORS; ++i) {
    pushStatusReply(MOTOR_IDS[i], 2048u, i == 11);
  }
  parseServoRx();
  collectingStateReplies = false;
  assert(servoCalibrationMask() == (uint16_t)(0x7FFFu ^ bit31));
  fillRawPacket(raw);
  assert(raw.mask == (uint16_t)(0x7FFFu ^ bit31));
  req = {};
  req.command.seq = 3; req.command.op = CAL_CENTER_ONE; req.command.index = 11;
  calReplyReady = false;
  applyCalOp(req);
  assert(calReplyReady && calReply.ok == 0);
  req = {};
  req.command.seq = 4; req.command.op = CAL_CENTER_ALL; req.command.index = CAL_ALL_JOINTS;
  calReplyReady = false;
  applyCalOp(req);
  assert(calReplyReady && calReply.ok == 0);
  return 0;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'Arduino.h').write_text('#pragma once\n#include <stdint.h>\n')
            src = Path(directory) / 'cal_mcu_test.cpp'
            exe = Path(directory) / 'cal_mcu_test'
            src.write_text(harness)
            subprocess.run(['c++', '-std=c++17', '-I', directory, '-I', str(ROOT / 'sketch'), str(src), '-o', str(exe)], check=True)
            subprocess.run([str(exe)], check=True)


if __name__ == '__main__':
    unittest.main()
