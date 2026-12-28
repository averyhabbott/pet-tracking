"""Custom reminders: anything on a schedule that isn't a feeding, full clean or weigh-in.

Only the first due date is stored. After that it's worked out from the latest completion or skip,
so correcting or removing that entry in the history also corrects the reminder.
"""
from calendar import monthrange
from datetime import date, timedelta

import feeding

CATEGORIES = {"Maintenance": "clean", "Health": "health", "Supplies": "supplies", "Other": "reminder"}  # and their icons
UNITS = {"day": 1, "week": 7, "month": 28}  # the fewest days each can be
KINDS = {f"reminder:{c}": (f"{c} reminder", "reminder") for c in CATEGORIES}
GENERAL = "General"  # stands in for the animal when a reminder has none


def later(day: date, every: int, unit: str) -> date:
    if unit != "month":
        return day + timedelta(days=every * UNITS[unit])
    months = day.year * 12 + day.month - 1 + every
    year, month = months // 12, months % 12 + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def active(con, today: date, tz, animal_id=None, reminder_id=None) -> list[dict]:
    """Open reminders, soonest first. state is ok, soon (the heads-up is showing), due or overdue."""
    items = []
    for row in con.execute(
            "SELECT r.*, a.name AS animal, a.photo, (SELECT at FROM reminder_log WHERE reminder_id = r.id AND id > r.after_log "
            "ORDER BY id DESC LIMIT 1) AS closed_at FROM reminders r LEFT JOIN animals a ON a.id = r.animal_id "
            "WHERE a.retired_at IS NULL AND (? IS NULL OR r.animal_id = ?) AND (? IS NULL OR r.id = ?)",
            (animal_id, animal_id, reminder_id, reminder_id)):
        r = dict(row, who=row["animal"] or GENERAL, icon=CATEGORIES[row["category"]])
        due = date.fromisoformat(r["due"])
        if r["closed_at"] is not None:
            if not r["unit"]:
                continue  # it was a one-time reminder
            due = later(feeding.local(r["closed_at"], tz).date(), r["every"], r["unit"])
        days = (due - today).days
        notice = r["lead_days"] is not None and days <= r["lead_days"] and r["noticed"] != due.isoformat()
        r.update(due=due, due_text=feeding.format_date(due) + (f", {due.year}" if due.year != today.year else ""),
                 state="overdue" if days < 0 else "due" if days == 0 else "soon" if notice else "ok",
                 text=f"{feeding.span(-days)} overdue" if days < 0 else "due today" if days == 0
                 else "due tomorrow" if days == 1 else f"due in {feeding.span(days)}",
                 repeats=f"every {r['every']} {r['unit']}s" if r["every"] and r["every"] > 1
                 else f"every {r['unit']}" if r["unit"] else "once")
        items.append(r)
    return sorted(items, key=lambda r: (r["due"], r["title"].lower(), r["who"].lower()))


def panel(items: list[dict]) -> dict:
    rows = [r for r in items if r["state"] != "ok"]
    return {"kind": "reminder", "group": "reminder", "title": "Custom Reminders", "rows": rows, "count": len(rows),
            "overdue": any(r["state"] != "soon" for r in rows)}


def plans(items: list[dict], today: date, end: date):
    """(day, plan) for the calendar: the next due date, then the likely repeats before end."""
    for r in items:
        plan = {"kind": f"reminder:{r['category']}", "group": "reminder", "icon": r["icon"], "animal": r["who"],
                "animal_id": r["animal_id"], "photo": r["photo"], "label": r["title"], "reminder_id": r["id"]}
        first = max(r["due"], today)
        yield first, dict(plan, state="overdue" if r["state"] == "overdue" else "due", text=r["text"])
        n = 1
        while r["unit"] and (day := later(first, r["every"] * n, r["unit"])) < end:
            yield day, dict(plan, state="likely", text="likely")
            n += 1
