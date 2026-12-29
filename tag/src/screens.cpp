#include "screens.h"

#include <Adafruit_GFX.h>
#include <Arduino.h>
#include <Fonts/FreeSans12pt7b.h>
#include <Fonts/FreeSans9pt7b.h>
#include <Fonts/FreeSansBold12pt7b.h>
#include <Fonts/FreeSansBold18pt7b.h>
#include <Fonts/FreeSansBold9pt7b.h>
#include <qrcode.h>

#include "board.h"
#include "epd.h"
#include "status_font.h"

namespace {
constexpr uint16_t WHITE = 1, BLACK = 0;
constexpr bool SMALL = SCREEN_W < 300;
constexpr int MARGIN = SMALL ? 8 : 16;
constexpr int SWITCH_W = SMALL ? 20 : 34;  // strip on the right for the switch symbol
constexpr int TEXT_W = SCREEN_W - MARGIN - SWITCH_W - 4;

GFXcanvas1 canvas(NATIVE_W, NATIVE_H);
RTC_DATA_ATTR uint32_t shownHash = 0;  // survives deep sleep, like the e-paper image
uint8_t shown[NATIVE_W / 8 * NATIVE_H];  // what the panel shows, once drawn since waking
bool shownValid = false;
bool recalling = false;

int widthOf(const String &s, const GFXfont *font) {
  int16_t x, y;
  uint16_t w, h;
  canvas.setFont(font);
  canvas.getTextBounds(s, 0, 0, &x, &y, &w, &h);
  return x + w;
}

void text(const String &s, int x, int baseline, const GFXfont *font, uint16_t color = BLACK) {
  canvas.setFont(font);
  canvas.setTextColor(color);
  canvas.setCursor(x, baseline);
  canvas.print(s);
}

// Largest font that fits; the last resort is cutting the text short.
void fitted(String s, int baseline, int maxW, std::initializer_list<const GFXfont *> fonts, bool centered = false) {
  const GFXfont *last = nullptr;
  for (const GFXfont *f : fonts) {
    const int w = widthOf(s, f);
    if (w <= maxW) return text(s, centered ? MARGIN + (maxW - w) / 2 : MARGIN, baseline, f);
    last = f;
  }
  while (s.length() > 1 && widthOf(s + "...", last) > maxW) s.remove(s.length() - 1);
  text(s + "...", MARGIN, baseline, last);
}

void begin() {
  canvas.setRotation(ROTATION);
  canvas.setTextWrap(false);
  canvas.fillScreen(WHITE);
}

// Tab on the right edge, pointing at the button beside it.
void buttonLabel(const char *label, int centerY) {
  constexpr int H = SMALL ? 19 : 32, ARROW = SMALL ? 5 : 8, PAD = SMALL ? 5 : 9;
  const int w = widthOf(label, &LabelFont) + ARROW + 3 * PAD, x = SCREEN_W - w, top = centerY - H / 2;
  canvas.drawRoundRect(x, top, w + 8, H, 5, BLACK);
  if (!SMALL) canvas.drawRoundRect(x + 1, top + 1, w + 8, H - 2, 4, BLACK);
  text(label, x + PAD, centerY + (SMALL ? 5 : 8), &LabelFont);
  const int tip = SCREEN_W - PAD + 1;
  canvas.fillTriangle(tip - ARROW, centerY - ARROW, tip - ARROW, centerY + ARROW, tip, centerY, BLACK);
}

// Up and down arrows, with menu lines or OK between them.
void switchLabel(bool ok) {
  constexpr int R = SMALL ? 6 : 10, GAP = SMALL ? 11 : 18, X = SCREEN_W - SWITCH_W / 2 - 1;
  canvas.fillTriangle(X - R, SWITCH_Y - GAP, X + R, SWITCH_Y - GAP, X, SWITCH_Y - GAP - R, BLACK);
  canvas.fillTriangle(X - R, SWITCH_Y + GAP, X + R, SWITCH_Y + GAP, X, SWITCH_Y + GAP + R, BLACK);
  if (ok) {
    const GFXfont *f = SMALL ? nullptr : &FreeSansBold9pt7b;  // the built-in font is the only one small enough
    const int w = SMALL ? 11 : widthOf("OK", f);
    text("OK", X - w / 2, SMALL ? SWITCH_Y - 3 : SWITCH_Y + 6, f);
  } else {
    constexpr int T = SMALL ? 2 : 3, STEP = SMALL ? 5 : 8;
    for (int i = -1; i <= 1; i++) canvas.fillRect(X - R, SWITCH_Y + i * STEP - T / 2, 2 * R + 1, T, BLACK);
  }
}

// The animal's page as a QR code, with the white margin scanners need, centered beside the switch.
constexpr int QR_BOX = SMALL ? 74 : 148, QR_X = SCREEN_W - SWITCH_W - 4 - QR_BOX;

void drawQr(const char *url) {
  esp_qrcode_config_t config = ESP_QRCODE_CONFIG_DEFAULT();
  config.max_qrcode_version = 6;
  config.qrcode_ecc_level = ESP_QRCODE_ECC_MED;
  config.display_func = [](esp_qrcode_handle_t qr) {
    const int n = esp_qrcode_get_size(qr), scale = QR_BOX / (n + 8);
    const int left = QR_X + (QR_BOX - n * scale) / 2, top = SWITCH_Y - n * scale / 2;
    for (int y = 0; y < n; y++) {
      for (int x = 0; x < n; x++) {
        if (esp_qrcode_get_module(qr, x, y)) canvas.fillRect(left + x * scale, top + y * scale, scale, scale, BLACK);
      }
    }
  };
  if (*url) esp_qrcode_generate(&config, url);
}

void present(bool fast = false) {
  uint32_t hash = 2166136261u;
  for (size_t i = 0; i < NATIVE_W / 8 * NATIVE_H; i++) hash = (hash ^ canvas.getBuffer()[i]) * 16777619u;
  if (hash == shownHash) {
    if (!shownValid) memcpy(shown, canvas.getBuffer(), sizeof shown);
    shownValid = true;
    if (!recalling) Serial.println("screen: unchanged");
    return;
  }
  if (recalling) return;
#if defined(PREVIEW)
  Serial.printf("SCREEN %d %d\n", NATIVE_W, NATIVE_H);
  for (size_t i = 0; i < NATIVE_W / 8 * NATIVE_H; i++) Serial.printf("%02x", canvas.getBuffer()[i]);
  Serial.println("\nEND");
#endif
  fast = fast && shownValid;
  const uint32_t start = millis();
  const bool ok = fast ? epdShowFast(canvas.getBuffer(), shown) : epdShow(canvas.getBuffer());
  Serial.printf("screen: %s%s in %lu ms\n", ok ? "updated" : "FAILED", fast ? " (quick)" : "",
                (unsigned long)(millis() - start));
  shownHash = ok ? hash : 0;
  shownValid = ok;
  if (ok) memcpy(shown, canvas.getBuffer(), sizeof shown);
}
}  // namespace

