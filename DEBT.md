# Technical debt

Temporary things that need to be dealt with later. Delete an entry once it's cleared. Planned features are in PLAN.md.

## Broken or switched off until fixed
- **Tags can't reach the Pi (2026-12-27).** The server moved from port 8080 to 80, but the tag firmware still uses 8080.
  - To clear: set `SERVER_PORT` to 80 in `tag/src/main.cpp`, together with the other firmware changes, then flash both tags.

## Set up by hand on the Pi
These would be lost if the Pi had to be rebuilt.
- **go2rtc:** `server/install.sh` doesn't cover the program, its service (`pet-tracking-video`), its settings (`/etc/go2rtc/go2rtc.yaml`) or the player files in `/usr/local/share/pet-tracking-video`. Changes to `server/video/embed.html` have to be copied there by hand.
  - To clear: install all of it from a script, with the camera login kept out of the repo.
- **Camera streams:** adding a camera means editing go2rtc's settings by hand before adding it on the web page.
  - To clear: add cameras by IP address on the web page.
- **Install script not run since nginx was added:** the same steps were done by hand on the Pi.
  - To clear: run `bash server/install.sh` on the Pi and check that the dashboard and cameras still work.

## Leftovers to remove
- **Old camera test pages:** `index.html`, `stream.html` and `video-stream.js` in `/usr/local/share/pet-tracking-video`. The Webcams page replaced them.
- **One-time database upgrades:** the Pi's data has already been through all of these. Remove each with its test.
  - `server/db.py`, `init`: turning an animal's single range into a named range, and adding its single photo to the gallery.
  - `server/readings.py`: filling the hourly table from older history.
