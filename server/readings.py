"""Sensor history for the graphs.

It has its own database file, readings.db, next to the main one, so the nightly backup leaves it out.
Each row covers five minutes: the average, lowest and highest of what was heard. Ten sensors come to
roughly a million rows a year.
"""
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import feeding

SLOT = 300
SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    address TEXT NOT NULL,
    animal_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    heard INTEGER NOT NULL,
    temp REAL NOT NULL, temp_low REAL NOT NULL, temp_high REAL NOT NULL,
    humidity REAL NOT NULL, humidity_low REAL NOT NULL, humidity_high REAL NOT NULL,
    PRIMARY KEY (address, animal_id, at)
) WITHOUT ROWID;
"""
DAY = 86400
# How far back, and how much time each point covers.
PERIODS = {"day": ("24 hours", DAY, SLOT), "week": ("7 days", 7 * DAY, 1800),
           "month": ("30 days", 30 * DAY, 7200), "year": ("Year", 365 * DAY, DAY)}


def connect(database: str) -> sqlite3.Connection:
    """The history that belongs to this main database."""
    con = sqlite3.connect(Path(database).with_name("readings.db"), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    con.executescript(SCHEMA)
    return con


def save(con, address: str, animal_id: int | None, at: int, temp: float, humidity: float) -> None:
    """Add one reading. It's kept with the animal, so a sensor that moves doesn't take its history along."""
    con.execute(
        "INSERT INTO readings VALUES (?1, ?2, ?3, 1, ?4, ?4, ?4, ?5, ?5, ?5) ON CONFLICT DO UPDATE SET "
        "temp = (temp * heard + ?4) / (heard + 1), temp_low = MIN(temp_low, ?4), temp_high = MAX(temp_high, ?4), "
        "humidity = (humidity * heard + ?5) / (heard + 1), humidity_low = MIN(humidity_low, ?5), "
        "humidity_high = MAX(humidity_high, ?5), heard = heard + 1",
        (address, animal_id or 0, at // SLOT * SLOT, temp, humidity))


def load(con, sensor, start: int, step: int, offset: int = 0) -> list[dict]:
    """The sensor's history with its current animal, one row per step. offset lines days up with local midnight."""
    return [dict(r) for r in con.execute(
        "SELECT (at + ?1) / ?2 * ?2 - ?1 AS at, SUM(temp * heard) / SUM(heard) AS temp, MIN(temp_low) AS temp_low, "
        "MAX(temp_high) AS temp_high, SUM(humidity * heard) / SUM(heard) AS humidity, MIN(humidity_low) AS humidity_low, "
        "MAX(humidity_high) AS humidity_high FROM readings WHERE address = ?3 AND animal_id = ?4 AND at >= ?5 "
        "GROUP BY 1 ORDER BY 1", (offset, step, sensor["address"], sensor["animal_id"] or 0, start))]


def runs(rows: list[dict], step: int):
    """Split where the sensor went quiet, so the line doesn't bridge a gap."""
    run = []
    for r in rows:
        if run and r["at"] - run[-1]["at"] > 2.5 * step:
            yield run
            run = []
        run.append(r)
    if run:
        yield run


