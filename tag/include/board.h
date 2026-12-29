// Pins from the Elecrow schematics; see PLAN.md.
#pragma once
#include <cstdint>

constexpr int PIN_FED = 2;          // Menu button
constexpr int PIN_HANDLED = 1;      // Exit button
constexpr int PIN_UP = 6, PIN_DOWN = 4, PIN_SELECT = 5;  // The switch; Elecrow calls it "rotary"
constexpr int PIN_SCK = 12, PIN_MOSI = 11, PIN_EPD_POWER = 7;

// The buttons are all on the right edge: Menu at the top, the switch, then Exit. The *_Y
// values are where each one sits beside the screen, from Elecrow's photos and drawings.
#if defined(BOARD_213)
constexpr char BOARD_NAME[] = "CrowPanel 2.13";
constexpr int PIN_CS = 14, PIN_DC = 13, PIN_RES = 10, PIN_BUSY = 9, PIN_LED = 19;
// The controller is 128 wide; only the first 122 are visible (the top rows in landscape).
constexpr int NATIVE_W = 128, NATIVE_H = 250, ROTATION = 1;
constexpr int SCREEN_W = 250, SCREEN_H = 122;
constexpr int TOP_BUTTON_Y = 10, SWITCH_Y = 61, BOTTOM_BUTTON_Y = 112;
#elif defined(BOARD_42)
constexpr char BOARD_NAME[] = "CrowPanel 4.2";
constexpr int PIN_CS = 45, PIN_DC = 46, PIN_RES = 47, PIN_BUSY = 48, PIN_LED = 41;
constexpr int NATIVE_W = 400, NATIVE_H = 300, ROTATION = 0;
constexpr int SCREEN_W = 400, SCREEN_H = 300;
constexpr int TOP_BUTTON_Y = 68, SWITCH_Y = 170, BOTTOM_BUTTON_Y = 270;
#else
#error "Build with BOARD_213 or BOARD_42"
#endif
