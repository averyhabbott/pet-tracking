#pragma once
#include <cstddef>
#include <ctime>

struct AnimalView {
  const char *name;
  bool hungry;
  time_t lastFed;      // 0 = never
  time_t lastRefused;  // 0 = none since the last feeding
  time_t due;          // 0 = don't show
  bool timeKnown;
  bool canRefuse;  // label the REFUSED button
  const char *badge;  // short warning, or nullptr
};

// Each labels the buttons that do something, beside the buttons themselves, and draws only when the content differs from what is already on the panel.
// `quick` skips the flash when only the badge has changed since the last drawing.
void showAnimal(const AnimalView &v, bool quick = false);
void showMessage(const char *title, const char *line1, const char *line2, const char *line3 = "");
// Moving through a menu that is already on screen uses the quick refresh.
void showMenu(const char *const *items, size_t count, size_t selected);
void showInfo(const char *const *lines, size_t count);
