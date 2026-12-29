# Technical debt

Temporary things that need to be dealt with later. Delete an entry once it's cleared. Planned features are in PLAN.md.

## Leftovers to remove
- **One-time database upgrades:** the Pi's data has already been through all of these. Remove each with its test.
  - `server/db.py`, `init`: turning an animal's single range into a named range, and adding its single photo to the gallery.
  - `server/db.py`, `init`: dropping the `two_buttons` column (added 2026-12-27).
  - `server/db.py`, `init`: rebuilding the `care` table without its fixed list of kinds (added 2026-12-27).
  - `server/db.py`: the `undo_client_id` column in `events` is unused since tags stopped sending undo (2026-12-28).
  - `server/readings.py`: filling the hourly table from older history.
