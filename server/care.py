"""Care records and reminders: what was logged, what is due, and the calendar built from both.

Feedings live in the events table, which tags also use. Everything else is in the care table.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta
from itertools import groupby

import db
import feeding
import reminders
from feeding import span

# How each kind reads once logged, and the group that sets its icon and color.
KINDS = {"fed": ("Fed", "feed"), "refused": ("Refused food", "feed"), "shed": ("Shed", "shed"),
         "clean": ("Maintenance", "clean"), "weight": ("Weighed", "weight"), "handled": ("Handled", "handled"),
         "note": ("Note", "note")}
ALL_KINDS = {**KINDS, **reminders.KINDS}  # a reminder is logged from its own page, not the log form
FULL_CLEAN = "Full clean"  # the only maintenance that resets the reminder
# In shed is a no-handling time that lasts until the shed is complete.
IN_SHED = "In shed"
SHEDS = {IN_SHED: "Eyes blue, the shed is under way", "Shed complete": "The old skin is off"}
TYPES = {"clean": (FULL_CLEAN, "Spot clean", "Water bowl"), "shed": tuple(SHEDS)}
GROUP_AT = 3  # this many of one kind in a row fold into one line of the history

ENTRIES = """
SELECT * FROM (
  SELECT 'feeding' AS src, id, animal_id, type AS kind, at, food AS detail, food_size AS size,
         food_count AS count, food_grams AS grams, notes, source FROM events WHERE undone_at IS NULL
  UNION ALL
  SELECT 'care', id, animal_id, kind, at, detail, '', NULL, grams, notes, 'web' FROM care
  UNION ALL
  SELECT 'reminder', id, animal_id, 'reminder:' || category, at, title, action, NULL, NULL, notes, 'web' FROM reminder_log) e
LEFT JOIN (SELECT id AS aid, name AS animal, photo FROM animals) a ON a.aid = e.animal_id
"""


def ago(days: int) -> str:
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{span(days)} ago"


def grams(value: float) -> str:
    return f"{value:,.10g} g"


def meal(food: str, size: str, count: int | None, weight: float | None) -> tuple[str, str]:
    """('Rat Frozen', '1 x Rat Small, 75 g'), leaving out whatever isn't known."""
    amount = f"{count} \u00d7 {size}" if count and size else size or (f"{count}" if count else "")
    return food, " \u00b7 ".join(t for t in (amount, grams(weight) if weight else "") if t)


def entry(row, tz) -> dict:
    e = dict(row)
    label, e["group"] = ALL_KINDS[e["kind"]]
    e["icon"] = e["group"]
    e["animal"] = e["animal"] or reminders.GENERAL
    when = feeding.local(e["at"], tz)
    e["date"], e["time"] = when.date(), f"{when.hour % 12 or 12}:{when:%M} {'AM' if when.hour < 12 else 'PM'}"
    e["title"], e["extra"] = label, ""
    if e["group"] == "feed":
        food, e["extra"] = meal(e["detail"], e["size"], e["count"], e["grams"])
        e["title"] = f"Refused {food}" if e["kind"] == "refused" and food else food or label
    elif e["group"] == "reminder":
        e["title"] = f"Skipped: {e['detail']}" if e["size"] == "skipped" else e["detail"]
        e["icon"] = reminders.CATEGORIES[e["kind"].partition(":")[2]]
    elif e["kind"] == "weight":
        e["title"] = grams(e["grams"])
    elif e["detail"]:
        e["title"] = e["detail"]
    e["when"] = feeding.format_date(e["date"])
    e["summary"] = " \u00b7 ".join(t for t in (e["title"], e["extra"], f"{e['when']}, {e['time']}") if t)
    return e


def entries(con, tz, animal_id=None, kinds=(), since=None, until=None, limit=-1, offset=0) -> list[dict]:
    """Newest first."""
    where, args = ["1"], []
    for clause, value in (("animal_id = ?", animal_id), ("at >= ?", since), ("at < ?", until)):
        if value is not None:
            where.append(clause)
            args.append(value)
    if kinds:
        where.append(f"kind IN ({', '.join('?' * len(kinds))})")
        args += kinds
    return [entry(r, tz) for r in con.execute(
        f"{ENTRIES} WHERE {' AND '.join(where)} ORDER BY at DESC, src, id DESC LIMIT ? OFFSET ?",
        (*args, limit, offset))]


