#include "screens.h"

#include <Adafruit_GFX.h>
#include <Arduino.h>
#include <Fonts/FreeSans12pt7b.h>
#include <Fonts/FreeSans9pt7b.h>
#include <Fonts/FreeSansBold12pt7b.h>
#include <Fonts/FreeSansBold18pt7b.h>
#include <Fonts/FreeSansBold9pt7b.h>

#include "board.h"
#include "epd.h"
#include "status_font.h"

namespace {
constexpr uint16_t WHITE = 1, BLACK = 0;
constexpr bool SMALL = SCREEN_W < 300;
constexpr int MARGIN = SMALL ? 8 : 16;
constexpr int WHEEL_W = SMALL ? 20 : 34;  // strip on the right for the wheel symbol
constexpr int TEXT_W = SCREEN_W - MARGIN - WHEEL_W - 4;

GFXcanvas1 canvas(NATIVE_W, NATIVE_H);
RTC_DATA_ATTR uint32_t shownHash = 0;  // survives deep sleep, like the e-paper image
uint8_t shown[NATIVE_W / 8 * NATIVE_H];  // what the panel shows, once drawn since waking
bool shownValid = false;
bool menuOpen = false;  // the first menu screen gets a full refresh, later ones a quick one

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
void fitted(String s, int baseline, int maxW, std::initializer_list<const GFXfont *> fonts) {
  const GFXfont *last = nullptr;
  for (const GFXfont *f : fonts) {
    if (widthOf(s, f) <= maxW) return text(s, MARGIN, baseline, f);
    last = f;
  }
  while (s.length() > 1 && widthOf(s + "...", last) > maxW) s.remove(s.length() - 1);
  text(s + "...", MARGIN, baseline, last);
}

String formatted(time_t t, const char *format) {
  char buf[40];
  tm local;
  localtime_r(&t, &local);
  strftime(buf, sizeof buf, format, &local);
  return buf;
}

String clockTime(time_t t) {
  tm local;
  localtime_r(&t, &local);
  return String(local.tm_hour % 12 ? local.tm_hour % 12 : 12) + formatted(t, ":%M ") +
         (local.tm_hour < 12 ? "AM" : "PM");
}

String day(time_t t, bool weekday) {
  tm local;
  localtime_r(&t, &local);
  return formatted(t, weekday ? "%a %b " : "%b ") + String(local.tm_mday);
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
void wheelLabel(bool ok) {
  constexpr int R = SMALL ? 6 : 10, GAP = SMALL ? 11 : 18, X = SCREEN_W - WHEEL_W / 2 - 1;
  canvas.fillTriangle(X - R, WHEEL_Y - GAP, X + R, WHEEL_Y - GAP, X, WHEEL_Y - GAP - R, BLACK);
  canvas.fillTriangle(X - R, WHEEL_Y + GAP, X + R, WHEEL_Y + GAP, X, WHEEL_Y + GAP + R, BLACK);
  if (ok) {
    const GFXfont *f = SMALL ? nullptr : &FreeSansBold9pt7b;  // the built-in font is the only one small enough
    const int w = SMALL ? 11 : widthOf("OK", f);
    text("OK", X - w / 2, SMALL ? WHEEL_Y - 3 : WHEEL_Y + 6, f);
  } else {
    constexpr int T = SMALL ? 2 : 3, STEP = SMALL ? 5 : 8;
    for (int i = -1; i <= 1; i++) canvas.fillRect(X - R, WHEEL_Y + i * STEP - T / 2, 2 * R + 1, T, BLACK);
  }
}

void present(bool fast = false) {
  uint32_t hash = 2166136261u;
  for (size_t i = 0; i < NATIVE_W / 8 * NATIVE_H; i++) hash = (hash ^ canvas.getBuffer()[i]) * 16777619u;
  if (hash == shownHash) {
    Serial.println("screen: unchanged");
    return;
  }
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
  // Anything besides the badge gets a full refresh, which looks crisper.
  static AnimalView last{};
  static String lastName;
  quick = quick && !menuOpen && lastName == v.name && last.hungry == v.hungry && last.lastFed == v.lastFed &&
          last.lastRefused == v.lastRefused && last.due == v.due;
  last = v;
  lastName = v.name;
  constexpr int NAME_Y = SMALL ? 18 : 60, BAND_Y = SMALL ? 24 : 92, BAND_H = SMALL ? 41 : 80;
  constexpr int STATUS_Y = SMALL ? 60 : 158, LINE1_Y = SMALL ? 81 : 204, LINE2_Y = SMALL ? 98 : 238;
  constexpr int BAND_W = SCREEN_W - WHEEL_W - 4;
  menuOpen = false;
  begin();
  buttonLabel("FED", TOP_BUTTON_Y);
  wheelLabel(false);
  buttonLabel("MAINTENANCE", BOTTOM_BUTTON_Y);

  const int nameW = SCREEN_W - 2 * MARGIN - (SMALL ? 54 : 88);
  if (v.badge) {
    constexpr int H = SMALL ? 18 : 30;
    canvas.fillRect(MARGIN, BOTTOM_BUTTON_Y - H / 2, widthOf(v.badge, &LabelFont) + 12, H, BLACK);
    text(v.badge, MARGIN + 6, BOTTOM_BUTTON_Y + (SMALL ? 5 : 8), &LabelFont, WHITE);
  }
  if (SMALL) fitted(v.name, NAME_Y, nameW, {&FreeSansBold12pt7b, &FreeSansBold9pt7b});
  else fitted(v.name, NAME_Y, nameW, {&FreeSansBold18pt7b, &FreeSansBold12pt7b, &FreeSansBold9pt7b});

  // HUNGRY is white on black so it stands out from across the room.
  if (v.hungry) canvas.fillRect(0, BAND_Y, BAND_W, BAND_H, BLACK);
  const char *status = v.hungry ? "HUNGRY" : "FED";
  text(status, (BAND_W - widthOf(status, &StatusFont)) / 2, STATUS_Y, &StatusFont, v.hungry ? WHITE : BLACK);

  auto detail = [](const String &label, time_t t, int y) {
    const GFXfont *f = SMALL ? &FreeSans9pt7b : &FreeSans12pt7b;
    String s = label + day(t, true) + ", " + clockTime(t);
    if (widthOf(s, f) > TEXT_W) s = label + day(t, false) + ", " + clockTime(t);
    fitted(s, y, TEXT_W, {f});
  };
  const GFXfont *f = SMALL ? &FreeSans9pt7b : &FreeSans12pt7b;
  if (!v.timeKnown) text("Time not known yet", MARGIN, LINE1_Y, f);
  else if (!v.lastFed) text("No feedings logged", MARGIN, LINE1_Y, f);
  else detail(v.hungry ? "Last fed " : "Fed ", v.lastFed, LINE1_Y);

  if (v.timeKnown && v.hungry && v.lastRefused) detail("Refused ", v.lastRefused, LINE2_Y);
  if (v.timeKnown && !v.hungry && v.due) text("Due " + day(v.due, true), MARGIN, LINE2_Y, f);
  present(quick);
}

void showMessage(const char *title, const char *line1, const char *line2, const char *line3) {
  const GFXfont *f = SMALL ? &FreeSans9pt7b : &FreeSans12pt7b;
  const int step = SMALL ? 22 : 36;
  int y = SMALL ? 28 : 70;
  menuOpen = false;
  begin();
  wheelLabel(false);
  fitted(title, y, TEXT_W, {SMALL ? &FreeSansBold12pt7b : &FreeSansBold18pt7b});
  y += SMALL ? 32 : 56;
  for (const char *line : {line1, line2, line3}) {
    if (*line) fitted(line, y, TEXT_W, {f, &FreeSans9pt7b});
    y += step;
  }
  present();
}

void showMenu(const char *const *items, size_t count, size_t selected) {
  constexpr int ROW = SMALL ? 17 : 40, TOP = SMALL ? 1 : 10, W = SCREEN_W - WHEEL_W - 8;
  constexpr int BESIDE_BACK = SCREEN_W - (SMALL ? 76 : 124);  // the last rows sit beside the BACK label
  const GFXfont *f = SMALL ? &FreeSansBold9pt7b : &FreeSansBold12pt7b;
  begin();
  wheelLabel(true);
  buttonLabel("BACK", BOTTOM_BUTTON_Y);
  for (size_t i = 0; i < count; i++) {
    const int y = TOP + i * ROW;
    const int w = y + ROW > BOTTOM_BUTTON_Y - (SMALL ? 10 : 17) ? BESIDE_BACK : W;
    if (i == selected) canvas.fillRoundRect(2, y, w, ROW - (SMALL ? 1 : 3), 4, BLACK);
    text(items[i], MARGIN + 2, y + ROW / 2 + (SMALL ? 5 : 7), f, i == selected ? WHITE : BLACK);
  }
  present(menuOpen);
  menuOpen = true;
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
