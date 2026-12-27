#pragma once
#include <cstdint>

void epdBegin();
// Full refresh from a NATIVE_W x NATIVE_H buffer (1 = white), then panel sleep.
bool epdShow(const uint8_t *image);
