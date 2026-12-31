# Pet Feeding Display — Plan

_Last updated: 2026-12-28_

## Goal
A status tag at each enclosure that shows whether the animal needs feeding, cleaning or handling. Pressing a button on the tag logs a feeding or handling. This is shared between both keepers, at home or away. This replaces SnekLog (decided 2026-12-26).

## Architecture
- **Tags:** one CrowPanel e-paper board per enclosure, all running the same firmware. Each tag talks to the Pi over WiFi using HTTP.
- **Pi 4 (server):** Python + SQLite. It is the source of truth for animals, schedules, tag assignments and the event log. It serves a web page for the dashboard and for settings.
- **Dashboard:** the Pi's web page. Later, a 7" touchscreen on the Pi will show it in a full-screen browser.
- **Access away from home:** Tailscale (private VPN) on the Pi and both keepers' phones, opening the same web page. No router ports are opened. Tags keep using home WiFi. If the Pi or home internet is down, there is no access from away.
- **SnekLog:** replaced, so no sync. Its history was imported on 2026-12-27 and nightly backups run.
- **No MQTT broker.** Plain HTTP is enough.

### Server (`server/`)
- nginx on port 80 is the only thing the network reaches (`server/nginx.conf`, Avery, 2026-12-27). It passes `/video/api/ws` to go2rtc (1984) and everything else to Flask + waitress (8081); both listen on the Pi only. All run by systemd. The database is `/var/lib/pet-tracking/pets.db`, outside the repo.
- Install or update on the Pi: `bash server/install.sh` as the normal user.
- Tests: `python server/tests/test_server.py`.
- No login. Anyone on the home network can use it, so don't expose the port to the internet. Away from home, use Tailscale only.
- Timezone, the HUNGRY time and the tag check-in interval are on the Settings page (defaults: America/Chicago, 5:00 AM, 15 minutes).

**Tag firmware (`tag/`):** built per screen size from the same source.
- **Flashing (Avery, 2026-12-27):** plug the tag into the Pi by USB, then Settings > Tags > "Add or update a tag". The Pi builds the firmware itself with PlatformIO (`server/install.sh` sets it up), writes it, sends the WiFi details, waits for the tag to connect, then asks which animal it's for (`server/flash.py`). The screen size is guessed from the USB chip and can be changed.
- The firmware holds no secrets. The WiFi details for tags are entered on that page and kept on the Pi in `/var/lib/pet-tracking/tag-wifi.json`, outside the database so they aren't in the backup. The tag gets them and the Pi's hostname over USB and saves them in its flash.
- The 4.2" (Zuul since 2026-12-28) has 2.0.0. The 2.13" is on hold and off the tag list; it still has 1.3.1, which uses the old port 8080. The 2.13" build still compiles, but its version of the new layout has never been looked at.
- Finds the Pi by hostname once, then remembers its IP and looks it up again only if that stops answering.
- Joins the strongest access point, because the house has a mesh with one network name.
- `preview_213` and `preview_42` builds print sample screens over USB for checking layouts.