def scale(low: float, high: float, least: float) -> tuple[list[float], int]:
    """Round tick values that cover low to high, and how many decimals they need."""
    if high - low < least:
        middle = (low + high) / 2
        low, high = middle - least / 2, middle + least / 2
    step = next(s for s in (0.5, 1, 2, 5, 10, 20, 50, 100) if (high - low) / s <= 5)
    first, last = int(low // step), -int(-high // step)
    return [i * step for i in range(first, last + 1)], int(step < 1)


def path(rows: list[dict], step: int, left, up, key: str) -> str:
    return " ".join("M" + " L".join(f"{left(r['at'])} {round(100 - up(r[key]), 2)}" for r in (run if len(run) > 1 else run * 2))
                    for run in runs(rows, step))


def spark(con, sensor, now: int) -> str:
    """A small line of the last day's temperature."""
    rows = load(con, sensor, now - DAY, 1800)
    if len(rows) < 2:
        return ""
    ticks, _ = scale(min(r["temp"] for r in rows), max(r["temp"] for r in rows), 4)
    return path(rows, 1800, lambda at: round(max(0, 100 * (at - now + DAY) / DAY), 2),
                lambda v: 100 * (v - ticks[0]) / (ticks[-1] - ticks[0]), "temp")


def clock(d: datetime) -> str:
    return f"{d.hour % 12 or 12} {'AM' if d.hour < 12 else 'PM'}"


def time_ticks(period: str, start: int, now: int, tz) -> list[dict]:
    d = feeding.local(start, tz).replace(minute=0, second=0, microsecond=0)
    found = []
    while d.timestamp() <= now:
        if d.timestamp() >= start:
            if period == "day":
                if d.hour % 4 == 0:
                    found.append((d, clock(d)))
            elif d.hour == 0 and (period == "week" or (period == "month" and d.day % 5 == 0 and d.day < 30) or d.day == 1):
                found.append((d, f"{d:%b}" if period == "year" else f"{d:%a} {d.day}" if period == "week" else f"{d:%b} {d.day}"))
        # Naive wall-clock steps: each lands on a whole local hour, across daylight saving changes too.
        d += timedelta(hours=1) if period == "day" or d.hour else timedelta(days=1)
    ticks = [{"left": round(100 * (d.timestamp() - start) / (now - start), 2), "text": text} for d, text in found]
    return [t for t in ticks if t["left"] <= 95]  # a label any later would run off the edge


def charts(con, sensor, period: str, now: int, tz) -> dict:
    """Everything the sensor page draws. sensor also carries its range's limits."""
    _, length, step = PERIODS[period]
    offset = int(feeding.local(now, tz).utcoffset().total_seconds())
    start = now - length
    rows = load(con, sensor, start, step, offset)
    left = lambda at: round(min(100, max(0, 100 * (at + step / 2 - start) / length)), 2)

    def label(at):
        if period == "year":
            return feeding.format_date(feeding.local(at + step // 2, tz))
        return feeding.format_time(at, tz)

    result = []
    for key, name, unit, places, least in (("temp", "Temperature", "\u00b0F", 1, 4), ("humidity", "Humidity", "%", 0, 10)):
        if not rows:
            break
        low, high = min(r[f"{key}_low"] for r in rows), max(r[f"{key}_high"] for r in rows)
        limits = [(word, sensor[f"{key}_{end}"]) for word, end in (("Highest", "max"), ("Lowest", "min"))
                  if sensor[f"{key}_{end}"] is not None]
        ticks, decimals = scale(min([low] + [v for _, v in limits]), max([high] + [v for _, v in limits]), least)
        up = lambda v: round(100 * (v - ticks[0]) / (ticks[-1] - ticks[0]), 2)
        band = " ".join("M" + " L".join([f"{left(r['at'])} {round(100 - up(r[f'{key}_high']), 2)}" for r in run] +
                                        [f"{left(r['at'])} {round(100 - up(r[f'{key}_low']), 2)}" for r in reversed(run)]) + "Z"
                        for run in runs(rows, step))
        show = lambda v: f"{v:.{places}f}"
        result.append({
            "name": name, "unit": unit, "low": show(low), "high": show(high), "band": band,
            "line": path(rows, step, left, up, key),
            "ticks": [{"up": up(v), "text": f"{v:.{decimals}f}{unit}"} for v in ticks],
            "limits": [{"up": up(v), "text": f"{word} {v:g}{unit}"} for word, v in limits],
            "points": [[left(r["at"]), up(r[key]), f"{show(r[key])}{unit}",
                        f"{label(r['at'])}" + (f" \u00b7 {show(r[f'{key}_low'])}\u2013{show(r[f'{key}_high'])}"
                                               if show(r[f"{key}_low"]) != show(r[f"{key}_high"]) else "")] for r in rows]})
    return {"charts": result, "ticks": time_ticks(period, start, now, tz), "table": table(rows, period, tz)}


def table(rows: list[dict], period: str, tz) -> list[dict]:
    """Lows and highs by hour, day or month, newest first."""
    groups = {}
    for r in rows:
        d = feeding.local(r["at"] + (DAY // 2 if period == "year" else 0), tz)
        text = (f"{d:%a} {clock(d)}" if period == "day" else f"{d:%B %Y}" if period == "year" else feeding.format_date(d))
        groups.setdefault(text, []).append(r)
    return [{"when": text, **{f"{key}_{end}": pick(r[f"{key}_{end}"] for r in some)
                              for key in ("temp", "humidity") for end, pick in (("low", min), ("high", max))}}
            for text, some in reversed(groups.items())]