void showAnimal(const AnimalView &v, bool quick) {
  begin();
  buttonLabel("FEED", TOP_BUTTON_Y);
  switchLabel(false);
  buttonLabel(v.undo ? v.undo : "HANDLE", BOTTOM_BUTTON_Y);

  if (SMALL) {
    fitted(v.name, 16, SCREEN_W - 2 * MARGIN - 62, {&FreeSansBold12pt7b, &FreeSansBold9pt7b});
  } else {
    fitted(v.name, 35, SCREEN_W - 2 * MARGIN, {&FreeSansBold18pt7b, &FreeSansBold12pt7b, &FreeSansBold9pt7b}, true);
    canvas.fillRect(0, TOP_BUTTON_Y - 19, SCREEN_W, 2, BLACK);  // just above the FEED label
  }

  // A status that needs attention is white on black, so it stands out from across the room.
  constexpr int TOP = SMALL ? 24 : 58, STEP = SMALL ? 33 : 65, H = SMALL ? 30 : 56, CAP = SMALL ? 18 : 28;
  for (int i = 0; i < 3; i++) {
    const Status &s = v.status[i];
    if (!s.text) continue;
    const int y = TOP + i * STEP;
    if (s.alert) canvas.fillRect(0, y, QR_X - 4, H, BLACK);
    text(s.text, SMALL ? 6 : 10, y + (H + CAP) / 2, &StatusFont, s.alert ? WHITE : BLACK);
  }
  drawQr(v.url);

  // The long undo labels need this space.
  if (v.badge && !v.undo) {
    constexpr int BADGE_H = SMALL ? 18 : 30;
    canvas.fillRect(MARGIN, BOTTOM_BUTTON_Y - BADGE_H / 2, widthOf(v.badge, &LabelFont) + 12, BADGE_H, BLACK);
    text(v.badge, MARGIN + 6, BOTTOM_BUTTON_Y + (SMALL ? 5 : 8), &LabelFont, WHITE);
  }
  present(quick);
}

void recallScreen(void (*draw)()) {
  recalling = true;
  draw();
  recalling = false;
}

void showMessage(const char *title, const char *line1, const char *line2, const char *line3) {
  const GFXfont *f = SMALL ? &FreeSans9pt7b : &FreeSans12pt7b;
  const int step = SMALL ? 22 : 36;
  int y = SMALL ? 28 : 70;
  begin();
  switchLabel(false);
  fitted(title, y, TEXT_W, {SMALL ? &FreeSansBold12pt7b : &FreeSansBold18pt7b});
  y += SMALL ? 32 : 56;
  for (const char *line : {line1, line2, line3}) {
    if (*line) fitted(line, y, TEXT_W, {f, &FreeSans9pt7b});
    y += step;
  }
  present();
}

// Only the arrow moves, so little is redrawn and little is left behind.
void showMenu(const char *const *items, size_t count, size_t selected) {
  constexpr int ROW = SMALL ? 20 : 47, TOP = SMALL ? 1 : 8, ARROW = SMALL ? 6 : 11, X = SMALL ? 4 : 12;
  const GFXfont *f = SMALL ? &FreeSansBold9pt7b : &FreeSansBold18pt7b;
  begin();
  switchLabel(true);
  buttonLabel("BACK", BOTTOM_BUTTON_Y);
  for (size_t i = 0; i < count; i++) {
    const int middle = TOP + i * ROW + ROW / 2;
    if (i == selected) canvas.fillTriangle(X, middle - ARROW, X, middle + ARROW, X + 2 * ARROW - 4, middle, BLACK);
    text(items[i], X + 2 * ARROW + 4, middle + (SMALL ? 6 : 12), f);
  }
  present(true);
}

void showInfo(const char *const *lines, size_t count) {
  constexpr int STEP = SMALL ? 19 : 38;
  int y = SMALL ? 16 : 44;
  begin();
  buttonLabel("BACK", BOTTOM_BUTTON_Y);
  for (size_t i = 0; i < count; i++, y += STEP) {
    // The last lines sit beside the BACK label.
    const int w = y > BOTTOM_BUTTON_Y - STEP ? SCREEN_W - MARGIN - (SMALL ? 76 : 124) : SCREEN_W - 2 * MARGIN;
    fitted(lines[i], y, w, {SMALL ? &FreeSans9pt7b : &FreeSans12pt7b, &FreeSans9pt7b});
  }
  present(true);
}
