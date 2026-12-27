// Driver for the JD79661/UC82xx-type CrowPanel displays (not the SSD16xx batches).
// Register values follow Elecrow's example code; see PLAN.md for the exceptions.
#include "epd.h"

#include <Arduino.h>
#include <SPI.h>

#include "board.h"

namespace {
void block(uint8_t reg, const uint8_t *data, size_t used, size_t len, uint8_t fill) {
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, LOW);
  SPI.transfer(reg);
  digitalWrite(PIN_DC, HIGH);
  for (size_t i = 0; i < len; i++) SPI.transfer(i < used ? data[i] : fill);
  digitalWrite(PIN_CS, HIGH);
}

void send(uint8_t reg, std::initializer_list<uint8_t> d) { block(reg, d.begin(), d.size(), d.size(), 0); }

void lut(uint8_t reg, std::initializer_list<uint8_t> d) {
#if defined(BOARD_213)
  block(reg, d.begin(), d.size(), 56, 0);
#else
  block(reg, d.begin(), d.size(), 42, 0);
#endif
}

bool waitBusy(int level, uint32_t timeoutMs) {
  const uint32_t start = millis();
  while (digitalRead(PIN_BUSY) != level) {
    if (millis() - start > timeoutMs) return false;
    delay(1);
  }
  return true;
}

void setup_panel() {
  digitalWrite(PIN_RES, HIGH);
  delay(10);
  digitalWrite(PIN_RES, LOW);
  delay(100);
  digitalWrite(PIN_RES, HIGH);
  delay(100);
#if defined(BOARD_213)
  send(0x00, {0xF3, 0x8A});  // Elecrow's 0xF7 mirrors the image
  send(0x01, {0x03, 0x00, 0x3F, 0x3F, 0x03});
  send(0x03, {0x00});
  send(0x06, {0x27, 0x27, 0x2F});
  send(0x30, {0x0D});
  send(0x60, {0x22});
  send(0x82, {0x07});
  send(0xE3, {0x88});
  send(0x41, {0x00});
  send(0x61, {0x80, 0x00, 0xFA});
  send(0x65, {0x00, 0x00, 0x00});
  send(0x50, {0xD7});
  lut(0x20, {0x01, 0x00, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  lut(0x21, {0x01, 0x60, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  lut(0x22, {0x01, 0x20, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  lut(0x23, {0x01, 0x10, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  lut(0x24, {0x01, 0x90, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
#else
  send(0x00, {0x3F, 0x4D});
  send(0x01, {0x03, 0x10, 0x3F, 0x3F, 0x03});
  send(0x06, {0x96, 0x96, 0x29});
  send(0x30, {0x09});
  send(0x61, {0x01, 0x90, 0x01, 0x2C});
  send(0x82, {0x05});
  send(0x60, {0x22});
  send(0xE3, {0x88});
  send(0x50, {0xD7});
  lut(0x20, {0x01, 0x14, 0x0A, 0x14, 0x00, 0x01, 0x01});
  lut(0x21, {0x01, 0x54, 0x0A, 0x94, 0x00, 0x01, 0x01});
  lut(0x22, {0x01, 0x54, 0x0A, 0x94, 0x00, 0x01, 0x01});
  lut(0x23, {0x01, 0x94, 0x0A, 0x54, 0x00, 0x01, 0x01});
  lut(0x24, {0x01, 0x94, 0x0A, 0x54, 0x00, 0x01, 0x01});
#endif
}
}  // namespace

void epdBegin() {
  pinMode(PIN_EPD_POWER, OUTPUT);
  digitalWrite(PIN_EPD_POWER, HIGH);
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_DC, OUTPUT);
  pinMode(PIN_RES, OUTPUT);
  pinMode(PIN_BUSY, INPUT);
  SPI.begin(PIN_SCK, -1, PIN_MOSI, -1);
  SPI.beginTransaction(SPISettings(4000000, MSBFIRST, SPI_MODE0));
}

bool epdShow(const uint8_t *image) {
  constexpr size_t bytes = NATIVE_W / 8 * NATIVE_H;
  setup_panel();
  block(0x10, nullptr, 0, bytes, 0xFF);
  block(0x13, image, bytes, bytes, 0xFF);
  send(0x17, {0xA5});
  const bool ok = waitBusy(LOW, 1000) && waitBusy(HIGH, 30000);
  if (ok) send(0x07, {0xA5});
  return ok;
}
