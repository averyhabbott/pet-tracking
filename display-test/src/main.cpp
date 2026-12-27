// CrowPanel e-paper bring-up test.
// 1. Works out the display driver family from the BUSY pin's idle level.
// 2. Draws a test screen.
// 3. Shows the name of each button that is pressed.
//
// Pins: Elecrow schematics (see PLAN.md).
// Register values: Elecrow example code, "arduino-v1.2" (2.13") and
// "arduino_A_green_circular_sticker_on_the_back" (4.2").
#include <Adafruit_GFX.h>
#include <Arduino.h>
#include <Fonts/FreeSans9pt7b.h>
#include <Fonts/FreeSansBold18pt7b.h>
#include <SPI.h>

constexpr int PIN_SCK = 12, PIN_MOSI = 11, PIN_EPD_POWER = 7;
constexpr uint8_t WHITE = 1, BLACK = 0;

#if defined(BOARD_213)
constexpr char BOARD_NAME[] = "CrowPanel 2.13";
constexpr int PIN_CS = 14, PIN_DC = 13, PIN_RES = 10, PIN_BUSY = 9;
// The controller is addressed as 128 wide; the glass shows only the first 122,
// which are the top 122 rows in landscape.
constexpr int NATIVE_W = 128, NATIVE_H = 250, ROTATION = 1, VISIBLE_H = 122;
constexpr size_t LUT_SIZE = 56;
#elif defined(BOARD_42)
constexpr char BOARD_NAME[] = "CrowPanel 4.2";
constexpr int PIN_CS = 45, PIN_DC = 46, PIN_RES = 47, PIN_BUSY = 48;
constexpr int NATIVE_W = 400, NATIVE_H = 300, ROTATION = 0, VISIBLE_H = 300;
constexpr size_t LUT_SIZE = 42;
#else
#error "Build with BOARD_213 or BOARD_42"
#endif

struct Button {
  int pin;
  const char *name;
  bool down;
};
Button buttons[] = {{2, "MENU", false},
                    {1, "EXIT", false},
                    {6, "ROTARY UP", false},
                    {4, "ROTARY DOWN", false},
                    {5, "ROTARY PRESS", false}};

GFXcanvas1 canvas(NATIVE_W, NATIVE_H);
bool displayOk = false;

void send(uint8_t reg, std::initializer_list<uint8_t> data = {}) {
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, LOW);
  SPI.transfer(reg);
  digitalWrite(PIN_DC, HIGH);
  for (uint8_t b : data) SPI.transfer(b);
  digitalWrite(PIN_CS, HIGH);
}

// Sends a register followed by `len` bytes; bytes past `used` are `fill`.
void sendBlock(uint8_t reg, const uint8_t *data, size_t used, size_t len, uint8_t fill) {
  digitalWrite(PIN_CS, LOW);
  digitalWrite(PIN_DC, LOW);
  SPI.transfer(reg);
  digitalWrite(PIN_DC, HIGH);
  for (size_t i = 0; i < len; i++) SPI.transfer(i < used ? data[i] : fill);
  digitalWrite(PIN_CS, HIGH);
}

void sendLut(uint8_t reg, std::initializer_list<uint8_t> head) {
  sendBlock(reg, head.begin(), head.size(), LUT_SIZE, 0x00);
}

void resetPanel() {
  digitalWrite(PIN_RES, HIGH);
  delay(10);
  digitalWrite(PIN_RES, LOW);
  delay(100);
  digitalWrite(PIN_RES, HIGH);
  delay(200);
}

bool waitBusyLevel(int level, uint32_t timeoutMs) {
  const uint32_t start = millis();
  while (digitalRead(PIN_BUSY) != level) {
    if (millis() - start > timeoutMs) return false;
    delay(1);
  }
  return true;
}

// SSD16xx idles with BUSY low. The JD79661/UC82xx family idles with it high.
// Reading with both pulls shows whether the panel is really driving the pin.
bool detectDriver() {
  resetPanel();
  pinMode(PIN_BUSY, INPUT_PULLUP);
  delay(5);
  const int withPullup = digitalRead(PIN_BUSY);
  pinMode(PIN_BUSY, INPUT_PULLDOWN);
  delay(5);
  const int withPulldown = digitalRead(PIN_BUSY);
  pinMode(PIN_BUSY, INPUT);
  Serial.printf("BUSY idle: pullup=%d pulldown=%d -> ", withPullup, withPulldown);
  if (withPullup != withPulldown) {
    Serial.println("FLOATING, panel not driving BUSY");
    return false;
  }
  Serial.println(withPullup ? "JD79661/UC82xx family" : "SSD16xx family");
  return withPullup == HIGH;
}

