#pragma once

#include <Wire.h>
#include <string.h>
#include "protocol.h"

// QMI8658A on Wire (D20/SDA, D21/SCL). Probe 0x6A, then 0x6B. WHO_AM_I is 0x05.
// Mounting axes are applied below. Do not log on the Bridge UART.

static const uint8_t QMI8658_REG_WHO_AM_I = 0x00;
static const uint8_t QMI8658_REG_REV_ID = 0x01;
static const uint8_t QMI8658_WHO_AM_I_VALUE = 0x05;
static const uint8_t QMI8658_REG_CTRL1 = 0x02;
static const uint8_t QMI8658_REG_CTRL2 = 0x03;
static const uint8_t QMI8658_REG_CTRL3 = 0x04;
static const uint8_t QMI8658_REG_CTRL5 = 0x06;
static const uint8_t QMI8658_REG_CTRL7 = 0x08;
static const uint8_t QMI8658_REG_CTRL8 = 0x09;
static const uint8_t QMI8658_REG_CTRL9 = 0x0A;
static const uint8_t QMI8658_REG_CAL1_L = 0x0B;
static const uint8_t QMI8658_REG_STATUSINT = 0x2D;
static const uint8_t QMI8658_REG_ACC_X_L = 0x35;
static const uint8_t QMI8658_REG_COD_STATUS = 0x46;
static const uint8_t QMI8658_REG_FW_VER = 0x49;
static const uint8_t QMI8658_REG_DVX_L = 0x51;
static const uint8_t QMI8658_REG_RESET = 0x60;

static const uint8_t QMI8658_CTRL9_CMD_ACK = 0x00;
static const uint8_t QMI8658_CTRL9_CMD_AHB_CLOCK_GATING = 0x12;
static const uint8_t QMI8658_CTRL9_CMD_ON_DEMAND_CAL = 0xA2;
static const uint8_t QMI8658_CTRL9_CMD_APPLY_GYRO_GAINS = 0xAA;

static const uint8_t QMI8658_I2C_ADDRS[2] = {0x6A, 0x6B};

static uint8_t qmiAddr = 0;

struct ImuSample {
  uint8_t ok;
  int16_t accRaw[3];
  int16_t gyroRaw[3];
};

struct ImuSnapshot {
  ImuSample sample;
  uint32_t seq, sampleUs, periodUs, workUs, overruns, errors, initAttempts;
  uint32_t zeroResets;
};

struct ImuCodState {
  uint8_t revId;
  uint8_t fwVer[3];
  uint8_t usid[6];
  uint8_t codApplied;
  uint8_t codStatus;
  uint16_t codMs;
  uint16_t gains[3];
  uint8_t savedGainsValid;
  uint16_t savedGains[3];
};

static ImuSample imu = {};
static ImuCodState imuCod = {};

static void qmiFillCodPacket(ImuCodPacket &pkt, uint8_t op, uint8_t ok, uint8_t busy, uint16_t seq) {
  pkt = {};
  memcpy(pkt.magic, "DCI1", 4);
  pkt.version = 1;
  pkt.op = op;
  pkt.ok = ok;
  pkt.busy = busy;
  pkt.codApplied = imuCod.codApplied;
  pkt.codStatus = imuCod.codStatus;
  pkt.revId = imuCod.revId;
  memcpy(pkt.fwVer, imuCod.fwVer, sizeof(pkt.fwVer));
  memcpy(pkt.usid, imuCod.usid, sizeof(pkt.usid));
  pkt.codMs = imuCod.codMs;
  memcpy(pkt.gains, imuCod.gains, sizeof(pkt.gains));
  pkt.seq = seq;
}

static bool qmiWrite(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(qmiAddr);
  Wire.write(reg);
  Wire.write(value);
  return Wire.endTransmission() == 0;
}

static bool qmiRead(uint8_t reg, uint8_t *buf, uint8_t len) {
  Wire.beginTransmission(qmiAddr);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) {
    return false;
  }
  uint8_t got = (uint8_t)Wire.requestFrom((int)qmiAddr, (int)len);
  if (got != len) {
    return false;
  }
  for (uint8_t i = 0; i < len; i++) {
    buf[i] = (uint8_t)Wire.read();
  }
  return true;
}

