#pragma once
#include <ctime>

struct AnimalView {
  const char *name;
  bool hungry;
  time_t lastFed;      // 0 = never
  time_t lastRefused;  // 0 = none since the last feeding
  time_t due;          // 0 = don't show
  bool timeKnown;
  const char *badge;  // short warning, or nullptr
};

// Each draws only when the content differs from what is already on the panel.
void showAnimal(const AnimalView &v);
void showMessage(const char *title, const char *line1, const char *line2, const char *line3 = "");
