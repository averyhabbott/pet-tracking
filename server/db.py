"""SQLite storage. All times are UTC epoch seconds."""
import sqlite3
import time
from pathlib import Path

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
CREATE TABLE IF NOT EXISTS care (
    id INTEGER PRIMARY KEY,
    animal_id INTEGER NOT NULL REFERENCES animals(id),
    kind TEXT NOT NULL CHECK (kind IN ('clean', 'weight', 'shed', 'note')),
    at INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    grams REAL,
    notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS care_by_animal ON care (animal_id, kind, at);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    animal_id INTEGER NOT NULL REFERENCES animals(id),
    name TEXT NOT NULL UNIQUE,
    added_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS photos_by_animal ON photos (animal_id, added_at);
CREATE TABLE IF NOT EXISTS cameras (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    stream TEXT NOT NULL,
    animal_id INTEGER REFERENCES animals(id)
);
CREATE TABLE IF NOT EXISTS sensors (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    animal_id INTEGER REFERENCES animals(id),
    temp_f REAL,
    humidity REAL,
    read_at INTEGER
);
CREATE TABLE IF NOT EXISTS ranges (
    id INTEGER PRIMARY KEY,
    animal_id INTEGER NOT NULL REFERENCES animals(id),
    name TEXT NOT NULL COLLATE NOCASE,
    temp_min REAL,
    temp_max REAL,
    humidity_min REAL,
    humidity_max REAL,
    UNIQUE (animal_id, name)
);
CREATE TABLE IF NOT EXISTS heard (
    address TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    temp_f REAL NOT NULL,
    humidity REAL NOT NULL,
    battery INTEGER NOT NULL,
    rssi INTEGER NOT NULL,
    read_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outlets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    animal_id INTEGER REFERENCES animals(id),
    is_on INTEGER
);
"""
# Added after the first release, so older databases get them at startup.
MEAL = {"food": "TEXT NOT NULL DEFAULT ''", "food_size": "TEXT NOT NULL DEFAULT ''", "food_count": "INTEGER",
        "food_grams": "REAL"}
LIMITS = ("temp_min", "temp_max", "humidity_min", "humidity_max")
NEW_COLUMNS = {"events": {**MEAL, "notes": "TEXT NOT NULL DEFAULT ''"},
               "sensors": {"address": "TEXT", "battery": "INTEGER", "range_id": "INTEGER REFERENCES ranges(id)"}, "animals": {
    **MEAL, "clean_days": "INTEGER", "weigh_days": "INTEGER", "born": "TEXT",
    "breeder": "TEXT NOT NULL DEFAULT ''", "bred": "TEXT NOT NULL DEFAULT ''", "enclosure": "TEXT NOT NULL DEFAULT ''",
    "full_name": "TEXT NOT NULL DEFAULT ''", "species": "TEXT NOT NULL DEFAULT ''",
    "morph": "TEXT NOT NULL DEFAULT ''", "sex": "TEXT NOT NULL DEFAULT ''", "photo": "TEXT",
}}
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
    for table, columns in NEW_COLUMNS.items():
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS sensor_address ON sensors (address)")
    if "temp_min" in {r["name"] for r in con.execute("PRAGMA table_info(animals)")}:
        # Each animal used to have a single range. It becomes one named range.
        limits = ", ".join(LIMITS)
        con.execute(f"INSERT INTO ranges (animal_id, name, {limits}) SELECT id, 'Enclosure', {limits} FROM animals "
                    f"WHERE COALESCE({limits}) IS NOT NULL")
        for column in LIMITS:
            con.execute(f"ALTER TABLE animals DROP COLUMN {column}")
    # animals.photo is the highlight. Before galleries it was the only photo.
    con.execute("INSERT OR IGNORE INTO photos (animal_id, name, added_at) "
                "SELECT id, photo, ? FROM animals WHERE photo IS NOT NULL", (int(time.time()),))
    con.executemany("INSERT OR IGNORE INTO settings VALUES (?, ?)", DEFAULTS.items())
    con.commit()
    con.close()


def settings(con) -> dict:
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}


def adding(database: str, now_open: bool = False) -> bool:
    """Whether someone has the Add a sensor page open, so the listener should save readings as they come."""
    mark = Path(database).with_name("adding-sensor")
    if now_open:
        mark.touch()
    return mark.exists() and abs(time.time() - mark.stat().st_mtime) < 30


def hear(con, r: dict) -> None:
    """Save a sensor's broadcast: in the list of sensors nearby, and as its reading if it was added."""
    con.execute("INSERT INTO heard (address, name, temp_f, humidity, battery, rssi, read_at) "
                "VALUES (:address, :name, :temp_f, :humidity, :battery, :rssi, :at) ON CONFLICT (address) DO UPDATE SET "
                "name = COALESCE(NULLIF(excluded.name, ''), name), temp_f = excluded.temp_f, humidity = excluded.humidity, "
                "battery = excluded.battery, rssi = excluded.rssi, read_at = excluded.read_at", r)
    con.execute("UPDATE sensors SET temp_f = :temp_f, humidity = :humidity, battery = :battery, read_at = :at "
                "WHERE address = :address", r)


def last_event(con, animal_id: int, kind: str) -> int | None:
    return con.execute("SELECT MAX(at) FROM events WHERE animal_id = ? AND type = ? "
                       "AND undone_at IS NULL", (animal_id, kind)).fetchone()[0]


def record(con, animal, kind: str, at: int, source: str, client_id: str | None = None,
           undo_id: str | None = None, undo_entry: tuple[str, int] | None = None) -> str:
    """Apply fed/refused/undo. Safe to repeat with the same client_id.

    A press only says fed or refused, so the entry gets the animal's usual meal.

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
    con.execute(f"INSERT INTO events (animal_id, type, at, source, client_id, {', '.join(MEAL)}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (animal["id"], kind, at, source, client_id, *(animal[k] for k in MEAL)))
    return "ok"
