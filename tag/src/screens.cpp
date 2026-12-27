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
constexpr int TEXT_W = SCREEN_W - 2 * MARGIN;

GFXcanvas1 canvas(NATIVE_W, NATIVE_H);
RTC_DATA_ATTR uint32_t shownHash = 0;  // survives deep sleep, like the e-paper image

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

void present() {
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
  const bool ok = epdShow(canvas.getBuffer());
  Serial.printf("screen: %s\n", ok ? "updated" : "FAILED");
  shownHash = ok ? hash : 0;
}
}  // namespace

void showAnimal(const AnimalView &v) {
  constexpr int NAME_Y = SMALL ? 21 : 44, BAND_Y = SMALL ? 29 : 72, BAND_H = SMALL ? 45 : 92;
  constexpr int STATUS_Y = SMALL ? 69 : 145, LINE1_Y = SMALL ? 93 : 212, LINE2_Y = SMALL ? 114 : 256;
  begin();

  int nameW = TEXT_W;
  if (v.badge) {
    const int w = widthOf(v.badge, &FreeSans9pt7b) + 10;
    const int top = NAME_Y - (SMALL ? 17 : 22);
    canvas.fillRect(SCREEN_W - MARGIN - w, top, w, 20, BLACK);
    text(v.badge, SCREEN_W - MARGIN - w + 4, top + 15, &FreeSans9pt7b, WHITE);
    nameW -= w + 8;
  }
  if (SMALL) fitted(v.name, NAME_Y, nameW, {&FreeSansBold12pt7b, &FreeSansBold9pt7b});
  else fitted(v.name, NAME_Y, nameW, {&FreeSansBold18pt7b, &FreeSansBold12pt7b, &FreeSansBold9pt7b});

  // HUNGRY is white on black so it stands out from across the room.
  if (v.hungry) canvas.fillRect(0, BAND_Y, SCREEN_W, BAND_H, BLACK);
  const char *status = v.hungry ? "HUNGRY" : "FED";
  text(status, (SCREEN_W - widthOf(status, &StatusFont)) / 2, STATUS_Y, &StatusFont, v.hungry ? WHITE : BLACK);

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
  present();
}

void showMessage(const char *title, const char *line1, const char *line2, const char *line3) {
  const GFXfont *f = SMALL ? &FreeSans9pt7b : &FreeSans12pt7b;
  const int step = SMALL ? 22 : 36;
  int y = SMALL ? 28 : 70;
  begin();
  fitted(title, y, TEXT_W, {SMALL ? &FreeSansBold12pt7b : &FreeSansBold18pt7b});
  y += SMALL ? 32 : 56;
  for (const char *line : {line1, line2, line3}) {
    if (*line) fitted(line, y, TEXT_W, {f, &FreeSans9pt7b});
    y += step;
  }
  present();
}
