"""Sensor and outlet history for the graphs.

It has its own database file, readings.db, next to the main one, so the nightly backup leaves it out.
Each row covers one minute: the average, lowest and highest of what was heard. The same readings are also
kept by the hour, which keeps long graphs quick. Both are deleted after two years. Outlets work the same way,
with how many of the answers said on.
"""
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import feeding

SLOT = 60
HOUR, DAY = 3600, 86400
KEEP = 731 * DAY
COLUMNS = """(
    address TEXT NOT NULL,
    animal_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    heard INTEGER NOT NULL,
    temp REAL NOT NULL, temp_low REAL NOT NULL, temp_high REAL NOT NULL,
    humidity REAL NOT NULL, humidity_low REAL NOT NULL, humidity_high REAL NOT NULL,
    PRIMARY KEY (address, animal_id, at)
) WITHOUT ROWID;
"""
TABLES = {"readings": SLOT, "hourly": HOUR}
OUTLET_COLUMNS = """(
    address TEXT NOT NULL,
    side TEXT NOT NULL,
    animal_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    heard INTEGER NOT NULL,
    lit INTEGER NOT NULL,
    PRIMARY KEY (address, side, animal_id, at)
) WITHOUT ROWID;
"""
OUTLET_TABLES = {"outlet_minutes": SLOT, "outlet_hours": HOUR}
OUTLET_QUIET = 5 * 60  # no answer for longer than this leaves a gap
BY_DAY = 62 * DAY  # longer outlet graphs show hours on per day, because single switches would be too thin to see
MERGED = ("SUM(temp * heard) / SUM(heard) AS temp, MIN(temp_low) AS temp_low, MAX(temp_high) AS temp_high, "
          "SUM(humidity * heard) / SUM(heard) AS humidity, MIN(humidity_low) AS humidity_low, MAX(humidity_high) AS humidity_high")
PERIODS = {"60m": ("60 min", HOUR), "4h": ("4 hours", 4 * HOUR), "12h": ("12 hours", 12 * HOUR), "24h": ("24 hours", DAY),
           "week": ("Week", 7 * DAY), "month": ("Month", 30 * DAY), "year": ("Year", 365 * DAY)}
DEFAULT = "4h"
STEPS = (60, 120, 300, 900, 1800, HOUR, 2 * HOUR, 6 * HOUR, DAY)
MOST_POINTS = 370
LEAST = {"temp": 2, "humidity": 5}  # the smallest span a graph covers