def by_day(items: list[dict]) -> list[dict]:
    """Entries under their dates. Long runs of one kind become a single foldable row."""
    days = []
    for day, group in groupby(items, key=lambda e: e["date"]):
        group = list(group)
        rows = []
        for kind, run in groupby(group, key=lambda e: e["kind"]):
            run = list(run)
            if len(run) < GROUP_AT:
                rows += [{"items": [e]} for e in run]
            else:
                names = list(dict.fromkeys(e["animal"] for e in run))
                rows.append({"items": run, "kind": kind, "group": run[0]["group"], "time": run[0]["time"],
                             "title": f"{ALL_KINDS[kind][0]} \u00b7 {len(names)} animal{'' if len(names) == 1 else 's'}"
                             if len(names) > 1 else f"{ALL_KINDS[kind][0]} \u00b7 {len(run)} times",
                             "names": ", ".join(names)})
        days.append({"date": day, "text": feeding.format_date(day), "count": len(group), "rows": rows})
    return days


def reminder(kind: str, label: str, last: date | None, every: int | None, today: date, ready: bool = True) -> dict:
    """One care task. state is none (no reminder), ok, due or overdue."""
    since = (today - last).days if last else None
    task = {"kind": kind, "group": KINDS[kind][1], "label": label, "every": every, "state": "none", "due": None,
            "last": feeding.format_date(last) if last else None, "fill": 0, "text": "No reminder"}
    if every:
        task["due"] = due = last + timedelta(days=every) if last else today
        days = (due - today).days
        task["state"] = "overdue" if days < 0 else "due" if days == 0 and (ready or not last) else "ok"
        task["text"] = ("not logged yet" if last is None else f"{span(-days)} overdue" if days < 0
                        else "due today" if days == 0 else f"due in {span(days)}")
        task["fill"] = 100 if last is None else min(100, round(100 * since / every))
    return task


def in_shed_since(con, animal_id: int) -> int | None:
    """When the shed that isn't complete yet was first logged."""
    return con.execute("SELECT MIN(at) FROM care WHERE animal_id = ? AND kind = 'shed' AND detail = ? AND at > "
                       "(SELECT COALESCE(MAX(at), 0) FROM care WHERE animal_id = ? AND kind = 'shed' AND detail != ?)",
                       (animal_id, IN_SHED) * 2).fetchone()[0]


def next_stage(con, animal_id: int | None) -> str:
    """The shed type the log form starts on: whatever comes next."""
    return "Shed complete" if animal_id and in_shed_since(con, animal_id) else IN_SHED


def last_logged(con, animal_id: int) -> dict:
    """When each thing with a schedule was last done."""
    last = {"fed": db.last_event(con, animal_id, "fed")}
    for kind, detail in (("clean", FULL_CLEAN), ("handled", None), ("weight", None), ("shed", "Shed complete")):
        last[kind] = con.execute("SELECT MAX(at) FROM care WHERE animal_id = ? AND kind = ? AND (? IS NULL OR detail = ?)",
                                 (animal_id, kind, detail, detail)).fetchone()[0]
    return last


def tasks(con, animal, now: int, flip, tz) -> list[dict]:
    """Feeding, cleaning, weighing and handling reminders, and the last shed."""
    here = feeding.local(now, tz)
    today, ready = here.date(), here.time() >= flip
    last = {k: at and feeding.local(at, tz).date() for k, at in last_logged(con, animal["id"]).items()}
    since = in_shed_since(con, animal["id"])
    shed = reminder("shed", "Shed", last["shed"], None, today)
    shed["text"] = f"Shed {ago((today - last['shed']).days)}" if last["shed"] else "None logged"
    if since:
        shed["stage"], shed["day"] = IN_SHED, (today - feeding.local(since, tz).date()).days + 1
        shed["text"] = f"{IN_SHED}, day {shed['day']}"
    # Nobody should be reminded to handle an animal in shed.
    handled = reminder("handled", "Handled", last["handled"], None if since else animal["handle_days"], today, ready)
    if not handled["every"]:
        handled["text"] = ago((today - last["handled"]).days) if last["handled"] else "None logged"
    return [reminder("fed", "Feeding", last["fed"], animal["interval_days"], today, ready),
            reminder("clean", "Full clean", last["clean"], animal["clean_days"], today, ready),
            reminder("weight", "Weight", last["weight"], animal["weigh_days"], today), shed, handled]