// QMI8658A Section 5.10.4 WCtrl9 handshake using STATUSINT.bit7 (CTRL8.bit7 = 1).
static bool qmiCtrl9Command(uint8_t cmd, uint16_t timeoutMs = 50, uint16_t pollMs = 1) {
  if (!qmiWrite(QMI8658_REG_CTRL9, cmd)) {
    return false;
  }
  uint8_t statusInt = 0;
  bool done = false;
  const uint16_t stepMs = pollMs ? pollMs : 1;
  const uint16_t maxLoops = (uint16_t)((timeoutMs + stepMs - 1) / stepMs);
  for (uint16_t i = 0; i < maxLoops; ++i) {
    if (!qmiRead(QMI8658_REG_STATUSINT, &statusInt, 1)) {
      return false;
    }
    if (statusInt & 0x80) {
      done = true;
      break;
    }
    delay(stepMs);
  }
  if (!done) {
    return false;
  }
  if (!qmiWrite(QMI8658_REG_CTRL9, QMI8658_CTRL9_CMD_ACK)) {
    return false;
  }
  for (uint8_t i = 0; i < 50; ++i) {
    if (!qmiRead(QMI8658_REG_STATUSINT, &statusInt, 1)) {
      return false;
    }
    if ((statusInt & 0x80) == 0) {
      return true;
    }
    delay(1);
  }
  return false;
}

// Configure 6DOF +-8 g / +-1024 dps / 24.2 Hz LPF / SyncSample locking and verify.
static bool qmiConfigureAndEnableSensors() {
  // CTRL1=0x40: ADDR_AI=1, BE=0 (little-endian), high-speed osc on.
  // CTRL8=0x80: use STATUSINT.bit7 for CTRL9 handshake.
  // Section 13.2.1: disable internal AHB clock gating for I2C SyncSample locking.
  if (!qmiWrite(QMI8658_REG_CTRL7, 0x00) ||
      !qmiWrite(QMI8658_REG_CTRL1, 0x40) ||
      !qmiWrite(QMI8658_REG_CTRL8, 0x80) ||
      !qmiWrite(QMI8658_REG_CAL1_L, 0x01) ||
      !qmiCtrl9Command(QMI8658_CTRL9_CMD_AHB_CLOCK_GATING)) {
    return false;
  }
  // CTRL2=0x24: +-8 g (4096 LSB/g), 6DOF ODR=448.4 Hz (code 4).
  // CTRL3=0x64: +-1024 dps (32 LSB/dps), ODR=448.4 Hz (code 4).
  // CTRL5=0x55: enable accel + gyro LPF mode 10 (5.39% of 448.4 Hz = 24.2 Hz).
  // CTRL7=0x83: SyncSample=1 (Locking Mechanism) + accel + gyro enabled.
  if (!qmiWrite(QMI8658_REG_CTRL2, 0x24) ||
      !qmiWrite(QMI8658_REG_CTRL3, 0x64) ||
      !qmiWrite(QMI8658_REG_CTRL5, 0x55) ||
      !qmiWrite(QMI8658_REG_CTRL7, 0x83)) {
    return false;
  }
  delay(250);
  uint8_t config[8];
  if (!qmiRead(QMI8658_REG_CTRL1, config, sizeof(config)) || config[0]!=0x40 ||
      config[1]!=0x24 || config[2]!=0x64 || config[4]!=0x55 || config[6]!=0x83 ||
      config[7]!=0x80) {
    return false;
  }
  return true;
}

// Section 14.4: Restore saved Gyro-X/Y/Z gains via CTRL_CMD_APPLY_GYRO_GAINS (0xAA).
// Caller must have CTRL7=0x00, CTRL1=0x40, CTRL8=0x80 and AHB clock gating enabled.
static bool qmiApplyGyroGainsInternal(const uint16_t gains[3]) {
  for (uint8_t i = 0; i < 3; ++i) {
    const uint8_t regL = (uint8_t)(QMI8658_REG_CAL1_L + i * 2);
    if (!qmiWrite(regL, (uint8_t)(gains[i] & 0xFF)) ||
        !qmiWrite((uint8_t)(regL + 1), (uint8_t)(gains[i] >> 8))) {
      return false;
    }
  }
  if (!qmiCtrl9Command(QMI8658_CTRL9_CMD_APPLY_GYRO_GAINS, 200, 2)) {
    return false;
  }
  imuCod.codApplied = 1;
  imuCod.codStatus = 0x00;
  memcpy(imuCod.gains, gains, sizeof(imuCod.gains));
  memcpy(imuCod.savedGains, gains, sizeof(imuCod.savedGains));
  imuCod.savedGainsValid = 1;
  return true;
}

