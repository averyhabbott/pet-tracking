#pragma once
#include <cstddef>

struct Status {
  const char *text;  // nullptr = not known
  bool alert;        // needs attention, so white on black
};

struct AnimalView {
  const char *name;
  const char *url;    // for the QR code
  Status status[3];
  const char *undo;   // what the bottom button undoes, or nullptr when it is HANDLE
  const char *badge;  // short warning, or nullptr
};

// Each labels the buttons that do something, beside the buttons themselves, and draws only when the
// content differs from what is already on the panel. `quick` skips the flash but leaves faint traces.
void showAnimal(const AnimalView &v, bool quick = false);
void showMessage(const char *title, const char *line1, const char *line2, const char *line3 = "");
void showMenu(const char *const *items, size_t count, size_t selected);  // always quick
void showInfo(const char *const *lines, size_t count);                   // always quick

// After deep sleep the panel still shows its image but the copy in memory is gone. This runs `draw`
// without updating the panel; if the result is what the panel shows, quick updates work again.
void recallScreen(void (*draw)());
