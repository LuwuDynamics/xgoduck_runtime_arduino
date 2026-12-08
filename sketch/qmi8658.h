#pragma once

#include <Wire.h>

// QMI8658A on Wire (D20/SDA, D21/SCL). Probe 0x6A, then 0x6B. WHO_AM_I is 0x05.
// Mounting axes are applied below. Do not log on the Bridge UART.

static const uint8_t QMI8658_REG_WHO_AM_I = 0x00;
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
static const uint8_t QMI8658_REG_RESET = 0x60;

static const uint8_t QMI8658_CTRL9_CMD_ACK = 0x00;
static const uint8_t QMI8658_CTRL9_CMD_AHB_CLOCK_GATING = 0x12;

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

static ImuSample imu = {};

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
static bool qmiCtrl9Command(uint8_t cmd) {
  if (!qmiWrite(QMI8658_REG_CTRL9, cmd)) {
    return false;
  }
  uint8_t statusInt = 0;
  bool done = false;
  for (uint8_t i = 0; i < 50; ++i) {
    if (!qmiRead(QMI8658_REG_STATUSINT, &statusInt, 1)) {
      return false;
    }
    if (statusInt & 0x80) {
      done = true;
      break;
    }
    delay(1);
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
  // CTRL1=0x40: ADDR_AI=1, BE=0 (little-endian), high-speed osc on.
  // CTRL8=0x80: use STATUSINT.bit7 for CTRL9 handshake.
  // Section 13.2.1: disable internal AHB clock gating for I2C SyncSample locking.
  if (!qmiWrite(QMI8658_REG_CTRL7, 0x00) ||
      !qmiWrite(QMI8658_REG_CTRL1, 0x40) ||
      !qmiWrite(QMI8658_REG_CTRL8, 0x80) ||
      !qmiWrite(QMI8658_REG_CAL1_L, 0x01) ||
      !qmiCtrl9Command(QMI8658_CTRL9_CMD_AHB_CLOCK_GATING)) {
    qmiAddr = 0;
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
    qmiAddr = 0;
    return false;
  }
  delay(250);
  uint8_t config[8];
  if (!qmiRead(QMI8658_REG_CTRL1, config, sizeof(config)) || config[0]!=0x40 ||
      config[1]!=0x24 || config[2]!=0x64 || config[4]!=0x55 || config[6]!=0x83 ||
      config[7]!=0x80) {
    qmiAddr=0; return false;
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