**Tag API:** one call, `POST /api/tag/sync`, registers the tag, checks in and sends queued presses.
- Request: `mac`, `board`, `width`, `height`, `firmware`, `events: [{id, type, animal_id, at}]`. `type` is `fed`, `refused`, `clean` (full clean), `handled`, `in_shed` or `shed` (shed complete); `at` is UTC epoch seconds, or null for "now".
- There is no undo in the API: the tag holds an entry for 5 seconds and drops it if it's undone.
- Each event `id` must be unique per tag forever (also across reboots). Resending the same `id` is safe.
- `animal_id` is the animal the tag was showing when pressed, so queued presses survive a reassignment.
- Response: `server_time`, `next_wake` (the next check-in or the HUNGRY time, whichever is sooner), per-event `results`, `tz` and `flip_minutes` (so a tag can work out its status offline), and `animal` (name, page address for the QR code, when it was last fed, cleaned and handled with each interval, whether it's in shed, and the statuses the server works out; or null if unassigned). Drop an event from the queue once it has any result.

## Modularity requirements
- Everything is managed from the web page, and nothing is hardcoded.
  - **Animals:** add, rename, change the interval, retire (history is kept).
  - **Tags:** a new tag registers itself by MAC address and appears as "unassigned"; assign it to an animal from the web page. Remove takes a tag off the list after a warning; one that's still powered on comes back as unassigned.
  - Swapping or moving a tag means reassigning it on the web page. The tag picks up the change at its next check-in.
- **4.2" tags only (Avery, 2026-12-27).** The 2.13" is on hold: its code, build and notes stay, but new tag work is designed, built and checked for the 4.2" only.

## Feeding logic
- **Day boundary:** midnight local time (America/Chicago, DST-aware).
- **Storage:** only the timestamp of the last feeding is stored. The FED/HUNGRY status is calculated from it; there's no stored "fed" flag.
- **Due date:** the date of the last feeding plus N days. Daily feeders use N = 1.
- **5:00 AM flip:** on or after the due date, the display shows HUNGRY at 5:00 AM, unless a feeding was already logged that day.
  - Purpose: no false HUNGRY at 1 AM bedtime, and a 4 AM feeding skips that day's flip.

## Buttons
The same on every tag. Each on-screen label sits on the right edge beside its real button.
- **FEED** (top, the Menu button): logs a feeding.
- **HANDLE** (bottom, the Exit button): logs that the animal was handled.
- **Switch** (middle, shown as a menu symbol): a spring-loaded switch that returns to center, not a wheel, though Elecrow calls it "rotary". Push it up, down or in. Any of them opens a menu with, in order:
  - clean (resets the cleaning reminder, counts as full clean)
  - refused food (doesn't change the due date)
  - in shed
  - shed complete
  - update (formerly: check in now)
  - tag info
- **In the menu:** each push up or down moves one item, push in to select, Exit to go back. It closes after 30 s.
- **Menu movement (agreed 2026-12-28):** the menu is drawn once, and a small arrow on the left points at the selected item. Only the arrow changes, with the fast redraw.
  - One push moves one item, however far or long it's pushed, and the list wraps around at both ends. After each move the switch is ignored until the screen has redrawn and the switch is back at center (Avery, 2026-12-28).
  - The same goes for pushing in, so you can't select an item the arrow isn't pointing at.
  - The display is reset once when the menu opens, not before every move. Measured on the 4.2": about 0.6 s a move, 0.8 s for a press and 1.45 s for a full redraw.
  - To test by eye on the 4.2": a shorter ink step for the arrow (about 0.2 s less), if a slightly lighter arrow is acceptable.
- **Undo (agreed 2026-12-28):** always on the bottom button. After anything is logged, its label changes from HANDLE to UNDO and what was logged, for 5 seconds. Pressing it in that time cancels the entry; otherwise the entry is sent to the Pi and the label changes back to HANDLE.
  - The labels: UNDO FEED, UNDO HANDLE, UNDO CLEAN, UNDO REFUSED FOOD, UNDO IN SHED, UNDO SHED COMPLETE. The FEED label never changes.
  - The 5 seconds start once the undo label is on the screen. The bottom button is ignored until then, so a press meant for HANDLE can't cancel something by surprise.
  - A status that changes does so at once, in the same redraw as the label, and goes back if the entry is canceled.
  - Entries made from the menu return to the main screen. There is no separate "logged" screen.
  - NOT SENT and OFFLINE are hidden while an undo label is up, because the longest labels need that space.
  - FEED and the switch keep working during the 5 seconds. Using one keeps and sends the first entry, and a new entry gets its own undo label. HANDLE has to wait for its label to come back.
  - The press is saved on the tag straight away, so it's still sent after a power cut.
  - FEED again within 60 seconds is ignored, and so is HANDLE, unless the entry was canceled. Later fixes are made on the web page; the menu has no undo.
- **Redraws (agreed 2026-12-28):** a press uses the fast no-flash redraw, so the status and the undo label show sooner. A full redraw follows when the 5 seconds run out or the entry is canceled, to clear any traces.
  - The fast redraw needs the picture that's on the screen now, which is lost in deep sleep. On waking, the tag draws the old screen in memory first, then applies the press.
  - To check by eye on the 4.2": whether the fast redraw leaves traces.

## Display content
**Layout (4.2", agreed 2026-12-28):**
- **Name:** centered at the top across the full width, with a line under it just above the FEED label.
- **Statuses:** down the left side, starting under the line, in this order. Only the status itself, no dates or other details.
  - JUST FED, FED or HUNGRY
  - CLEAN or DIRTY
  - HAPPY, LONELY or IN SHED
- HUNGRY, DIRTY, LONELY and IN SHED are white on black, so a tag that needs attention stands out from across the room.
- **QR code:** centered top to bottom, just left of the switch symbol, about 1 inch square.
- **NOT SENT** and **OFFLINE** show at the bottom left.

**What the statuses mean:**
- **JUST FED / FED / HUNGRY (Avery, 2026-12-28):** an animal fed less often than every 2 days is JUST FED for 48 hours after a feeding, then FED, then HUNGRY when it's due. Animals fed every day or every other day are only FED or HUNGRY. The web page still says FED for both.
- **CLEAN / DIRTY (decided 2026-12-28):** DIRTY from 5:00 AM on the day a full clean is due.
- **HAPPY / LONELY / IN SHED (decided 2026-12-28):** each animal gets an optional handle interval in days, set on its page.
  - LONELY from 5:00 AM on the day handling is due, or if it was never handled; HAPPY otherwise. HANDLE resets it. With no interval it's never LONELY.
  - IN SHED replaces both from an "in shed" entry until a "shed complete" entry. HANDLE still logs and resets the interval during a shed. If the interval ran out meanwhile, LONELY shows straight after.
  - The web page has a due icon for handling (a hand), like the ones for feeding and cleaning. Animals in shed are left out of it.
  - Those are the only two shed entries. They replaced pre-shed and the good, partial and stuck types.
- **QR code (decided 2026-12-28):** opens the full animal page at `http://critterdex.local/animals/<id>`, so a pet sitter on the house WiFi can scan it. To test: an Android phone, because some may not open `.local` addresses.

## Tag behavior
- Nothing is sent until its 5 seconds for undo are over.
- Deep-sleeps between wakes. Wakes on:
  - a button press
  - 5:00 AM, when statuses change
  - a regular check-in (time sync, config changes and feedings logged elsewhere). Every 15 minutes while on USB power, set on the Settings page; lengthen it if tags move to battery.
- Button presses made while offline are queued and sent when the tag reconnects. The tag shows NOT SENT and retries every minute for 5 minutes, then every 15 minutes.
- WiFi work runs in the background, so buttons respond while a tag is sending. The tag shows SYNCING after "update" is chosen in the menu, until the Pi answers.
- FEED or HANDLE pressed again within 60 s is ignored, so impatient presses don't log extra entries.
- A feeding logged on the web page or another tag doesn't show on a sleeping tag until its next check-in.

## Hardware
| Item | Status | Notes |
|---|---|---|
| CrowPanel 2.13" e-paper (DIE01021S) | Have (1), on hold | No further development. ESP32-S3, WiFi, Menu/Back/rotary, SH1.0 battery socket |
| CrowPanel 4.2" e-paper | Have (1) | The tag for every enclosure. Same family, larger screen |
| CrowPanel 2.9" | Discontinued | Not using |
| Pi 4 | Have | Raspberry Pi OS 64-bit desktop |
| Pi 7" touchscreen | Later | For the dashboard |
| TinyCircuits 1500 mAh LiPo (ASR00073) | Optional, later | Native JST-SH plug. **Polarity likely reversed vs CrowPanel. Verify with a multimeter before first connect.** |

**Power:** USB is the default. The battery is a nice-to-have and isn't needed for development.

### Board pins
From the Elecrow schematics. Button pins (both boards) and 4.2" display pins also match Elecrow's example code. Both boards are ESP32-S3 with 8 MB flash and 8 MB PSRAM.

| Function | 2.13" | 4.2" |
|---|---|---|
| USB serial chip | CH340K (USB ID 1A86:7522) | CH340C (USB ID 1A86:7523) |
| Display SCK / MOSI | 12 / 11 | 12 / 11 |
| Display CS / DC | 14 / 13 | 45 / 46 |
| Display RES / BUSY | 10 / 9 | 47 / 48 |
| Display power enable (HIGH = on) | 7 | 7 |
| Menu / Exit buttons | 2 / 1 | 2 / 1 |
| Rotary up / down / press | 6 / 4 / 5 | 6 / 4 / 5 |

### Display bring-up (tested 2026-12-26)
Text and all five button inputs work on both boards with `display-test/`. Full refresh takes about 0.7 s on the 2.13" and 1.2 s on the 4.2".
- **2.13" usable area:** 250 x 122 in landscape. Controller memory is 128 rows; the bottom 6 are hidden, so layouts must stay in the top 122.
- **2.13" mirroring:** panel setting register 0x00 needs 0xF3, not Elecrow's 0xF7, or our image comes out mirrored.
- **Quick refresh:** moving through the menu uses Elecrow's no-flash waveform (about 0.65 s in total on the 2.13"). Leaving the menu does a full refresh to clear any traces.
- **Button positions:** all on the right edge. Label heights in `tag/include/board.h` come from Elecrow's photos and drawings.

### Vendor sources
Schematics, manuals and example code. Vendor PDFs are kept locally in `CrowPanel docs/`, which is git-ignored.
- 2.13": https://github.com/Elecrow-RD/CrowPanel-ESP32-2.13-E-paper-HMI-Display-with-122-250
- 4.2": https://github.com/Elecrow-RD/CrowPanel-ESP32-4.2-E-paper-HMI-Display-with-400-300

## Battery notes (for later)
- The board's charger is a 4054-type that charges to 4.2 V. Charge current is estimated at 333–500 mA (unconfirmed).
- The 3.3 V supply is an RY3420 buck converter, so the board may brown out around 3.3–3.4 V.
- The battery's protection circuit cuts off at 2.5 V. The firmware should show LOW BATT and stop at about 3.4 V, if the board has a way to read battery voltage (unconfirmed).
- The power LED may drain the battery. Check whether it stays lit when running on battery alone.

## Prep while boards ship
- [x] Flash the Pi 4 with Raspberry Pi OS 64-bit. Enable SSH and set a hostname.
- [x] DHCP reservation for the Pi (WiFi address; Ethernet would need its own).
- [x] 2.4 GHz WiFi available
- [x] Toolchain: PlatformIO in VS Code (chosen over Arduino IDE). Core 6.2.0 installed, CH340 driver working. The ESP32 platform downloads with the first build.
- [ ] Multimeter for the battery polarity check

## Build order
1. Pi server: database, tag API, dashboard and settings web page. Done: installed and running on the Pi (2026-12-26).
2. Tag firmware: display driver, buttons, WiFi, sleep/wake. Written and flashed to both boards (2026-12-26); the 4.2" has had 1.4.0 since 2026-12-27. Tests put off for now: a press while the Pi is offline, the 5:00 AM change to HUNGRY, and the server starting after a Pi reboot. 2.0.0 (the new layout, QR code, undo and menu) has been on the 4.2" since 2026-12-28, flashed from a PC for testing.
3. Bring up the first tags on USB. Done (2026-12-26).
4. Battery validation: polarity, sleep current, low-battery cutoff.
5. Order the remaining tags, all 4.2". Buy them all in one batch to avoid hardware variation.
6. Pi 7" touchscreen kiosk.

Replacing SnekLog comes before the touchscreen, and doesn't wait for steps 4 and 5:
1. Tailscale on the Pi: done (2026-12-26). Avery's phone reaches the dashboard through it on and off WiFi (2026-12-27). The other phone: not confirmed.
2. Nightly database backup to a private GitHub repo (`server/backup.py`, set up with `server/setup_backup.sh`). Runs at 3:30 AM, or at the next start if the Pi was off. The dashboard warns if none has worked for 2.5 days. Tested on the Pi, including a restore from GitHub. Back on since 2026-12-27, after the SnekLog import.
3. Add and remove feedings on the web page with a date and time. Done (2026-12-27).
4. Everything else used in SnekLog. Done (2026-12-27): weights, sheds, cleanings and notes can be logged, and the animals' profiles and photos are imported.
5. Import SnekLog's history: feedings, cleanings, sheds and weights. Done (2026-12-27), from the export in `sneklog-dump`: 22 feedings, 10 cleanings, 4 sheds and 7 weights. Anything logged in SnekLog after that export still has to be added by hand.

## Cameras, sensors and outlets
Goal: show live camera video, temperature and humidity, and switched outlets on the dashboard. This is part of the reason for going fully local.

**Cameras:** TP-Link Tapo (C210 and similar), one per enclosure. Added on the web page under Settings, Cameras (2026-12-28).
- Tested from the Pi on 2026-12-27 with Cordelia's, Graham's and Jack's cameras: login works and both streams are readable over RTSP (port 554; ONVIF is on 2020). The ports stay closed until a Camera Account is set up in the Tapo app.
- `stream1` is 2304x1296 (1920x1080 on Jack's) and `stream2` is 640x360, both H.264 at 25 fps. Browsers play H.264, so the Pi shouldn't need to convert video.
- TP-Link allows only two of SD recording, Tapo Care and third-party streaming at once. We use SD recording and no Tapo Care, so streaming fits.
- **Adding a camera** (Avery, 2026-12-28): the page explains the Camera Account steps in the Tapo app, then asks for the animal and IP address. The login can be left blank to reuse another camera's. The Pi logs in and asks for both streams before saving, and says what's wrong if it can't (`server/video.py`).
  - Addresses and logins are in `/var/lib/pet-tracking/video/cameras.json`, readable only by the server's user. They're **not backed up on purpose**, so after a rebuild each camera shows "needs its address and login".
  - The menu names in the instructions are from TP-Link's support pages. The Third-Party Compatibility tip is from a TP-Link forum reply and hasn't been checked in the app.
- go2rtc 1.11.0 relays the video to browsers: service `pet-tracking-video`, settings in `server/go2rtc.yaml`, all installed by `server/install.sh`. systemd restarts it when `cameras.json` changes, which interrupts every camera for a second or two.
  - Browsers reach only its video address, through nginx, with no login, like the dashboard. Its settings pages stay off because they can expose the camera login. The player files are in `server/static/video`.
  - Plays in Edge on a PC, muted from the start so it autoplays. Low and high quality both work.
  - All three low-quality streams plus one high-quality stream ran at a full 25 fps for 40 s, using about 6% of one CPU core.
- Built into the dashboard, with cameras assigned to animals on the web page: done (2026-12-27).
- Still to do: watch it on a phone, then away from home over Tailscale.

**Temperature/humidity sensors and switched outlets:** all Govee.
- **Read-only (Avery, 2026-12-27): never switch an outlet, by any route, including in tests. Live animals depend on them.** Bluetooth is for listening to broadcasts only: no connections, no commands. One exception (Avery, 2026-12-30): the Pi may send the outlets standard scan requests, which only ask for their broadcast data. The dashboard shows state and has no switch (confirmed by Avery, 2026-12-30). Why switching doesn't work today, and what it would take, is at the top of `server/sensors.py`.
- A 40-second scan from the Pi's permanent spot (2026-12-27) heard ten H5075 sensors, three H5082 dual outlets and one H706C. Bluetooth has been on since the sensor listener was installed.
- H5075 broadcasts temperature, humidity and battery without a connection: manufacturer ID 0xEC88, then a zero byte, a 3-byte number N, and a battery byte. Celsius is N / 10000, humidity is (N mod 1000) / 10. Readings matched the displays on Graham's and Jack's cameras.
- **Adding a sensor (built 2026-12-27):** "Add a sensor" is on each animal's page and Settings > Sensors. It lists the sensors the Pi hears with live readings; pick the one that matches the sensor's screen, name it and choose the animal. An animal can have several.
  - `server/sensors.py` is the listener, a separate service (`pet-tracking-sensors`, set up by `server/install.sh`, which also turns Bluetooth on). It scans passively, without transmitting, except when it asks the outlets for their state. `server/govee.py` reads the broadcasts. All ten sensors come through this way.
- Each sensor matched to its animal on the web page: done (2026-12-27), all ten. Only one is assigned to a named range so far.
- **H5082 on/off (confirmed 2026-12-30):** it sends only its name unless a scan request asks for more. The reply is manufacturer ID 0x8843, then `ec 00 02 01` and a state byte: 2 = left on, 1 = right on, 3 = both, 0 = both off. All three went from 3 to 0 at 7:30 PM, when their timers switched off, and turning on only Zuul's right outlet gave 1. The layout comes from the open-source `virtuald/govee-ble-plugs`.
- **Outlets on the dashboard (built 2026-12-30):** they're under Sensors, which has a tab per type: Temperature/Humidity, Outlets and Thermostats (empty until the Inkbirds are added), as does the Environment page (Avery, 2026-12-30); each type has its own table and form. "Add a sensor" lists everything the Pi hears. An H5082 is a pair with a name; **each outlet in it has its own label, color (None unless one is picked, drawn in gray) and animal** (Avery, 2026-12-30), or no label if nothing is plugged in. Tables: `outlet_pairs` and `sockets`.
  - Once a minute the listener asks the outlets for their state, for up to 5 seconds. The radio's accept list limits that to the outlets, so the battery sensors aren't asked. A pair not heard for 5 minutes shows ??.
  - **Outlet history (Avery, 2026-12-30):** each answer is kept like a sensor reading: one row per outlet per minute for 24 months, with the animal it was on at the time, in `readings.db` (about 90 MB per pair for the full 24 months, not backed up). The "History" button on a pair's card opens its page, with an on/off graph per outlet and the same periods and dates as the sensors. Past 62 days it shows hours on per day instead. There's no outlet graph on the animal page on purpose.
  - The Govee app shows each pair's WiFi address, which is one below the Bluetooth address the Pi hears (true for all three). Every page shows the app's version.
  - Zuul's pair was added as the test. Avery is adding the other two.

## Dashboard design (decided 2026-12-27)
Modeled on SnekLog's collection page, always dark. On the Pi since 2026-12-27. All of its data is real since the SnekLog import that day.
- **Menu at the top:** Home, Records, Webcams, Environment, Settings. Animals, Tags, Cameras and Sensors are under Settings. Pages opened from the menu don't repeat their name as a title.
- **Due icons:** Feeding, Maintenance, Shedding, Weight and Handling sit at the right of the menu on every page (a row under it on phones). Each has a count of what's overdue or due by tomorrow, red if anything is overdue, and opens a list that links to the log form (Avery, 2026-12-27, from SnekLog). Shedding lists who is in shed, the no-handling time, which lasts until "Shed complete" is logged on the web page or a tag. The plus at the far right opens the log form. The Feeding and Maintenance headers open pages that log several animals at once.
- **Custom reminders** (Avery, 2026-12-27): `server/reminders.py`. A title, a category (Maintenance, Health, Supplies, Other), one or more animals or none, a first due date, an optional repeat in days, weeks or months, an optional heads-up some days before, and a note. They're on a tab under Records and on each animal's page, and show under a bell in the menu and on the calendar.
  - The heads-up (blue) is cleared on its own and doesn't move the due date. From the due date it's red until it's completed or skipped; both go in the history and start the next round from that day. It can be completed early but not skipped early.
  - Several animals get a reminder each, so their dates stay separate. These replaced the short-lived list of maintenance jobs.
  - Only the first due date is stored (`reminders` table). Later ones are worked out from the latest entry in `reminder_log`, so removing a mistaken entry from the history puts the reminder back.
- **Home:** one tile per animal with photo, sex, weight, name, full name and morph, status, last fed and due date. Hungry animals first. Four across on a PC, two on a phone. Only Feed is on the tile; Refused and Undo are on the animal's page.
  - Tiles also show cleaning, weighing and handling when they're due, and in shed. The Feeding list page (opened from the Feeding panel's header) groups what's due by food and logs several animals at once.
- **Animal page:** facts, a status card each for feeding, full clean, weight, shed and handling, Feed/Refused/Undo with the usual meal, live camera, sensors, a timeline, a weight chart, custom reminders and history.
- **Records:** a month calendar (logged, due, overdue, and likely repeats) the full history with filters, and custom reminders.
- **Care records:** cleaning, weights, sheds, handling and notes are in the `care` table; feedings stay in `events`. Undo on the web page removes the latest feeding or refusal; a tag undoes an entry before sending it. Any entry can be added, edited or removed with a date and time. Only a "Full clean" resets the cleaning reminder. Cleaning is now called Maintenance (Avery, 2026-12-27). Handling has an optional interval (2026-12-28). SnekLog had none logged, so none was imported.
- **Usual meal:** each animal has one, and Feed on a tag or the web page logs it.
- **Left out of SnekLog's features:** clutches, reports and cage cards, shopping list, medications (Avery, 2026-12-27: leave alone for now; a Health reminder covers simple cases).
- **Webcams:** every camera live and muted; tap one for high quality. The dashboard has its own player (`server/static/video/embed.html`), shown in a frame. A browser set to block all autoplay, muted video included, shows "No video from this camera"; allow autoplay for the site (found in Firefox, 2026-12-27).
- **Environment:** each animal has named temperature and humidity ranges (Bask, Enclosure, Hide and so on), kept in its settings. A sensor is assigned to an animal, then to one of that animal's ranges, and is checked against it. No range means no warnings (Avery, 2026-12-27). Outlets are drawn as pairs, left on the left and right on the right, dark with an outline in their color when off, and glowing in it when on. An animal's page shows only its own outlets, in the same position (Avery, 2026-12-30).
- **Sensor graphs:** each added sensor's page opens on the last 4 hours, with buttons for 60 minutes, 4, 12 and 24 hours, week, month and year, plus any start and end date and time. `server/readings.py` keeps one row per sensor per minute for 24 months, then deletes it (Avery, 2026-12-27); ten sensors need 1-2 GB of the 32 GB card. Rows are stored with the animal the sensor was on at the time. An hourly copy keeps long graphs quick. It's in its own file, `/var/lib/pet-tracking/readings.db`, and **isn't backed up on purpose** (Avery, 2026-12-27).
  - Sensor cards (animal page and Environment) are one link to the sensor's page. Their graph shows the last 4 hours of temperature (scale on the left) and humidity (scale on the right). Every graph's scale runs from the lowest to the highest of the readings and the range's limits (Avery, 2026-12-27).
  - The listener saves once a minute, to spare the memory card. While the "Add a sensor" page is open it saves the latest readings every 5 seconds, so they can be matched to a sensor's screen.
- **Photos:** each animal has a gallery with as many photos as you like. One is the highlight, shown on Home and everywhere else (`animals.photo`; the rest are in the `photos` table). Files are in `/var/lib/pet-tracking/photos`, included in the nightly backup.
- **SnekLog's data is the correct data.** The eight animals' profiles, usual meals, reminders, target ranges and main photos were imported on 2026-12-27. So was the history, which replaced all the example entries.

## Open items
- Tags sometimes can't reach the Pi for a short spell after joining WiFi (both tags at once, cause unknown; Pi WiFi power saving ruled out). The tags retry and buttons keep working, so this only delays an update.
  - Untested idea: the mesh drops the tag's broadcast (ARP) request for the Pi. That would fit tags often getting through right after the mDNS lookup. A ping from a PC wouldn't show it, because the PC already has the Pi's address cached.
  - Next step: compare a spell of failures with the Pi on Ethernet.
- [Done 2026-12-26] Which display driver each board has. Both of ours use the same type, and the tag firmware drives it. Elecrow ships two incompatible command sets per size and the firmware supports only ours, so check this again before ordering more tags.
  - 2.13": SSD1680Z or JD79661 (Elecrow's `arduino-v1.2` code uses a different command set from its original SSD1680 code). Ours is the v1.2 (non-SSD1680) type, so most likely JD79661: BUSY idles high and it refreshes with that command set.
  - 4.2": SSD1683, or a different driver on boards with a green round sticker on the back. Ours is the green-sticker type: its factory firmware exactly matches Elecrow's image for that variant. Use the `arduino_A_green_circular_sticker_on_the_back` example code.
  - Firmware can tell the two types apart at startup: after a reset, BUSY idles high on ours; SSD16xx should idle low. `display-test/` does this check and has a working full refresh for both boards.
- Whether the board can read its battery voltage.
- [Done 2026-12-27] Which SnekLog records besides feedings are needed, and whether SnekLog can export its history: cleanings, sheds and weights, and yes.
- [Done 2026-12-27] Manually add/remove feedings from db via web GUI (with date/time).
- [Done 2026-12-27, on the 4.2"] Migrate "Refused" button to up/down menu on tags, replace with "Maintenance" button to log enclosure maintenance.  With the "Refused" tucked away, there's no reason to differentiate tag types - all animals will now get fed & refused (all animals get maintenance as well).
- [Done 2026-12-27] Help get this transformed into an easy one-click 'mobile app' type approach on IOS. The app is named Critterdex and has its own icon (`server/static/icon.svg`; the PNGs are made from it). Adding it to the home screen opens it full screen. Use the Tailscale address, which works on and off the home WiFi.
- Embed camera controls (all cameras are PTZ)
- [Done 2026-12-30, read-only] Onboard outlets.  Start with read-only (reading status from outlets).  Not sure if there's any reason to expand this to control, but maybe.
- Onboard thermostats (different brand, need to identify if this is possible)
- Alerting/notification (push, text, e-mail, ???)

## Scratchpad ideas
- Rank 1: Authentication: read-only (visitors), read-and-log (pet sitters), read-write (admins)
- Rank 2: hostname-then-ip: Have tags attempt to connect via hostname first then by IP (maybe just query first and on a failed query attempt to connect by ip).  This helps alleviate static ip requirements, assuming DNS works.  Server/collector needs to respond with hostname:ip in payload during communications and tags need to evaluate/update local code with any changes.
- Rank 3: HTTPS instead of HTTP
- Rank 4: Add temp/humidity sensors to tags? Would only log data on tag update interval (current: 15min), but might be helpful for tracking wet tank temps which don't drift a lot.
- Rank 5: Cloud-native: Run UI in the cloud, require on-prem 'collector' (pi) node, associate sensors/cameras/tags/??? with specific collectors

## Notes for Claude
- Temporary things to deal with later go in DEBT.md, not here.
- SnekLog export is in the sneklog-dump folder and has been gitignored.
