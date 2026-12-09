#pragma once

#include <Arduino_LED_Matrix.h>
#include <stdio.h>
#include <zephyr/sys/atomic.h>

// Publish the four octets together and ignore subsequent startup retries.
static atomic_t startupIpClaimed = ATOMIC_INIT(0);
static atomic_t startupIpReady = ATOMIC_INIT(0);
static uint8_t startupIp[4];

static bool receiveStartupIp(int a, int b, int c, int d) {
  const int octets[] = {a, b, c, d};
  for (int value : octets) {
    if (value < 0 || value > 255) return false;
  }
  if (atomic_cas(&startupIpClaimed, 0, 1)) {
    for (int i = 0; i < 4; ++i) startupIp[i] = octets[i];
    atomic_set(&startupIpReady, 1);
  }
  return true;
}

// Up to 12 digits (three columns each), three dots and 14 spaces.
static uint8_t ipColumns[12 * 3 + 3 + 14];

static uint8_t digitColumn(int digit, int col) {
  static constexpr uint8_t digits[10][5] = {
    {7, 5, 5, 5, 7}, {2, 6, 2, 2, 7}, {7, 1, 7, 4, 7}, {7, 1, 7, 1, 7}, {5, 5, 7, 1, 1},
    {7, 4, 7, 1, 7}, {7, 4, 7, 5, 7}, {7, 1, 1, 1, 1}, {7, 5, 7, 5, 7}, {7, 5, 7, 1, 7}
  };
  uint8_t bits = 0;
  for (int row = 0; row < 5; ++row) {
    if (digits[digit][row] & (4u >> col)) bits |= 1u << row;
  }
  return bits;
}

static int buildIpColumns() {
  char address[16];
  snprintf(address, sizeof(address), "%u.%u.%u.%u", unsigned(startupIp[0]),
           unsigned(startupIp[1]), unsigned(startupIp[2]), unsigned(startupIp[3]));
  int width = 0;
  for (const char *ch = address; *ch; ++ch) {
    if (ch != address) ipColumns[width++] = 0;
    if (*ch == '.') {
      ipColumns[width++] = 1u << 4;
      continue;
    }
    for (int col = 0; col < 3; ++col) {
      ipColumns[width++] = digitColumn(*ch - '0', col);
    }
  }
  return width;
}

// UNO Q supports gray levels 0..7. Level 2 is closest to 30% of full scale.
static constexpr uint8_t matrixLitLevel = 2;

static void renderColumns(Arduino_LED_Matrix& matrix, const uint8_t* columns, int width, int left) {
  uint8_t pixels[8 * 13] = {};
  for (int x = 0; x < 13; ++x) {
    const int col = x - left;
    if (col < 0 || col >= width) continue;
    for (int row = 0; row < 5; ++row) {
      if (columns[col] & (1u << row)) pixels[(row + 1) * 13 + x] = matrixLitLevel;
    }
  }
  matrix.draw(pixels);
}

// One 2S pack. EVE INR18650-35V, SOC-OCV table, 25 C after one hour at rest.
// Interpolate directly in pack millivolts and round once to the nearest 5%.
static int estimateBatteryPercent(uint32_t packMv) {
  static constexpr uint16_t packOcv[] = {
    5822, 6554, 6938, 7158, 7320, 7502, 7700, 7882, 8104, 8170, 8368
  };
  if (packMv <= packOcv[0]) return 0;
  for (int i = 1; i <= 10; ++i) {
    if (packMv <= packOcv[i]) {
      const int span = packOcv[i] - packOcv[i - 1];
      const int offset = packMv - packOcv[i - 1];
      return (i - 1) * 10 + 5 * ((2 * offset + span / 2) / span);
    }
  }
  return 100;
}

static void renderBatteryIcon(Arduino_LED_Matrix& matrix, int filledColumns) {
  uint8_t pixels[8][13] = {};
  constexpr uint8_t outlineLevel = 1;
  for (int x = 1; x <= 12; ++x) pixels[1][x] = pixels[6][x] = outlineLevel;
  for (int y = 2; y <= 5; ++y) {
    pixels[y][1] = pixels[y][12] = outlineLevel;
    for (int x = 11; x >= 11-filledColumns; --x) pixels[y][x] = matrixLitLevel;
  }
  pixels[3][0] = pixels[4][0] = outlineLevel;  // Positive terminal on the top/left
  if (filledColumns < 0) {
    for (int x = 5; x <= 8; ++x) pixels[3][x] = matrixLitLevel; // Minus sign
  }
  matrix.draw(&pixels[0][0]);
}

static uint32_t readStartupBusVoltageMv();

// The display loop samples at 10 Hz. Ignore isolated dropouts and bus-voltage spikes.
static int readDisplayBatteryPercent() {
  static uint16_t readings[5] = {};
  static unsigned next = 0;
  const uint32_t mv = readStartupBusVoltageMv();
  // The 2S range is 5.0-8.4 V. Allow one 0.1 V readout step at the top.
  readings[next] = mv >= 5000 && mv <= 8500 ? mv : 0;
  next = (next + 1) % 5;
  uint16_t sorted[5];
  int n = 0;
  for (uint16_t sample : readings) {
    if (!sample) continue;
    int j = n++;
    while (j && sorted[j - 1] > sample) { sorted[j] = sorted[j - 1]; --j; }
    sorted[j] = sample;
  }
  if (n < 3) return -1;
  return estimateBatteryPercent((sorted[(n - 1) / 2] + sorted[n / 2]) / 2);
}

// Called by the Arduino loop, outside the motion and Bridge threads.
static void serviceStartupIpDisplay() {
  static Arduino_LED_Matrix matrix;
  static bool started = false, showingBattery = false;
  static int width = 0;
  static uint32_t shownAt = 0;
  constexpr uint32_t ipDurationMs = 60000;
  if (!started) {
    if (!atomic_get(&startupIpReady)) return;
    width = buildIpColumns();
    matrix.begin();
    matrix.setGrayscaleBits(3);
    shownAt = millis();
    started = true;
  }

  const uint32_t elapsed = millis() - shownAt;
  // Latch the transition so wrapping millis() cannot restart the IP scroll.
  if (elapsed >= ipDurationMs) showingBattery = true;
  if (showingBattery || elapsed >= ipDurationMs - 500) {
    const int percent = readDisplayBatteryPercent();
    if (showingBattery) {
      // Ten interior columns, one per 10%. A dash distinguishes unavailable from empty.
      const int columns = percent < 0 ? -1 : (percent + 5) / 10;
      static int displayed = -2;
      if (columns != displayed) {
        renderBatteryIcon(matrix, columns);
        displayed = columns;
      }
      return;
    }
  }

  // The first digit enters from the right. Leave one blank frame between passes.
  const int step = (elapsed / 150u) % (width + 13);
  const int left = 12 - step;
  static int previousLeft = 13;
  if (left != previousLeft) {
    renderColumns(matrix, ipColumns, width, left);
    previousLeft = left;
  }
}
