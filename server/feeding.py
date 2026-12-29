"""Feeding rules. Pure functions: status is always calculated, never stored."""
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from importlib import resources
from pathlib import Path
from zoneinfo import TZPATH, ZoneInfo


JUST_FED_DAYS = 2  # tags say JUST FED this long, for animals that eat less often than this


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


def just_fed(now: int, last_fed: int | None, interval_days: int) -> bool:
    return bool(last_fed) and interval_days > JUST_FED_DAYS and now - last_fed < JUST_FED_DAYS * 86400


def next_flip(now: int, flip: time, tz: ZoneInfo) -> int:
    """Next flip time after now. Waking then covers due dates and the daily check-in."""
    today = local(now, tz).date()
    for days in (0, 1, 2):
        at = int(datetime.combine(today + timedelta(days=days), flip, tz).timestamp())
        if at > now:
            return at
    raise AssertionError("unreachable")


def posix_tz(key: str) -> str:
    """The zone's POSIX rule (such as CST6CDT,M3.2.0,M11.1.0), which tags use while offline.

    It is the last line of every version 2+ timezone file.
    """
    for base in TZPATH:
        path = Path(base, key)
        if path.is_file():
            data = path.read_bytes()
            break
    else:
        data = resources.files("tzdata").joinpath("zoneinfo", *key.split("/")).read_bytes()
    return data.rstrip(b"\n").rsplit(b"\n", 1)[1].decode("ascii")


def plain_text(text: str) -> str:
    """Closest ASCII version, because the tags' fonts only have ASCII."""
    text = text.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "-"})
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return text.encode("ascii", "replace").decode("ascii")


def format_time(epoch: int, tz: ZoneInfo) -> str:
    d = local(epoch, tz)
    return f"{d:%a %b} {d.day}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"


def span(days: int) -> str:
    return f"{days}d" if days < 60 else f"{days // 30}mo" if days < 730 else f"{days // 365}y"


def format_date(d: date) -> str:
    return f"{d:%a %b} {d.day}"
