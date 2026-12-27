// Pins from the Elecrow schematics; see PLAN.md.
#pragma once
#include <cstdint>

constexpr int PIN_FED = 2;      // Menu button
constexpr int PIN_REFUSED = 1;  // Exit button
constexpr int PIN_SYNC = 5;     // Rotary press: check in now
constexpr int PIN_SCK = 12, PIN_MOSI = 11, PIN_EPD_POWER = 7;

#if defined(BOARD_213)
constexpr char BOARD_NAME[] = "CrowPanel 2.13";
constexpr int PIN_CS = 14, PIN_DC = 13, PIN_RES = 10, PIN_BUSY = 9, PIN_LED = 19;
// The controller is 128 wide; only the first 122 are visible (the top rows in landscape).
constexpr int NATIVE_W = 128, NATIVE_H = 250, ROTATION = 1;
constexpr int SCREEN_W = 250, SCREEN_H = 122;
#elif defined(BOARD_42)
constexpr char BOARD_NAME[] = "CrowPanel 4.2";
constexpr int PIN_CS = 45, PIN_DC = 46, PIN_RES = 47, PIN_BUSY = 48, PIN_LED = 41;
constexpr int NATIVE_W = 400, NATIVE_H = 300, ROTATION = 0;
constexpr int SCREEN_W = 400, SCREEN_H = 300;
#else
#error "Build with BOARD_213 or BOARD_42"
#endif