def statuses(todo: list[dict], just_fed: bool) -> list[str]:
    """What a tag shows, from tasks()."""
    by_kind = {t["kind"]: t for t in todo}
    return ["HUNGRY" if needs(by_kind["fed"]) else "JUST FED" if just_fed else "FED",
            "DIRTY" if needs(by_kind["clean"]) else "CLEAN",
            "IN SHED" if "stage" in by_kind["shed"] else "LONELY" if needs(by_kind["handled"]) else "HAPPY"]


def needs(task: dict) -> bool:
    return task["state"] in ("due", "overdue")


def due_lists(con, animals, now: int, flip, tz) -> list[dict]:
    """The top bar's panels: what's overdue or due by tomorrow, and who is shedding."""
    today = feeding.local(now, tz).date()
    panels = [{"kind": kind, "group": KINDS[kind][1], "title": title, "rows": [], "count": 0, "overdue": False}
              for kind, title in (("fed", "Feeding"), ("clean", "Maintenance"), ("shed", "Shedding"), ("weight", "Weight"),
                                  ("handled", "Handling"))]
    by_kind = {p["kind"]: p for p in panels}
    for animal in animals:
        for t in tasks(con, animal, now, flip, tz):
            p, row = by_kind[t["kind"]], {"animal": animal, "late": t["state"] == "overdue"}
            if t["kind"] == "shed":
                if "stage" in t:
                    p["rows"].append(dict(row, text=t["text"], days=-t["day"]))
                    p["count"] += 1
            elif t["due"] and (days := (t["due"] - today).days) <= 1:
                p["rows"].append(dict(row, text="due tomorrow" if days == 1 else t["text"], days=days))
                p["count"] += 1
                p["overdue"] |= row["late"]
    for p in panels:
        p["rows"].sort(key=lambda r: r["days"])
    return panels


def midnight(day: date, tz) -> int:
    return int(datetime.combine(day, datetime.min.time(), tz).timestamp())


