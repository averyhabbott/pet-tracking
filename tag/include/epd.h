#pragma once
#include <cstdint>

void epdBegin();
// Full refresh from a NATIVE_W x NATIVE_H buffer (1 = white), then panel sleep.
bool epdShow(const uint8_t *image);
// Quicker update without the flash. `old` must be exactly what the panel shows now.
// Leaves faint traces, so follow up with a full refresh before leaving it on screen.
// The panel stays ready for the next one, which saves a reset. Call epdSleep() when done.
bool epdShowFast(const uint8_t *image, const uint8_t *old);
void epdSleep();
