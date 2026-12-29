# Technical debt

Temporary things that need to be dealt with later. Delete an entry once it's cleared. Planned features are in PLAN.md.

## Set up by hand on the Pi
These would be lost if the Pi had to be rebuilt.
- **go2rtc:** `server/install.sh` doesn't cover the program, its service (`pet-tracking-video`), its settings (`/etc/go2rtc/go2rtc.yaml`) or the player files in `/usr/local/share/pet-tracking-video`. Changes to `server/video/embed.html` have to be copied there by hand.
  - To clear: install all of it from a script, with the camera login kept out of the repo.
- **Camera streams:** adding a camera means editing go2rtc's settings by hand before adding it on the web page.
  - To clear: add cameras by IP address on the web page.

## Leftovers to remove
- **Old camera test pages:** `index.html`, `stream.html` and `video-stream.js` in `/usr/local/share/pet-tracking-video`. The Webcams page replaced them.
- **One-time database upgrades:** the Pi's data has already been through all of these. Remove each with its test.
  - `server/db.py`, `init`: turning an animal's single range into a named range, and adding its single photo to the gallery.
  - `server/db.py`, `init`: dropping the `two_buttons` column (added 2026-12-27).
  - `server/db.py`, `init`: rebuilding the `care` table without its fixed list of kinds (added 2026-12-27).
  - `server/db.py`: the `undo_client_id` column in `events` is unused since tags stopped sending undo (2026-12-28).
  - `server/readings.py`: filling the hourly table from older history.