void initPanel() {
#if defined(BOARD_213)
  // Elecrow uses 0xF7; clearing bit 2 (source shift direction) un-mirrors the image.
  send(0x00, {0xF3, 0x8A});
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
#else
  send(0x00, {0x3F, 0x4D});
  send(0x01, {0x03, 0x10, 0x3F, 0x3F, 0x03});
  send(0x06, {0x96, 0x96, 0x29});
  send(0x30, {0x09});
  send(0x61, {0x01, 0x90, 0x01, 0x2C});
  send(0x82, {0x05});
  send(0x60, {0x22});
  send(0xE3, {0x88});
#endif
  send(0x50, {0xD7});
}

void sendFullRefreshLuts() {
#if defined(BOARD_213)
  sendLut(0x20, {0x01, 0x00, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  sendLut(0x21, {0x01, 0x60, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  sendLut(0x22, {0x01, 0x20, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  sendLut(0x23, {0x01, 0x10, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
  sendLut(0x24, {0x01, 0x90, 0x14, 0x14, 0x01, 0x00, 0x00, 0x01});
#else
  sendLut(0x20, {0x01, 0x14, 0x0A, 0x14, 0x00, 0x01, 0x01});
  sendLut(0x21, {0x01, 0x54, 0x0A, 0x94, 0x00, 0x01, 0x01});
  sendLut(0x22, {0x01, 0x54, 0x0A, 0x94, 0x00, 0x01, 0x01});
  sendLut(0x23, {0x01, 0x94, 0x0A, 0x54, 0x00, 0x01, 0x01});
  sendLut(0x24, {0x01, 0x94, 0x0A, 0x54, 0x00, 0x01, 0x01});
#endif
}

// Full refresh, then panel deep sleep. Returns false if BUSY never responded.
bool showCanvas() {
  constexpr size_t bytes = NATIVE_W / 8 * NATIVE_H;
  resetPanel();
  initPanel();
  sendBlock(0x10, nullptr, 0, bytes, 0xFF);
  sendBlock(0x13, canvas.getBuffer(), bytes, bytes, 0xFF);
  sendFullRefreshLuts();

  const uint32_t start = millis();
  send(0x17, {0xA5});
  const bool started = waitBusyLevel(LOW, 1000);
  const bool finished = started && waitBusyLevel(HIGH, 30000);
  Serial.printf("refresh: started=%d finished=%d time=%lu ms\n", started, finished,
                static_cast<unsigned long>(millis() - start));
  if (finished) send(0x07, {0xA5});
  return finished;
}

void drawScreen(const char *headline, const char *detail) {
  canvas.setRotation(ROTATION);
  canvas.fillScreen(WHITE);
  canvas.setTextColor(BLACK);
  canvas.setTextWrap(false);
  canvas.drawRect(0, 0, canvas.width(), VISIBLE_H, BLACK);
  canvas.drawRect(10, 10, canvas.width() - 20, VISIBLE_H - 20, BLACK);
  canvas.setFont(&FreeSans9pt7b);
  canvas.setCursor(18, 32);
  canvas.print(BOARD_NAME);
  canvas.setCursor(18, VISIBLE_H - 20);
  canvas.print(detail);
  canvas.setFont(&FreeSansBold18pt7b);
  // Longest names don't fit the 2.13" at this size.
  if (strlen(headline) > 9 && canvas.width() < 300) canvas.setFont(&FreeSans9pt7b);
  canvas.setCursor(18, VISIBLE_H / 2 + 12);
  canvas.print(headline);
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.printf("\n%s display test\n", BOARD_NAME);

  pinMode(PIN_EPD_POWER, OUTPUT);
  digitalWrite(PIN_EPD_POWER, HIGH);
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_DC, OUTPUT);
  pinMode(PIN_RES, OUTPUT);
  for (Button &b : buttons) pinMode(b.pin, INPUT_PULLUP);
  SPI.begin(PIN_SCK, -1, PIN_MOSI, -1);
  SPI.beginTransaction(SPISettings(4000000, MSBFIRST, SPI_MODE0));
  delay(100);

  if (!detectDriver()) {
    Serial.println("RESULT: FAIL, driver does not match this test; not drawing");
    return;
  }
  drawScreen("It works!", "Press a button");
  displayOk = showCanvas();
  Serial.println(displayOk ? "RESULT: PASS, check the screen" : "RESULT: FAIL, no refresh");
}

void loop() {
  for (Button &b : buttons) {
    const bool down = digitalRead(b.pin) == LOW;
    if (down && !b.down) {
      Serial.printf("button: %s\n", b.name);
      if (displayOk) {
        drawScreen(b.name, "Button pressed");
        showCanvas();
      }
    }
    b.down = down;
  }
  delay(15);
}