static bool qmiApplyGyroGains(const uint16_t gains[3], bool &appliedOk) {
  appliedOk = false;
  if (qmiAddr == 0) {
    return false;
  }
  // Section 13.4 & 14.4: disable sensors and restore AHB clock gating before 0xAA.
  if (!qmiWrite(QMI8658_REG_CTRL7, 0x00) ||
      !qmiWrite(QMI8658_REG_CTRL1, 0x40) ||
      !qmiWrite(QMI8658_REG_CTRL8, 0x80) ||
      !qmiWrite(QMI8658_REG_CAL1_L, 0x00) ||
      !qmiCtrl9Command(QMI8658_CTRL9_CMD_AHB_CLOCK_GATING)) {
    return false;
  }
  appliedOk = qmiApplyGyroGainsInternal(gains);
  return qmiConfigureAndEnableSensors();
}

// Section 14.2: Run Calibration-On-Demand (COD, CTRL9=0xA2) while stationary and disarmed.
// Returns false only if sensor re-enable fails (bus fault). codOk reports COD_STATUS == 0x00.
static bool qmiRunCod(bool &codOk) {
  codOk = false;
  if (qmiAddr == 0) {
    return false;
  }
  if (!qmiWrite(QMI8658_REG_CTRL7, 0x00) ||
      !qmiWrite(QMI8658_REG_CTRL1, 0x40) ||
      !qmiWrite(QMI8658_REG_CTRL8, 0x80) ||
      !qmiWrite(QMI8658_REG_CAL1_L, 0x00) ||
      !qmiCtrl9Command(QMI8658_CTRL9_CMD_AHB_CLOCK_GATING)) {
    return false;
  }
  const uint32_t startUs = micros();
  const bool ctrl9Ok = qmiCtrl9Command(QMI8658_CTRL9_CMD_ON_DEMAND_CAL, 3000, 10);
  imuCod.codMs = (uint16_t)((micros() - startUs) / 1000u);
  uint8_t status = 0xFF;
  if (ctrl9Ok && qmiRead(QMI8658_REG_COD_STATUS, &status, 1)) {
    imuCod.codStatus = status;
    if (status == 0x00) {
      uint8_t raw[6] = {0};
      if (qmiRead(QMI8658_REG_DVX_L, raw, 6)) {
        for (uint8_t i = 0; i < 3; ++i) {
          imuCod.gains[i] = (uint16_t)((uint16_t)raw[i * 2 + 1] << 8 | raw[i * 2]);
        }
        memcpy(imuCod.savedGains, imuCod.gains, sizeof(imuCod.savedGains));
        imuCod.savedGainsValid = 1;
        imuCod.codApplied = 1;
        codOk = true;
      }
    }
  } else {
    imuCod.codStatus = 0xFF;
  }
  return qmiConfigureAndEnableSensors();
}