def connect(database: str) -> sqlite3.Connection:
    """The history that belongs to this main database."""
    con = sqlite3.connect(Path(database).with_name("readings.db"), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    con.executescript("".join(f"CREATE TABLE IF NOT EXISTS {name} {COLUMNS}" for name in TABLES) +
                      "".join(f"CREATE TABLE IF NOT EXISTS {name} {OUTLET_COLUMNS}" for name in OUTLET_TABLES))
    return con


def save(con, address: str, animal_id: int | None, at: int, temp: float, humidity: float) -> None:
    """Add one reading. It's kept with the animal, so a sensor that moves doesn't take its history along."""
    for name, slot in TABLES.items():
        con.execute(
            f"INSERT INTO {name} VALUES (?1, ?2, ?3, 1, ?4, ?4, ?4, ?5, ?5, ?5) ON CONFLICT DO UPDATE SET "
            "temp = (temp * heard + ?4) / (heard + 1), temp_low = MIN(temp_low, ?4), temp_high = MAX(temp_high, ?4), "
            "humidity = (humidity * heard + ?5) / (heard + 1), humidity_low = MIN(humidity_low, ?5), "
            "humidity_high = MAX(humidity_high, ?5), heard = heard + 1",
            (address, animal_id or 0, at // slot * slot, temp, humidity))


def save_outlet(con, address: str, side: str, animal_id: int | None, at: int, on: bool) -> None:
    """Add one answer for one outlet of a pair, kept with its animal like a sensor's readings."""
    for name, slot in OUTLET_TABLES.items():
        con.execute(f"INSERT INTO {name} VALUES (?, ?, ?, ?, 1, ?) ON CONFLICT DO UPDATE SET "
                    "heard = heard + 1, lit = lit + excluded.lit", (address, side, animal_id or 0, at // slot * slot, int(on)))


def prune(con, now: int) -> None:
    """Delete what's older than two years."""
    for address, animal_id in con.execute("SELECT DISTINCT address, animal_id FROM hourly").fetchall():
        for name in TABLES:
            con.execute(f"DELETE FROM {name} WHERE address = ? AND animal_id = ? AND at < ?", (address, animal_id, now - KEEP))
    for key in con.execute("SELECT DISTINCT address, side, animal_id FROM outlet_hours").fetchall():
        for name in OUTLET_TABLES:
            con.execute(f"DELETE FROM {name} WHERE address = ? AND side = ? AND animal_id = ? AND at < ?", (*key, now - KEEP))


def load(con, sensor, start: int, end: int, step: int, offset: int = 0) -> list[dict]:
    """The sensor's history with its current animal, one row per step. offset lines days up with local midnight."""
    name = "hourly" if step >= HOUR else "readings"
    return [dict(r) for r in con.execute(
        f"SELECT (at + ?1) / ?2 * ?2 - ?1 AS at, {MERGED} FROM {name} "
        "WHERE address = ?3 AND animal_id = ?4 AND at >= ?5 AND at < ?6 GROUP BY 1 ORDER BY 1",
        (offset, step, sensor["address"], sensor["animal_id"] or 0, start // TABLES[name] * TABLES[name], end))]


def runs(rows: list[dict], step: int):
    """Split where the sensor went quiet, so the line doesn't bridge a gap."""
    run = []
    for r in rows:
        if run and r["at"] - run[-1]["at"] > max(2.5 * step, 12 * 60):
            yield run
            run = []
        run.append(r)
    if run:
        yield run


def scale(rows: list[dict], sensor, key: str) -> tuple[float, float, list[float]]:
    """The graph's bottom and top: the lowest and highest of the readings and the range's limits. Then its tick values."""
    limits = [v for v in (sensor[f"{key}_min"], sensor[f"{key}_max"]) if v is not None]
    low, high = min([r[f"{key}_low"] for r in rows] + limits), max([r[f"{key}_high"] for r in rows] + limits)
    least = LEAST[key]
    if high - low < least:  # nearly flat: don't blow tiny wobbles up to full height
        low = (low + high - least) / 2
        if key == "humidity":
            low = min(max(low, 0), 100 - least)
        high = low + least
    step = next(s for s in (0.5, 1, 2, 5, 10, 20, 50, 100) if (high - low) / s <= 5)
    inner = [i * step for i in range(int(low // step), int(high // step) + 1)]
    return low, high, [low] + [v for v in inner if low + step / 2 <= v <= high - step / 2] + [high]


def short(v: float) -> str:
    return f"{round(v, 1):g}"


def path(rows: list[dict], step: int, left, up, key: str) -> str:
    return " ".join("M" + " L".join(f"{left(r['at'])} {round(100 - up(r[key]), 2)}" for r in (run if len(run) > 1 else run * 2))
                    for run in runs(rows, step))


def spark(con, sensor, now: int) -> list[dict]:
    """The card's small graph over the default period: temperature, then humidity, each with its own scale."""
    length, step = PERIODS[DEFAULT][1], 120
    rows = load(con, sensor, now - length, now + 1, step)
    if len(rows) < 2:
        return []
    lines = []
    for key, unit in (("temp", "\u00b0"), ("humidity", "%")):
        low, high, _ = scale(rows, sensor, key)
        up = lambda v: round(100 * (v - low) / (high - low), 2)
        lines.append({
            "key": key, "line": path(rows, step, lambda at: round(max(0, 100 * (at - now + length) / length), 2), up, key),
            "limits": [round(100 - up(v), 2) for v in (sensor[f"{key}_min"], sensor[f"{key}_max"]) if v is not None],
            "marks": [short(v) + unit for v in (high, (low + high) / 2, low)]})
    return lines


def clock(d: datetime) -> str:
    return f"{d.hour % 12 or 12}{f':{d:%M}' if d.minute else ''} {'AM' if d.hour < 12 else 'PM'}"


def time_ticks(start: int, end: int, tz) -> list[dict]:
    length, found = end - start, []
    minutes = next((every for hours, every in ((1.5, 10), (3, 30), (6, 60), (12, 120), (30, 240), (72, 720))
                    if length <= hours * HOUR), None)
    if minutes:
        step = 600 if minutes == 10 else 1800
        for at in range(-(-start // step) * step, end + 1, step):
            d = feeding.local(at, tz)
            if (d.hour * 60 + d.minute) % minutes == 0:
                found.append((at, f"{d:%a} {d.day}" if minutes == 720 and d.hour == 0 else clock(d)))
    else:
        d = feeding.local(start, tz).replace(hour=0, minute=0, second=0, microsecond=0)
        while (at := d.timestamp()) <= end:
            if length <= 10 * DAY:
                text = f"{d:%a} {d.day}"
            elif length <= 120 * DAY:
                text = f"{d:%b} {d.day}" if (d.day % 5 == 0 and d.day < 30 if length <= 45 * DAY else d.day in (1, 15)) else ""
            elif length <= 400 * DAY:
                text = f"{d:%b}" if d.day == 1 else ""
            else:
                text = f"{d:%b %Y}" if d.day == 1 and d.month % 3 == 1 else ""
            if text and at >= start:
                found.append((at, text))
            d += timedelta(days=1)  # wall-clock step, so it stays on midnight when the clocks change
    ticks = [{"left": round(100 * (at - start) / length, 2), "text": text} for at, text in found]
    return [t for t in ticks if t["left"] <= 95]  # a label any later would run off the edge


def charts(con, sensor, start: int, end: int, tz) -> dict:
    """Everything the sensor page draws. sensor also carries its range's limits."""
    length = end - start
    step = next((s for s in STEPS if length / s <= MOST_POINTS), STEPS[-1])
    offset = int(feeding.local(end, tz).utcoffset().total_seconds())
    rows = load(con, sensor, start, end, step, offset)
    left = lambda at: round(min(100, max(0, 100 * (at + step / 2 - start) / length)), 2)

    def label(at):
        if step == DAY:
            d = feeding.local(at + step // 2, tz)
            return f"{feeding.format_date(d)}, {d.year}"
        return feeding.format_time(at, tz)

    result = []
    for key, name, unit, places in (("temp", "Temperature", "\u00b0F", 1), ("humidity", "Humidity", "%", 0)):
        if not rows:
            break
        low, high = min(r[f"{key}_low"] for r in rows), max(r[f"{key}_high"] for r in rows)
        limits = [(word, sensor[f"{key}_{end}"]) for word, end in (("Highest", "max"), ("Lowest", "min"))
                  if sensor[f"{key}_{end}"] is not None]
        bottom, top, ticks = scale(rows, sensor, key)
        up = lambda v: round(100 * (v - bottom) / (top - bottom), 2)
        band = " ".join("M" + " L".join([f"{left(r['at'])} {round(100 - up(r[f'{key}_high']), 2)}" for r in run] +
                                        [f"{left(r['at'])} {round(100 - up(r[f'{key}_low']), 2)}" for r in reversed(run)]) + "Z"
                        for run in runs(rows, step))
        show = lambda v: f"{v:.{places}f}"
        result.append({
            "key": key, "name": name, "unit": unit, "low": show(low), "high": show(high), "band": band,
            "line": path(rows, step, left, up, key),
            "ticks": [{"up": up(v), "text": f"{short(v)}{unit}"} for v in ticks],
            "limits": [{"up": up(v), "text": f"{word} {v:g}{unit}"} for word, v in limits],
            "points": [[left(r["at"]), up(r[key]), f"{show(r[key])}{unit}",
                        f"{label(r['at'])}" + (f" \u00b7 {show(r[f'{key}_low'])}\u2013{show(r[f'{key}_high'])}"
                                               if show(r[f"{key}_low"]) != show(r[f"{key}_high"]) else "")] for r in rows]})
    return {"charts": result, "ticks": time_ticks(start, end, tz), "table": table(rows, length, step, tz),
            "table_by": "Time" if length <= 36 * HOUR else "Day" if length <= 62 * DAY else "Month"}


def table(rows: list[dict], length: int, step: int, tz) -> list[dict]:
    """Lows and highs by ten minutes, hour, day or month, newest first."""
    groups = {}
    for r in rows:
        if length <= 6 * HOUR:
            text = feeding.format_time(r["at"] // 600 * 600, tz)
        else:
            d = feeding.local(r["at"] + (DAY // 2 if step == DAY else 0), tz)
            text = (f"{d:%a} {clock(d.replace(minute=0))}" if length <= 36 * HOUR else
                    feeding.format_date(d) if length <= 62 * DAY else f"{d:%B %Y}")
        groups.setdefault(text, []).append(r)
    return [{"when": text, **{f"{key}_{end}": pick(r[f"{key}_{end}"] for r in some)
                              for key in ("temp", "humidity") for end, pick in (("low", min), ("high", max))}}
            for text, some in reversed(groups.items())]


def stretches(con, key: tuple, start: int, end: int) -> list[dict]:
    """When an outlet was on and off: one row for each time it stayed the same. key is address, side, animal."""
    where = "FROM outlet_minutes WHERE address = ? AND side = ? AND animal_id = ? AND at >= ? AND at < ?"
    values, found = (*key, start // SLOT * SLOT, end), []
    for at, on, last in con.execute(
            "SELECT at, lit, last FROM (SELECT at, lit, LAG(at) OVER (ORDER BY at) AS last, LAG(lit) OVER (ORDER BY at) AS was "
            f"FROM (SELECT at, lit * 2 >= heard AS lit {where})) WHERE last IS NULL OR lit <> was OR at - last > ?",
            (*values, OUTLET_QUIET)):
        if found:
            found[-1]["end"] = at if at - last <= OUTLET_QUIET else last + SLOT
        found.append({"start": max(at, start), "up": 100 * on, "text": "On" if on else "Off"})
    if found:
        found[-1]["end"] = min(con.execute(f"SELECT MAX(at) {where}", values).fetchone()[0] + SLOT, end)
    return found


def days_on(con, key: tuple, start: int, end: int, offset: int) -> list[dict]:
    """Hours on per local day. Each hour counts by its share of answers that said on."""
    return [{"start": max(at, start), "end": min(at + DAY, end), "up": round(100 * hours / 24, 2), "hours": hours, "heard": heard,
             "text": f"{hours:.1f} h on"} for at, hours, heard in con.execute(
        "SELECT (at + ?1) / ?2 * ?2 - ?1 AS day, SUM(1.0 * lit / heard), COUNT(*) FROM outlet_hours "
        "WHERE address = ?3 AND side = ?4 AND animal_id = ?5 AND at >= ?6 AND at < ?7 GROUP BY day ORDER BY day",
        (offset, DAY, *key, start, end))]


def duration(seconds: int) -> str:
    hours, minutes = divmod(round(seconds / 60), 60)
    return " ".join(t for t in (f"{hours} h" if hours else "", f"{minutes} min" if minutes or not hours else "") if t)


def outlet_charts(con, address: str, outlets: dict, start: int, end: int, tz) -> dict:
    """Everything the outlet page draws: a stepped graph for each outlet of the pair."""
    length, by_day = end - start, end - start > BY_DAY
    offset = int(feeding.local(end, tz).utcoffset().total_seconds())
    left = lambda at: round(100 * (at - start) / length, 2)
    result = []
    for side, o in outlets.items():
        key = (address, side, o["animal_id"] or 0)
        blocks = days_on(con, key, start, end, offset) if by_day else stretches(con, key, start, end)
        lines, last = [], None
        for b in blocks:
            if b["start"] != last:
                lines.append([])
            lines[-1] += [f"{left(b['start'])} {100 - b['up']}", f"{left(b['end'])} {100 - b['up']}"]
            last = b["end"]
            day = feeding.local(b["start"], tz)
            if by_day:
                b["when"] = f"{feeding.format_date(day)}, {day.year}" + (
                    f" \u00b7 {b['heard']} h recorded" if b["heard"] < 23 else "")  # one day a year only has 23
            else:
                b["from"], b["to"] = feeding.format_time(b["start"], tz), feeding.format_time(b["end"], tz)
                same = day.date() == feeding.local(b["end"], tz).date()
                b["when"] = f"{b['from']} \u2013 {b['to'].split(', ')[1] if same else b['to']}"
        if by_day:
            points = [[left((b["start"] + b["end"]) / 2), b["up"], b["text"], b["when"]] for b in blocks]
            heard, months = sum(b["heard"] for b in blocks), {}
            for b in blocks:
                months.setdefault(f"{feeding.local(b['start'], tz):%B %Y}", []).append(b)
            daily = lambda some: f"{24 * sum(b['hours'] for b in some) / sum(b['heard'] for b in some):.1f} h a day"
            total, table = heard and daily(blocks), [(month, daily(some)) for month, some in reversed(months.items())]
        else:
            points = [[left(at), b["up"], b["text"], b["when"]] for b in blocks for at in
                      [b["start"], *range(b["start"] + length // MOST_POINTS, b["end"], max(1, length // MOST_POINTS)), b["end"]]]
            on = [b for b in blocks if b["up"]]
            total = duration(sum(b["end"] - b["start"] for b in on))
            table = [(b["from"], b["to"], duration(b["end"] - b["start"])) for b in reversed(on)]
        result.append(dict(o, side=side, points=points, total=total, table=table,
                           line=" ".join("M" + " L".join(p) for p in lines),
                           band=" ".join(f"M{p[0].split()[0]} 100 L" + " L".join(p) + f" L{p[-1].split()[0]} 100Z" for p in lines)))
    return {"charts": result, "ticks": time_ticks(start, end, tz), "by_day": by_day,
            "scale": [(100 * h / 24, f"{h} h") for h in range(0, 25, 6)] if by_day else [(0, "Off"), (100, "On")]}