def calendar(con, first: date, today: date, animals: list, tz, reminding=()) -> list[list[dict]]:
    """Weeks (Sunday first) covering first's month. animals is [(row, tasks), ...].

    Past days hold what was logged. Later days hold what is due next, then the repeats
    that are likely if it's done on time. Overdue tasks sit on today.
    """
    start = first - timedelta(days=(first.weekday() + 1) % 7)
    after = (first + timedelta(days=32)).replace(day=1)
    end = after + timedelta(days=(6 - after.weekday()) % 7)  # the Sunday that follows the last week
    logged, planned = defaultdict(list), defaultdict(list)
    for e in entries(con, tz, since=midnight(start, tz), until=midnight(end, tz)):
        logged[e["date"]].append(e)
    for animal, todo in animals:
        for t in todo:
            if not t["due"]:
                continue
            day = max(t["due"], today)
            plan = {"kind": t["kind"], "group": t["group"], "animal": animal["name"], "animal_id": animal["id"],
                    "photo": animal["photo"], "label": t["label"]}
            planned[day].append(dict(plan, state="overdue" if t["state"] == "overdue" else "due", text=t["text"]))
            step = timedelta(days=t["every"])
            day += step * max(1, -(-(start - day).days // t["every"]))
            while day < end:
                planned[day].append(dict(plan, state="likely", text="likely"))
                day += step
        if animal["born"]:
            born = date.fromisoformat(animal["born"])
            for year in {start.year, end.year}:
                try:
                    birthday = born.replace(year=year)
                except ValueError:  # Feb 29
                    birthday = date(year, 3, 1)
                if year > born.year:
                    planned[birthday].append({"kind": "birthday", "group": "birthday", "state": "birthday",
                                              "animal": animal["name"], "animal_id": animal["id"],
                                              "photo": animal["photo"], "label": "Birthday",
                                              "text": f"turns {year - born.year}"})
    for day, plan in reminders.plans(reminding, today, end):
        planned[day].append(plan)
    order = {"overdue": 0, "due": 1, "birthday": 2, "likely": 3}
    days = []
    for i in range((end - start).days):
        day = start + timedelta(days=i)
        plans = sorted(planned[day], key=lambda p: (order[p["state"]], list(ALL_KINDS).index(p["kind"]) if p["kind"] in ALL_KINDS else 99))
        chips = []
        for key, items in groupby(sorted(logged[day], key=lambda e: list(ALL_KINDS).index(e["kind"])), key=lambda e: e["kind"]):
            items = list(items)
            names = [e["title"] if e["group"] == "reminder" else e["animal"] for e in items]
            chips.append({"group": ALL_KINDS[key][1], "state": "refused" if key == "refused" else "logged",
                          "text": names[0] if len(names) == 1 else f"{ALL_KINDS[key][0].split()[0]} {len(names)}", "count": len(names),
                          "title": f"{ALL_KINDS[key][0]}: {', '.join(names)}"})
        for (state, group), items in groupby(plans, key=lambda p: (p["state"], p["group"])):
            items = list(items)
            chips.append({"group": group, "state": state, "count": len(items),
                          "text": (f"{items[0]['animal']} {items[0]['text']}" if state == "birthday" else items[0]["label" if group == "reminder" else "animal"])
                          if len(items) == 1 else f"{len(items)} {'birthdays' if state == 'birthday' else state}",
                          "title": f"Reminder {state}: {', '.join(p['label'] for p in items)}" if group == "reminder"
                          else f"{items[0]['label']} {state}: {', '.join(p['animal'] for p in items)}"})
        days.append({"date": day, "text": feeding.format_date(day), "in_month": day.month == first.month,
                     "today": day == today, "chips": chips, "logged": logged[day], "planned": plans})
    return [days[i:i + 7] for i in range(0, len(days), 7)]


def month_ticks(start: datetime, end: datetime) -> list[dict]:
    """Up to about 12 month starts, placed as a percentage of the range."""
    total = (end - start).total_seconds()
    months, y, m = [], start.year, start.month
    while (at := datetime(y, m, 1, tzinfo=start.tzinfo)) <= end:
        if at >= start:
            months.append(at)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    step = -(-len(months) // 12) or 1
    return [{"left": round(100 * (at - start).total_seconds() / total, 2),
             "text": f"{at:%b} '{at:%y}" if i == 0 or at.month <= step else f"{at:%b}"}
            for i, at in enumerate(months[::step])]


def charts(items: list[dict], now: int, months: int | None, tz) -> dict:
    """Positions for the pet page's timeline and weight chart. items is every entry, newest first."""
    end = feeding.local(now, tz)
    oldest = min((e["at"] for e in items), default=now)
    start = end - timedelta(days=months * 30.44) if months else feeding.local(oldest, tz) - timedelta(days=7)
    first, length = start.timestamp(), max(1, now - start.timestamp())
    shown = [dict(e, left=round(min(100, 100 * (e["at"] - first) / length), 2)) for e in items if e["at"] >= first]
    heaviest = max((e["grams"] or 0 for e in shown if e["group"] == "feed"), default=0)
    for e in shown:
        e["dot"] = 9 + round(7 * (e["grams"] or 0) / heaviest) if e["group"] == "feed" and heaviest else 10
    rows = [{"group": g, "label": label, "marks": [e for e in shown if e["group"] == g]}
            for g, label in (("feed", "Feeding"), ("shed", "Shed"), ("clean", "Maintenance"), ("weight", "Weight"), ("handled", "Handled"))]
    weights = [e for e in reversed(shown) if e["kind"] == "weight"]
    growth = None
    if len(weights) >= 2:
        low, high = min(e["grams"] for e in weights), max(e["grams"] for e in weights)
        rough = max(high - low, high * 0.02) / 3
        power = 10 ** len(str(int(rough))) / 10 if rough >= 1 else 0.1
        step = next(s * power for s in (1, 2, 5, 10) if s * power >= rough)
        bottom, top = int(low // step) * step, -int(-high // step) * step
        if top == bottom:
            top += step
        up = lambda v: round(100 * (v - bottom) / (top - bottom), 2)
        for e in weights:
            e["up"] = up(e["grams"])
        ticks = [bottom + i * step for i in range(round((top - bottom) / step) + 1)]
        growth = {"points": weights, "ticks": [{"up": up(v), "text": grams(round(v, 1))} for v in ticks],
                  "line": " ".join(f"{e['left']},{100 - e['up']}" for e in weights)}
    return {"rows": rows, "ticks": month_ticks(start, end), "growth": growth,
            "weigh_ins": sum(e["kind"] == "weight" for e in items)}