static bool initImu() {
  Wire.begin();
  Wire.setClock(400000);
  // QMI8658A Section 3.3.1: wait >=15 ms after POR before I2C access (50 ms for margin).
  delay(50);

  bool found = false;
  for (uint8_t i = 0; i < 2; i++) {
    uint8_t who = 0;
    Wire.beginTransmission(QMI8658_I2C_ADDRS[i]);
    Wire.write(QMI8658_REG_WHO_AM_I);
    if (Wire.endTransmission(false) != 0 ||
        Wire.requestFrom((int)QMI8658_I2C_ADDRS[i], 1) != 1) {
      continue;
    }
    who = (uint8_t)Wire.read();
    if (who == QMI8658_WHO_AM_I_VALUE) {
      qmiAddr = QMI8658_I2C_ADDRS[i];
      found = true;
      break;
    }
  }

  imu.ok = 0;
  if (!found) {
    qmiAddr = 0;
    return false;
  }

  delay(10);
  // Reset persistent configuration when restarting the MCU without power cycling IMU.
  // Section 7.4: soft reset takes max 15 ms (50 ms for margin); 0x4D reads 0x80 right after.
  if (!qmiWrite(QMI8658_REG_RESET, 0xB0)) { qmiAddr=0; return false; }
  delay(50);
  uint8_t resetResult=0;
  if (!qmiRead(0x4D, &resetResult, 1) || resetResult!=0x80) {
    qmiAddr=0; return false;
  }
  // Prepare auto-increment and STATUSINT handshake before reading USID / applying gains.
  if (!qmiWrite(QMI8658_REG_CTRL7, 0x00) ||
      !qmiWrite(QMI8658_REG_CTRL1, 0x40) ||
      !qmiWrite(QMI8658_REG_CTRL8, 0x80)) {
    qmiAddr = 0;
    return false;
  }
  // Section 5.10.6.11: FW_Version (0x49..0x4B) and USID (0x51..0x56) are copied right after reset.
  qmiRead(QMI8658_REG_REV_ID, &imuCod.revId, 1);
  qmiRead(QMI8658_REG_FW_VER, imuCod.fwVer, 3);
  qmiRead(QMI8658_REG_DVX_L, imuCod.usid, 6);
  imuCod.codApplied = 0;
  if (imuCod.savedGainsValid) {
    // Re-apply host-provided/COD gains after an in-session IMU reset (Section 14.2 & 14.4).
    qmiApplyGyroGainsInternal(imuCod.savedGains);
  }
  if (!qmiConfigureAndEnableSensors()) {
    qmiAddr = 0;
    return false;
  }
  imu.ok = 1;
  return true;
}

static bool updateImu() {
  if (qmiAddr == 0) {
    // Initialization and retry timing belong to the dedicated IMU thread.
    return false;
  }

  // QMI8658A Section 13.2.3 & 13.3: read STATUSINT to trigger register lock,
  // wait Data_Lock_Delay (12 us at 448.4 Hz) if not yet locked, then burst read
  // through GZ_H (0x40) to automatically release the lock.
  uint8_t statusInt = 0;
  bool ready = false;
  for (uint8_t attempt = 0; attempt < 25; ++attempt) {
    if (!qmiRead(QMI8658_REG_STATUSINT, &statusInt, 1)) {
      imu.ok = 0;
      return false;
    }
    if (statusInt & 0x03) {
      ready = true;
      break;
    }
    delayMicroseconds(200);
  }
  if (!ready) {
    imu.ok = 0;
    return false;
  }
  if ((statusInt & 0x02) == 0) {
    delayMicroseconds(20);
  }

  uint8_t data[12] = {0};
  if (!qmiRead(QMI8658_REG_ACC_X_L, data, 12)) {
    imu.ok = 0;
    return false;
  }

  int16_t ax_raw = (int16_t)(data[1] << 8 | data[0]);
  int16_t ay_raw = (int16_t)(data[3] << 8 | data[2]);
  int16_t az_raw = (int16_t)(data[5] << 8 | data[4]);
  int16_t gx_raw = (int16_t)(data[7] << 8 | data[6]);
  int16_t gy_raw = (int16_t)(data[9] << 8 | data[8]);
  int16_t gz_raw = (int16_t)(data[11] << 8 | data[10]);

  int16_t accx = az_raw;
  int16_t accy = ax_raw;
  int16_t accz = (int16_t)(-ay_raw);
  int16_t gyrox = (int16_t)(-gz_raw);
  int16_t gyroy = (int16_t)(-gx_raw);
  int16_t gyroz = gy_raw;

  imu.ok = 1;
  imu.accRaw[0] = accx;
  imu.accRaw[1] = accy;
  imu.accRaw[2] = accz;
  imu.gyroRaw[0] = gyrox;
  imu.gyroRaw[1] = gyroy;
  imu.gyroRaw[2] = gyroz;

  return true;
}
