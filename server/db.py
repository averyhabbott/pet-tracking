"""SQLite storage. All times are UTC epoch seconds."""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS animals (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    interval_days INTEGER NOT NULL CHECK (interval_days >= 1),
    two_buttons INTEGER NOT NULL DEFAULT 0,
    retired_at INTEGER
);
CREATE TABLE IF NOT EXISTS tags (
    mac TEXT PRIMARY KEY,
    board TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    firmware TEXT NOT NULL DEFAULT '',
    animal_id INTEGER REFERENCES animals(id),
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    animal_id INTEGER NOT NULL REFERENCES animals(id),
    type TEXT NOT NULL CHECK (type IN ('fed', 'refused')),
    at INTEGER NOT NULL,
    source TEXT NOT NULL,
    client_id TEXT UNIQUE,
    undone_at INTEGER,
    undo_client_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS events_by_animal ON events (animal_id, type, at);
"""
DEFAULTS = {"timezone": "America/Chicago", "flip_time": "05:00", "check_in_minutes": "15"}


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init(path: str) -> None:
    con = connect(path)
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    con.executemany("INSERT OR IGNORE INTO settings VALUES (?, ?)", DEFAULTS.items())
    con.commit()
    con.close()


def settings(con) -> dict:
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}


def last_event(con, animal_id: int, kind: str) -> int | None:
    return con.execute("SELECT MAX(at) FROM events WHERE animal_id = ? AND type = ? "
                       "AND undone_at IS NULL", (animal_id, kind)).fetchone()[0]


def record(con, animal, kind: str, at: int, source: str, client_id: str | None = None,
           undo_id: str | None = None, undo_entry: tuple[str, int] | None = None) -> str:
    """Apply fed/refused/undo. Safe to repeat with the same client_id.

    An undo can name its entry, by client_id or by (type, at). It then removes that entry
    or nothing. Otherwise it removes the latest one.
    """
    if client_id and con.execute("SELECT 1 FROM events WHERE client_id = ? OR undo_client_id = ?",
                                 (client_id, client_id)).fetchone():
        return "duplicate"
    if kind == "undo":
        if undo_id:
            match, args = "client_id = ?", (undo_id,)
        elif undo_entry:
            match, args = "type = ? AND at = ?", undo_entry
        else:
            match, args = "at <= ?", (at,)
        # Bounded by time so a late, queued undo can't remove a newer event.
        cur = con.execute(
            "UPDATE events SET undone_at = ?, undo_client_id = ? WHERE id = ("
            "SELECT id FROM events WHERE animal_id = ? AND undone_at IS NULL AND " + match +
            " ORDER BY at DESC, id DESC LIMIT 1)", (at, client_id, animal["id"], *args))
        return "ok" if cur.rowcount else "nothing_to_undo"
    if kind not in ("fed", "refused") or (kind == "refused" and not animal["two_buttons"]):
        return "rejected"
    con.execute("INSERT INTO events (animal_id, type, at, source, client_id) VALUES (?, ?, ?, ?, ?)",
                (animal["id"], kind, at, source, client_id))
    return "ok"
