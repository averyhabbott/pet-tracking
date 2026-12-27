"""Feeding rules. Pure functions: status is always calculated, never stored."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Status:
    hungry: bool
    due: date | None  # None when the animal has never been fed
    refused_is_newer: bool


def local(epoch: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(epoch, tz)


def status(now: int, last_fed: int | None, last_refused: int | None,
           interval_days: int, flip: time, tz: ZoneInfo) -> Status:
    """HUNGRY from the flip time on the due date; never-fed animals are HUNGRY."""
    refused_is_newer = last_refused is not None and (last_fed is None or last_refused > last_fed)
    if last_fed is None:
        return Status(True, None, refused_is_newer)
    due = local(last_fed, tz).date() + timedelta(days=interval_days)
    flips_at = datetime.combine(due, flip, tz).timestamp()
    return Status(now >= flips_at, due, refused_is_newer)


def next_flip(now: int, flip: time, tz: ZoneInfo) -> int:
    """Next flip time after now. Waking then covers due dates and the daily check-in."""
    today = local(now, tz).date()
    for days in (0, 1, 2):
        at = int(datetime.combine(today + timedelta(days=days), flip, tz).timestamp())
        if at > now:
            return at
    raise AssertionError("unreachable")


def format_time(epoch: int, tz: ZoneInfo) -> str:
    d = local(epoch, tz)
    return f"{d:%a %b} {d.day}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"


def format_date(d: date) -> str:
    return f"{d:%a %b} {d.day}"
