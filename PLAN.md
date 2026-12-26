# Pet Feeding Display — Plan

_Last updated: 2026-12-10_

## Goal
A status tag at each enclosure that shows FED or HUNGRY. Pressing a button on the tag logs a feeding. Feeding state is shared between both keepers, and SnekLog gets a copy of the history later.

## Architecture
- **Tags:** one CrowPanel e-paper board per enclosure, all running the same firmware. Each tag talks to the Pi over WiFi using HTTP.
- **Pi 4 (server):** Python + SQLite. It is the source of truth for animals, schedules, tag assignments and the event log. It serves a web page for the dashboard and for settings.
- **Dashboard:** the Pi's web page. Later, a 7" touchscreen on the Pi will show it in a full-screen browser.
- **SnekLog:** gets a downstream sync only, added later. Its API access is still pending (Avery is emailing SnekLog).
- **No MQTT broker.** Plain HTTP is enough.

## Modularity requirements
- Everything is managed from the web page, and nothing is hardcoded.
  - **Animals:** add, rename, change the interval, set one or two buttons, retire (history is kept).
  - **Tags:** a new tag registers itself by MAC address and appears as "unassigned"; assign it to an animal from the web page.
  - Swapping or moving a tag means reassigning it on the web page. The tag picks up the change at its next check-in.
- Each tag draws a layout that fits its own screen size (2.13" and 4.2" for now).

## Feeding logic
- **Day boundary:** midnight local time (America/Chicago, DST-aware).
- **Storage:** only the timestamp of the last feeding is stored. The FED/HUNGRY status is calculated from it; there's no stored "fed" flag.
- **Due date:** the date of the last feeding plus N days. Daily feeders use N = 1.
- **5:00 AM flip:** on or after the due date, the display shows HUNGRY at 5:00 AM, unless a feeding was already logged that day.
  - Purpose: no false HUNGRY at 1 AM bedtime, and a 4 AM feeding skips that day's flip.
- **Buttons:**
  - **FED:** logs a feeding.
  - **REFUSED:** two-button animals only. Logs a refusal; the due date does not change (option C).
  - **Long press on FED (about 2 s):** undoes the last event.

## Display content
- **FED:** animal name; "FED"; date and time of the feeding; "Due:" date (hidden for daily feeders).
- **HUNGRY:** animal name; "HUNGRY"; last fed date and time; last refused date and time if it's newer than the last feeding.

## Tag behavior
- Deep-sleeps between wakes. Wakes on:
  - a button press
  - 5:00 AM on the due date
  - a daily check-in (time sync and config changes)
- Button presses made while offline are queued and sent when the tag reconnects.

## Hardware
| Item | Status | Notes |
|---|---|---|
| CrowPanel 2.13" e-paper (DIE01021S) | Ordered (1) | ESP32-S3, WiFi, Menu/Back/rotary, SH1.0 battery socket |
| CrowPanel 4.2" e-paper | Ordered (1) | Same family, larger screen |
| CrowPanel 2.9" | Discontinued | Not using |
| Pi 4 | Have | Raspberry Pi OS 64-bit desktop |
| Pi 7" touchscreen | Later | For the dashboard |
| TinyCircuits 1500 mAh LiPo (ASR00073) | Optional, later | Native JST-SH plug. **Polarity likely reversed vs CrowPanel. Verify with a multimeter before first connect.** |

**Power:** USB is the default. The battery is a nice-to-have and isn't needed for development.

## Battery notes (for later)
- The board's charger is a 4054-type that charges to 4.2 V. Charge current is estimated at 333–500 mA (unconfirmed).
- The 3.3 V supply is an RY3420 buck converter, so the board may brown out around 3.3–3.4 V.
- The battery's protection circuit cuts off at 2.5 V. The firmware should show LOW BATT and stop at about 3.4 V, if the board has a way to read battery voltage (unconfirmed).
- The power LED may drain the battery. Check whether it stays lit when running on battery alone.

## Prep while boards ship
- [ ] Flash the Pi 4 with Raspberry Pi OS 64-bit (desktop). Enable SSH, set a DHCP reservation and a hostname.
- [x] 2.4 GHz WiFi available
- [ ] Install Arduino IDE or PlatformIO with the ESP32 board package. Install the CH340 driver if needed. Use a USB-C data cable.
- [ ] Multimeter for the battery polarity check

## Build order
1. Pi server: database, tag API, dashboard and settings web page. Test it with a simulated tag.
2. Tag firmware: display driver (checked against Elecrow's example code), buttons, WiFi, sleep/wake.
3. Bring up the first tags on USB.
4. Battery validation: polarity, sleep current, low-battery cutoff.
5. Order the remaining tags. Buy them all in one batch to avoid hardware variation.
6. Pi 7" touchscreen kiosk.
7. SnekLog sync.

## Open items
- Which display driver chip the 2.13" has: SSD1680Z or JD79661 (varies by batch).
- Whether the board can read its battery voltage.
- SnekLog API access.
