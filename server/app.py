"""Pet feeding server: tag API, dashboard and settings pages."""
import hashlib
import os
import re
import socket
import time
from datetime import date, datetime, time as clock, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, available_timezones

from flask import (Flask, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_from_directory, url_for)

import backup
import care
import db
import feeding
import flash as flasher
import govee
import readings
import reminders
import video

MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
MAX_EVENTS = 200
HISTORY_PAGE = 150
PET_HISTORY = 15
MAX_PHOTO = 4 * 1024 * 1024
STALE_READING = 30 * 60
NEARBY = 10 * 60  # sensors heard this recently can be added
LISTENING = 2 * 60  # none heard for this long: the listener has probably stopped
LOW_BATTERY = 15
SENSOR_TYPES = {"climate": "Temperature/Humidity", "outlets": "Outlets", "thermostats": "Thermostats"}
STALE_OUTLET = 5 * 60  # they're asked once a minute
COLORS = ("none", "yellow", "orange", "red", "pink", "purple", "blue", "green", "white")
SEXES = ("", "Male", "Female")
BRED = ("", "Captive bred", "Wild caught")
BACKUP_LATE = 60 * 60 * 60  # 2.5 days, so one missed night doesn't warn


def get_db():
    if "db" not in g:
        g.db = db.connect(current_app.config["DATABASE"])
    return g.db


def get_history():
    if "history" not in g:
        g.history = readings.connect(current_app.config["DATABASE"])
    return g.history


def rules():
    s = db.settings(get_db())
    return clock.fromisoformat(s["flip_time"]), ZoneInfo(s["timezone"])


def find_animal(animal_id):
    return get_db().execute("SELECT * FROM animals WHERE id = ?", (animal_id,)).fetchone()


def describe(animal, now: int) -> dict:
    """One animal's feeding status and dates, for the web pages."""
    flip, tz = rules()
    con = get_db()
    fed, refused = (db.last_event(con, animal["id"], k) for k in ("fed", "refused"))
    st = feeding.status(now, fed, refused, animal["interval_days"], flip, tz)
    daily = animal["interval_days"] == 1
    return {
        "id": animal["id"], "name": animal["name"],
        "interval_days": animal["interval_days"],
        "status": "HUNGRY" if st.hungry else "FED",
        "last_fed": fed, "last_fed_text": feeding.format_time(fed, tz) if fed else None,
        "last_refused": refused if st.refused_is_newer else None,
        "last_refused_text": feeding.format_time(refused, tz) if st.refused_is_newer else None,
        "due_text": feeding.format_date(st.due) if st.due and not daily else None,
    }


def tag_view(animal, now: int) -> dict:
    """What a tag needs to show one animal, and to work out its statuses itself while offline."""
    con = get_db()
    last = care.last_logged(con, animal["id"])
    return {
        "id": animal["id"], "display_name": feeding.plain_text(animal["name"]),
        "url": f"http://{socket.gethostname()}.local{url_for('animal_page', animal_id=animal['id'])}",
        "last_fed": last["fed"], "feed_days": animal["interval_days"],
        "last_clean": last["clean"], "clean_days": animal["clean_days"],
        "last_handled": last["handled"], "handle_days": animal["handle_days"],
        "in_shed": care.in_shed_since(con, animal["id"]) is not None,
        "statuses": care.statuses(care.tasks(con, animal, now, *rules()),
                                  feeding.just_fed(now, last["fed"], animal["interval_days"])),
    }


def tile(animal, now: int) -> dict:
    """describe(), plus what only the web pages show."""
    flip, tz = rules()
    a = describe(animal, now)
    today = feeding.local(now, tz).date()
    days_ago = lambda at: care.ago((today - feeding.local(at, tz).date()).days) if at else None
    weight = get_db().execute("SELECT grams FROM care WHERE animal_id = ? AND kind = 'weight' "
                              "ORDER BY at DESC, id DESC LIMIT 1", (animal["id"],)).fetchone()
    about = [animal["full_name"], animal["morph"] or animal["species"]]
    a.update(photo=animal["photo"], sex=animal["sex"],
             about=" \u00b7 ".join(t for t in about if t and t != animal["name"]),
             weight=care.grams(weight["grams"]) if weight else None,
             ate=days_ago(a["last_fed"]), refused=days_ago(a["last_refused"]),
             tasks=care.tasks(get_db(), animal, now, flip, tz))
    a["feed"], a["stage"] = a["tasks"][0], a["tasks"][3].get("stage")
    a["chips"] = [t for t in a["tasks"][1:] if care.needs(t)]
    return a


def cameras(animal_id=None):
    return get_db().execute(
        "SELECT c.*, a.name AS animal FROM cameras c LEFT JOIN animals a ON a.id = c.animal_id "
        "WHERE ? IS NULL OR c.animal_id = ? ORDER BY COALESCE(a.name, c.name) COLLATE NOCASE, c.id",
        (animal_id, animal_id)).fetchall()


def environment(now: int, animal_id=None):
    """Latest sensor readings, checked against the named range each sensor is assigned to."""
    con = get_db()
    pick = "WHERE ? IS NULL OR x.animal_id = ? ORDER BY COALESCE(a.name, x.name) COLLATE NOCASE, x.name COLLATE NOCASE, x.id"
    sensors = []
    for r in con.execute("SELECT x.*, a.name AS animal, r.name AS range, r.temp_min, r.temp_max, r.humidity_min, r.humidity_max "
                         "FROM sensors x LEFT JOIN animals a ON a.id = x.animal_id LEFT JOIN ranges r ON r.id = x.range_id "
                         + pick, (animal_id, animal_id)):
        s = dict(r, stale=r["read_at"] is None or now - r["read_at"] > STALE_READING,
                 low_battery=r["battery"] is not None and r["battery"] <= LOW_BATTERY,
                 titles=list(dict.fromkeys(t for t in (None if animal_id else r["animal"], r["range"], r["name"]) if t)))
        for key, column, low, high in (("temp", "temp_f", "Too cool", "Too warm"),
                                       ("humidity", "humidity", "Too dry", "Too humid")):
            v, lo, hi = r[column], r[f"{key}_min"], r[f"{key}_max"]
            s[f"{key}_target"] = target(lo, hi)
            s[f"{key}_problem"] = None if v is None or s["stale"] else (
                low if lo is not None and v < lo else high if hi is not None and v > hi else None)
        sensors.append(s)
    return sensors


def outlet_pairs(now: int, animal_id=None) -> list[dict]:
    """Outlet pairs and what's on. For one animal, only its own outlets and the pairs they're in."""
    con, pairs = get_db(), []
    for p in con.execute("SELECT * FROM outlet_pairs ORDER BY name COLLATE NOCASE, id").fetchall():
        stale = now - p["read_at"] > STALE_OUTLET
        rows = con.execute("SELECT s.*, a.name AS animal FROM sockets s LEFT JOIN animals a ON a.id = s.animal_id "
                           "WHERE pair_id = ?", (p["id"],))
        found = {r["side"]: dict(r, on=None if stale else bool(p["state"] & db.SIDES[r["side"]]), read_at=p["read_at"]) for r in rows}
        if animal_id:
            found = {side: o for side, o in found.items() if o["animal_id"] == animal_id}
            if not found:
                continue
        pairs.append(dict(p, stale=stale, mac=govee.app_mac(p["address"]), outlets={side: found[side] for side in db.SIDES if side in found}))
    return pairs


def sensor_tab() -> dict:
    """The type of sensor picked in the tabs, and all of them."""
    picked = request.args.get("type")
    return dict(tab=picked if picked in SENSOR_TYPES else next(iter(SENSOR_TYPES)), types=SENSOR_TYPES)


def graph_window(now: int, tz) -> tuple[str | None, int, int]:
    """The period picked above a graph (None for custom dates), and its start and end."""
    period = request.args.get("period")
    if period not in readings.PERIODS:
        period = readings.DEFAULT
    start, end = now - readings.PERIODS[period][1], now
    if "from" in request.args or "to" in request.args:
        try:
            first, last = (int(datetime.fromisoformat(request.args.get(k, "")).replace(tzinfo=tz).timestamp()) for k in ("from", "to"))
        except (ValueError, OverflowError):
            first = last = 0
        first, last = max(first, now - readings.KEEP), min(last, now)
        if first < last:
            period, start, end = None, first, last
        else:
            flash("Pick a start that's before the end, within the last two years.")
    return period, start, end


def with_sparks(sensors: list[dict], now: int) -> list[dict]:
    return [dict(s, spark=readings.spark(get_history(), s, now)) for s in sensors]


def target(low, high) -> str | None:
    if low is not None and high is not None:
        return f"{low:g}\u2013{high:g}"
    return f"{low:g} or more" if low is not None else f"{high:g} or less" if high is not None else None


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def text_field(key: str, limit: int) -> str:
    text = request.form.get(key, "").strip()
    if len(text) > limit:
        abort(400, f"Keep the {key.replace('_', ' ')} under {limit} characters.")
    return text


def number_field(key: str, low: float, high: float, kind=float, required=False):
    text = request.form.get(key, "").strip()
    if not text and not required:
        return None
    try:
        value = kind(text)
    except ValueError:
        value = None
    if value is None or not low <= value <= high:  # also catches nan
        abort(400, f"The {key.replace('_', ' ')} must be a number from {low} to {high:,}.")
    return value


def meal_fields() -> dict:
    return {"food": text_field("food", 80), "food_size": text_field("food_size", 40),
            "food_count": number_field("food_count", 1, 1000, int),
            "food_grams": number_field("food_grams", 0.1, 100_000)}


def entry_form(kind: str, tz, keep: int) -> tuple[int, dict]:
    """A log form's time and details. keep is used when the minute wasn't changed, so its seconds survive."""
    try:
        when = datetime.fromisoformat(request.form.get("at", "")).replace(tzinfo=tz)
        at = int(when.timestamp())
    except (ValueError, OSError, OverflowError):
        abort(400, "Enter a valid date and time.")
    if at // 60 == keep // 60:
        at = keep
    if at > time.time() or when.year < 1990:
        abort(400, "The date and time can't be in the future.")
    values = {"notes": text_field("notes", 500)}
    if kind in reminders.KINDS:
        pass  # only the time and notes can change
    elif care.KINDS[kind][1] == "feed":
        values.update(meal_fields())
    elif kind == "weight":
        values["grams"] = number_field("grams", 0.1, 1_000_000, required=True)
    elif kind in care.TYPES:
        values["detail"] = request.form.get("detail", "")
        if values["detail"] not in care.TYPES[kind]:
            abort(400, "Choose a type from the list.")
    elif kind == "note" and not values["notes"]:
        abort(400, "Write a note first.")
    return at, values


def reminder_form() -> dict:
    values = {"title": text_field("title", 80), "category": request.form.get("category"), "notes": text_field("notes", 500),
              "unit": request.form.get("unit") or None, "lead_days": number_field("lead_days", 1, 365, int)}
    if not values["title"]:
        abort(400, "Say what the reminder is for.")
    if values["category"] not in reminders.CATEGORIES or values["unit"] not in (None, *reminders.UNITS):
        abort(400, "Choose a category and how it repeats from the lists.")
    values["every"] = number_field("every", 1, 999, int, required=True) if values["unit"] else None
    if values["unit"] and values["lead_days"] and values["lead_days"] >= values["every"] * reminders.UNITS[values["unit"]]:
        abort(400, "The heads-up has to be shorter than the time between reminders.")
    try:
        due = date.fromisoformat(request.form.get("due", ""))
    except ValueError:
        due = date.min
    if not 2000 <= due.year <= 2100:
        abort(400, "Pick a due date.")
    return dict(values, due=due.isoformat())


def range_form(animal_id: int, range_id=None) -> dict:
    name = text_field("name", 40)
    if not name:
        abort(400, "Give the range a name, such as Bask or Hide.")
    if get_db().execute("SELECT 1 FROM ranges WHERE animal_id = ? AND name = ? AND id IS NOT ?",
                        (animal_id, name, range_id)).fetchone():
        abort(400, f"There's already a range called {name}.")
    values = {"name": name}
    for key in ("temp", "humidity"):
        for end in ("min", "max"):
            values[f"{key}_{end}"] = number_field(f"{key}_{end}", 0, 200 if key == "temp" else 100)
        low, high = values[f"{key}_min"], values[f"{key}_max"]
        if low is not None and high is not None and low > high:
            abort(400, "The low end of a range must be below the high end.")
    if all(values[k] is None for k in db.LIMITS):
        abort(400, "Enter at least one limit.")
    return values


def animal_form() -> dict:
    name = request.form.get("name", "").strip()
    interval = request.form.get("interval_days", type=int)
    if not 1 <= len(name) <= 40 or interval is None or not 1 <= interval <= 365:
        abort(400, "Enter a name (up to 40 characters) and an interval of 1 to 365 days.")
    values = dict(name=name, interval_days=interval, sex=request.form.get("sex", ""))
    values["bred"] = request.form.get("bred", "")
    if values["sex"] not in SEXES or values["bred"] not in BRED:
        abort(400, "Choose sex and origin from their lists.")
    for key in ("full_name", "species", "morph", "breeder", "enclosure"):
        values[key] = text_field(key, 80)
    for key in ("clean_days", "weigh_days", "handle_days"):
        values[key] = number_field(key, 1, 3650, int)
    values["born"] = request.form.get("born", "").strip() or None
    if values["born"]:
        try:
            values["born"] = date.fromisoformat(values["born"]).isoformat()
        except ValueError:
            abort(400, "Enter a valid birth date.")
    values.update(meal_fields())
    return values


def active_animal_id():
    """The animal picked in a form, or None for unassigned."""
    animal_id = request.form.get("animal_id", type=int)
    if animal_id is not None:
        animal = find_animal(animal_id)
        if not animal or animal["retired_at"]:
            abort(400, "Choose an active animal.")
    return animal_id


def active_reminders(animal_id=None, reminder_id=None):
    _, tz = rules()
    return reminders.active(get_db(), feeding.local(int(time.time()), tz).date(), tz, animal_id, reminder_id)


def find_reminder(reminder_id: int) -> dict:
    found = active_reminders(reminder_id=reminder_id)
    return found[0] if found else abort(404, "That reminder is finished or was removed.")


def active_animals():
    return get_db().execute("SELECT * FROM animals WHERE retired_at IS NULL "
                            "ORDER BY name COLLATE NOCASE").fetchall()


def photo_list(animal_id: int):
    """An animal's photos: the highlight, then the newest first."""
    return get_db().execute("SELECT p.*, p.name = a.photo AS highlight FROM photos p JOIN animals a ON a.id = p.animal_id "
                            "WHERE p.animal_id = ? ORDER BY highlight DESC, p.added_at DESC, p.id DESC", (animal_id,)).fetchall()


def sensor_form() -> dict:
    name = text_field("name", 40)
    if not name:
        abort(400, "Enter a name.")
    animal_id, range_id = active_animal_id(), request.form.get("range_id", type=int)
    if range_id is not None and not get_db().execute("SELECT 1 FROM ranges WHERE id = ? AND animal_id = ?",
                                                     (range_id, animal_id)).fetchone():
        abort(400, "That range belongs to a different animal. Pick one of this animal's ranges.")
    return dict(name=name, animal_id=animal_id, range_id=range_id)


def outlet_form() -> tuple[str, list[tuple]]:
    """The pair's name, then the label, color, animal and side of each outlet."""
    name = text_field("name", 40)
    if not name:
        abort(400, "Enter a name.")
    outlets, active = [], [a["id"] for a in active_animals()]
    for side in db.SIDES:
        label, color = text_field(f"{side}_label", 40), request.form.get(f"{side}_color")
        animal_id = request.form.get(f"{side}_animal", type=int)
        if color not in COLORS:
            abort(400, "Choose a color from the list.")
        if animal_id is not None and animal_id not in active:
            abort(400, "Choose an active animal.")
        outlets.append((label, color, animal_id if label else None, side))  # an unused outlet belongs to nobody
    return name, outlets


def range_list():
    return get_db().execute("SELECT r.*, a.name AS animal FROM ranges r JOIN animals a ON a.id = r.animal_id "
                            "ORDER BY a.name COLLATE NOCASE, r.animal_id, r.name").fetchall()


def create_app(database: str) -> Flask:
    app = Flask(__name__)
    # Only signs one-time notices, so a new key at each start is fine.
    app.config.update(DATABASE=database, SECRET_KEY=os.urandom(32), MAX_CONTENT_LENGTH=256 * 1024)
    db.init(database)
    photos = backup.photo_dir(os.path.abspath(database))

    @app.teardown_appcontext
    def close(_exc):
        for name in ("db", "history"):
            con = g.pop(name, None)
            if con is not None:
                con.close()

    @app.context_processor
    def top_bar():
        return {"due_lists": lambda: [*care.due_lists(get_db(), active_animals(), int(time.time()), *rules()),
                                      reminders.panel(active_reminders())]}

    @app.before_request
    def same_site_only():
        # Stops other websites from submitting forms to this server.
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
            abort(403)

    @app.errorhandler(400)
    @app.errorhandler(404)
    def problem(err):
        if request.path.startswith("/api/"):
            return jsonify(error=err.description), err.code
        return render_template("error.html", message=err.description), err.code

    # --- Tag API ---------------------------------------------------------
    @app.post("/api/tag/sync")
    def tag_sync():
        """Register or check in a tag, apply its queued button presses, return its display state."""
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400, "Expected a JSON object.")
        mac = str(body.get("mac", "")).lower()
        events = body.get("events", [])
        if not MAC.fullmatch(mac):
            abort(400, "Invalid mac.")
        if not isinstance(events, list) or len(events) > MAX_EVENTS:
            abort(400, "Invalid events.")
        size = [body.get(k) if is_int(body.get(k)) else None for k in ("width", "height")]
        now, con = int(time.time()), get_db()
        con.execute(
            "INSERT INTO tags (mac, board, width, height, firmware, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (mac) DO UPDATE SET board = excluded.board, "
            "width = excluded.width, height = excluded.height, firmware = excluded.firmware, "
            "last_seen = excluded.last_seen",
            (mac, str(body.get("board", ""))[:40], *size, str(body.get("firmware", ""))[:40], now, now))
        results = []
        for e in events:
            result, eid = "rejected", None
            if isinstance(e, dict):
                eid, aid, at = e.get("id"), e.get("animal_id"), e.get("at")
                # The tag says which animal it was showing, so presses queued
                # before a reassignment still go to the right one.
                animal = find_animal(aid) if is_int(aid) and 0 < aid < 2**63 else None
                if animal and isinstance(eid, str) and 0 < len(eid) <= 64:
                    at = min(at, now) if is_int(at) and at > 0 else now
                    result = db.record(con, animal, e.get("type"), at, mac, f"{mac}/{eid}")
            results.append({"id": eid, "result": result})
        con.commit()
        tag = con.execute("SELECT animal_id FROM tags WHERE mac = ?", (mac,)).fetchone()
        animal = find_animal(tag["animal_id"]) if tag["animal_id"] else None
        flip, tz = rules()
        check_in = now + 60 * int(db.settings(con)["check_in_minutes"])
        return jsonify(server_time=now, next_wake=min(check_in, feeding.next_flip(now, flip, tz)), results=results,
                       flip_minutes=flip.hour * 60 + flip.minute, tz=feeding.posix_tz(tz.key),
                       animal=tag_view(animal, now) if animal else None)

    # --- Web pages -------------------------------------------------------
    @app.get("/")
    def dashboard():
        now = int(time.time())
        animals = sorted((tile(a, now) for a in active_animals()), key=lambda a: a["status"] != "HUNGRY")
        saved = backup.last_success(database)
        late = saved is not None and now - saved > BACKUP_LATE
        return render_template("dashboard.html", animals=animals,
                               backup_late=feeding.format_time(saved, rules()[1]) if late else None)

    @app.post("/animals/<int:animal_id>/log")
    def log_event(animal_id):
        animal = find_animal(animal_id) or abort(404)
        con = get_db()
        kind = request.form.get("type")
        result = db.record(con, animal, kind, int(time.time()), "web")
        con.commit()
        if result == "rejected":
            abort(400, "That can't be logged for this animal.")
        flash({"fed": f"{animal['name']}: feeding logged.", "refused": f"{animal['name']}: refusal logged."}.get(
            kind, f"{animal['name']}: " + ("last entry undone." if result == "ok" else "nothing to undo.")))
        if request.form.get("back") == "animal":
            return redirect(url_for("animal_page", animal_id=animal_id))
        return redirect(url_for("dashboard"))

    # --- Records ---------------------------------------------------------
    @app.get("/feeding")
    def feeding_list():
        days = request.args.get("days", 0, type=int)
        flip, tz = rules()
        now = int(time.time())
        today = feeding.local(now, tz).date()
        groups = {}
        for animal in active_animals():
            task = care.tasks(get_db(), animal, now, flip, tz)[0]
            if care.needs(task) or (days > 0 and (task["due"] - today).days <= days):
                key = (animal["food"], animal["food_size"], animal["food_grams"])
                groups.setdefault(key, []).append(dict(animal, task=task))
        listed = []
        for (food, size, weight), rows in sorted(groups.items(), key=lambda g: (not g[0][0], g[0][0], g[0][1])):
            count = sum(a["food_count"] or 1 for a in rows)
            listed.append({"title": size or food or "No usual meal set", "count": count, "animals": rows,
                           "extra": " \u00b7 ".join(t for t in (food if size else "",
                                                            care.grams(weight * count) if weight else "") if t)})
        return render_template("feeding.html", groups=listed, days=days, today=feeding.format_date(today),
                               total=sum(len(g["animals"]) for g in listed))

    @app.post("/feeding")
    def feed_several():
        con, now, names = get_db(), int(time.time()), []
        for animal_id in dict.fromkeys(request.form.getlist("animal", type=int)):
            animal = find_animal(animal_id)
            if animal and not animal["retired_at"] and db.record(con, animal, "fed", now, "web") == "ok":
                names.append(animal["name"])
        if not names:
            abort(400, "Tick at least one animal.")
        con.commit()
        flash(f"Feeding logged for {', '.join(names)}.")
        return redirect(url_for("feeding_list"))

    @app.route("/maintenance", methods=["GET", "POST"])
    def maintenance():
        con, now, types = get_db(), int(time.time()), care.TYPES["clean"]
        if request.method == "GET":
            rows = [dict(a, task=care.tasks(con, a, now, *rules())[1]) for a in active_animals()]
            rows.sort(key=lambda a: (not care.needs(a["task"]), a["task"]["due"] or date.max))
            return render_template("maintenance.html", animals=rows, types=types)
        detail, notes, names = request.form.get("detail"), text_field("notes", 500), []
        if detail not in types:
            abort(400, "Choose a type from the list.")
        for animal_id in dict.fromkeys(request.form.getlist("animal", type=int)):
            animal = find_animal(animal_id)
            if animal and not animal["retired_at"]:
                con.execute("INSERT INTO care (animal_id, at, kind, detail, notes) VALUES (?, ?, 'clean', ?, ?)",
                            (animal_id, now, detail, notes))
                names.append(animal["name"])
        if not names:
            abort(400, "Tick at least one animal.")
        con.commit()
        flash(f"{detail} logged for {', '.join(names)}.")
        return redirect(url_for("maintenance"))

    @app.get("/calendar")
    def calendar():
        flip, tz = rules()
        now = int(time.time())
        today = feeding.local(now, tz).date()
        try:
            day = date.fromisoformat(request.args.get("day") or today.isoformat())
            first = date.fromisoformat(f"{request.args.get('month') or day.isoformat()[:7]}-01")
        except ValueError:
            abort(400, "That isn't a valid date.")
        if not 2000 <= first.year <= 2100:
            abort(400, "The calendar covers 2000 to 2100.")
        animals = [(a, care.tasks(get_db(), a, now, flip, tz)) for a in active_animals()]
        weeks = care.calendar(get_db(), first, today, animals, tz, active_reminders())
        shown = {d["date"]: d for week in weeks for d in week}
        if day not in shown:
            day = first
        return render_template("calendar.html", weeks=weeks, first=first, day=shown[day],
                               before=(first - timedelta(days=1)).isoformat()[:7],
                               after=(first + timedelta(days=32)).isoformat()[:7])

    @app.get("/history")
    def history():
        _, tz = rules()
        kind, page = request.args.get("kind", ""), max(1, min(10_000, request.args.get("page", 1, type=int)))
        animal_id = request.args.get("animal", type=int)
        if kind not in care.ALL_KINDS:
            kind = ""
        items = care.entries(get_db(), tz, animal_id, (kind,) if kind else (), limit=HISTORY_PAGE + 1,
                             offset=(page - 1) * HISTORY_PAGE)
        return render_template(
            "history.html", days=care.by_day(items[:HISTORY_PAGE]), more=len(items) > HISTORY_PAGE, page=page,
            kind=kind, animal_id=animal_id, kinds=care.ALL_KINDS, today=feeding.local(int(time.time()), tz).date(),
            animals=get_db().execute("SELECT id, name FROM animals ORDER BY name COLLATE NOCASE").fetchall())

    def log_page(kind, animal, entry=None):
        _, tz = rules()
        at = entry["at"] if entry else int(time.time())
        return render_template("log.html", kind=kind, animal=animal, entry=entry, kinds=care.KINDS,
                               types=care.TYPES.get(kind), sheds=care.SHEDS,
                               stage=None if kind != "shed" else entry["detail"] if entry else
                               care.next_stage(get_db(), animal["id"] if animal else None),
                               animals=active_animals(),
                               at=feeding.local(at, tz).strftime("%Y-%m-%dT%H:%M"),
                               latest=feeding.local(int(time.time()), tz).strftime("%Y-%m-%dT%H:%M"))

    @app.route("/log/<kind>", methods=["GET", "POST"])
    def log(kind):
        if kind not in care.KINDS:
            abort(404)
        if request.method == "GET":
            animal_id = request.args.get("animal", type=int)
            return log_page(kind, find_animal(animal_id) if animal_id else None)
        animal_id = active_animal_id() or abort(400, "Choose an animal.")
        at, values = entry_form(kind, rules()[1], int(time.time()))
        if care.KINDS[kind][1] == "feed":
            table, values = "events", dict(values, type=kind, source="web")
        else:
            table, values = "care", dict(values, kind=kind)
        values.update(animal_id=animal_id, at=at)
        con = get_db()
        con.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                    tuple(values.values()))
        con.commit()
        flash("Saved.")
        return redirect(url_for("animal_page", animal_id=animal_id))

    @app.route("/entries/<src>/<int:entry_id>", methods=["GET", "POST"])
    def edit_entry(src, entry_id):
        table = {"feeding": "events", "care": "care", "reminder": "reminder_log"}.get(src) or abort(404)
        kind = {"events": "type", "care": "kind", "reminder_log": "'reminder:' || category"}[table]
        con = get_db()
        row = con.execute(f"SELECT *, {kind} AS kind FROM {table} WHERE id = ?"
                          + (" AND undone_at IS NULL" if table == "events" else ""), (entry_id,)).fetchone() or abort(404)
        if request.method == "GET":
            return log_page(row["kind"], find_animal(row["animal_id"]), row)
        if request.form.get("remove"):
            if table == "events":  # kept, so a tag that resends the press doesn't log it again
                con.execute("UPDATE events SET undone_at = ? WHERE id = ?", (int(time.time()), entry_id))
            else:
                con.execute(f"DELETE FROM {table} WHERE id = ?", (entry_id,))
        else:
            at, values = entry_form(row["kind"], rules()[1], row["at"])
            values["at"] = at
            con.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                        (*values.values(), entry_id))
        con.commit()
        flash("Entry removed." if request.form.get("remove") else "Saved.")
        if row["animal_id"] is None:
            return redirect(url_for("reminders_page"))
        return redirect(url_for("animal_page", animal_id=row["animal_id"]))

    # --- Custom reminders -------------------------------------------------
    def back_from(animal_id):
        return redirect(url_for("animal_page", animal_id=animal_id, _anchor="reminders") if animal_id else url_for("reminders_page"))

    @app.get("/reminders")
    def reminders_page():
        return render_template("reminders.html", items=active_reminders(), show_animal=True)

    @app.route("/reminders/add", methods=["GET", "POST"])
    def add_reminder():
        animals = {a["id"]: a["name"] for a in active_animals()}
        if request.method == "GET":
            animal_id = request.args.get("animal", type=int)
            return render_template("reminder_edit.html", r=None, animals=active_animals(), categories=reminders.CATEGORIES,
                                   units=reminders.UNITS, animal_id=animal_id if animal_id in animals else None)
        values, con = reminder_form(), get_db()
        picked = list(dict.fromkeys(request.form.getlist("animal", type=int)))
        if any(i not in animals for i in picked):
            abort(400, "Choose active animals.")
        for animal_id in picked or [None]:  # one each, so every animal keeps its own due date
            row = dict(values, animal_id=animal_id)
            con.execute(f"INSERT INTO reminders ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        con.commit()
        flash("Reminder added" + (f" for {', '.join(animals[i] for i in picked)}." if picked else "."))
        return back_from(picked[0] if len(picked) == 1 else None)

    @app.route("/reminders/<int:reminder_id>", methods=["GET", "POST"])
    def reminder_page(reminder_id):
        r, con, now, (_, tz) = find_reminder(reminder_id), get_db(), int(time.time()), rules()
        today = feeding.local(now, tz).date()
        if request.method == "GET":
            due = reminders.later(today, r["every"], r["unit"]) if r["unit"] else None
            return render_template("reminder.html", r=r, at=feeding.local(now, tz).strftime("%Y-%m-%dT%H:%M"),
                                   next=due and f"{feeding.format_date(due)}, {due.year}")
        action = request.form.get("action")
        if request.form.get("due") != r["due"].isoformat():
            abort(400, "That reminder has already moved on. Open it again to see its new due date.")
        if action == "notice":
            con.execute("UPDATE reminders SET noticed = ? WHERE id = ?", (r["due"].isoformat(), reminder_id))
            flash(f"Heads-up cleared. {r['title']} is still due {r['due_text']}.")
        elif action == "done" or (action == "skipped" and r["state"] in ("due", "overdue")):
            at, values = entry_form(f"reminder:{r['category']}", tz, now)
            con.execute("INSERT INTO reminder_log (reminder_id, animal_id, at, title, category, action, notes) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (reminder_id, r["animal_id"], at, r["title"], r["category"], action, values["notes"]))
            after = active_reminders(reminder_id=reminder_id)
            flash(f"{r['title']} {'completed' if action == 'done' else 'skipped'}."
                  + (f" Next due {after[0]['due_text']}." if after else ""))
        else:
            abort(400, "A reminder can only be skipped once it's due.")
        con.commit()
        return back_from(r["animal_id"])

    @app.route("/reminders/<int:reminder_id>/edit", methods=["GET", "POST"])
    def edit_reminder(reminder_id):
        r, con = find_reminder(reminder_id), get_db()
        if request.method == "GET":
            return render_template("reminder_edit.html", r=r, animals=active_animals(), categories=reminders.CATEGORIES,
                                   units=reminders.UNITS)
        if request.form.get("remove"):
            con.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            con.commit()
            flash("Reminder removed.")
            return back_from(r["animal_id"])
        values = dict(reminder_form(), animal_id=request.form.get("animal", type=int))
        if values["animal_id"] is not None and values["animal_id"] not in [a["id"] for a in active_animals()]:
            abort(400, "Choose an active animal.")
        # The date on the form wins over anything logged so far.
        con.execute(f"UPDATE reminders SET {', '.join(f'{k} = ?' for k in values)}, after_log = "
                    "(SELECT COALESCE(MAX(id), 0) FROM reminder_log WHERE reminder_id = ?) WHERE id = ?",
                    (*values.values(), reminder_id, reminder_id))
        con.commit()
        flash("Saved.")
        return redirect(url_for("reminder_page", reminder_id=reminder_id))

    # --- Webcams and environment -----------------------------------------
    @app.get("/webcams")
    def webcams():
        return render_template("webcams.html", cameras=cameras())

    @app.get("/webcams/<int:camera_id>")
    def webcam(camera_id):
        camera = next((c for c in cameras() if c["id"] == camera_id), None) or abort(404)
        return render_template("webcam.html", c=camera)

    @app.get("/environment")
    def environment_page():
        _, tz = rules()
        now = int(time.time())
        return render_template("environment.html", sensors=with_sparks(environment(now), now), pairs=outlet_pairs(now), **sensor_tab(),
                               fmt=lambda t: feeding.format_time(t, tz))

    # --- Sensors and outlets: sensors.py hears them, these pages say whose they are ---
    @app.get("/sensors")
    def sensor_settings():
        _, tz = rules()
        now = int(time.time())
        return render_template("sensors.html", sensors=environment(now), pairs=outlet_pairs(now), animals=active_animals(),
                               ranges=range_list(), colors=COLORS, **sensor_tab(),
                               fmt=lambda t: feeding.format_time(t, tz))

    @app.get("/sensors/add")
    def find_sensor():
        db.adding(current_app.config["DATABASE"], now_open=True)
        now, animal_id = int(time.time()), request.args.get("animal", type=int)
        heard = get_db().execute("SELECT h.*, s.id AS added FROM heard h LEFT JOIN sensors s ON s.address = h.address "
                                 "WHERE h.read_at >= ? ORDER BY h.name, h.address", (now - NEARBY,)).fetchall()
        outlets = get_db().execute("SELECT h.*, p.id AS added FROM heard_outlets h LEFT JOIN outlet_pairs p "
                                   "ON p.address = h.address WHERE h.read_at >= ? ORDER BY h.address", (now - NEARBY,)).fetchall()
        return render_template("sensor_find.html", found=[h for h in heard if not h["added"]],
                               outlets=[dict(h, mac=govee.app_mac(h["address"])) for h in outlets if not h["added"]],
                               sides=db.SIDES, added=sum(bool(h["added"]) for h in heard + outlets), now=now,
                               listening=any(now - h["read_at"] <= LISTENING for h in heard + outlets),
                               animal=find_animal(animal_id) if animal_id else None)

    @app.route("/sensors/add/<address>", methods=["GET", "POST"])
    def add_sensor(address):
        con = get_db()
        heard = con.execute("SELECT * FROM heard WHERE address = ?", (address,)).fetchone() or abort(
            404, "The Pi hasn't heard that sensor lately. Go back and pick it from the list.")
        if con.execute("SELECT 1 FROM sensors WHERE address = ?", (address,)).fetchone():
            flash("That sensor is already added. You can change it here.")
            return redirect(url_for("sensor_settings"))
        start = request.args.get("animal", type=int)
        if request.method == "GET":
            return render_template("sensor_add.html", h=heard, animals=active_animals(), ranges=range_list(), animal_id=start)
        values = sensor_form()
        name, animal_id = values["name"], values["animal_id"]
        values.update({k: heard[k] for k in ("address", "temp_f", "humidity", "battery", "read_at")})
        con.execute(f"INSERT INTO sensors ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                    tuple(values.values()))
        con.commit()
        flash(f"{name} added" + (f" to {find_animal(animal_id)['name']}." if animal_id else "."))
        if start and animal_id:
            return redirect(url_for("animal_page", animal_id=animal_id))
        return redirect(url_for("find_sensor"))  # there may be more to add

    @app.get("/sensors/<int:sensor_id>")
    def sensor_page(sensor_id):
        now, (_, tz) = int(time.time()), rules()
        sensor = next((s for s in environment(now) if s["id"] == sensor_id), None) or abort(404)
        period, start, end = graph_window(now, tz)
        return render_template("sensor.html", s=sensor, period=period, periods=readings.PERIODS,
                               window=[feeding.local(t, tz).strftime("%Y-%m-%dT%H:%M") for t in (start, end)],
                               fmt=lambda t: feeding.format_time(t, tz),
                               **readings.charts(get_history(), sensor, start, end, tz))

    @app.post("/sensors/<int:sensor_id>")
    def edit_sensor(sensor_id):
        con = get_db()
        if request.form.get("remove"):
            con.execute("DELETE FROM sensors WHERE id = ?", (sensor_id,))
        else:
            values = sensor_form()
            if not con.execute(f"UPDATE sensors SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                               (*values.values(), sensor_id)).rowcount:
                abort(404)
        con.commit()
        flash("Sensor removed." if request.form.get("remove") else "Saved.")
        return redirect(url_for("sensor_settings"))

    @app.route("/outlets/add/<address>", methods=["GET", "POST"])
    def add_outlets(address):
        con = get_db()
        heard = con.execute("SELECT * FROM heard_outlets WHERE address = ?", (address,)).fetchone() or abort(
            404, "The Pi hasn't heard those outlets lately. Go back and pick them from the list.")
        if con.execute("SELECT 1 FROM outlet_pairs WHERE address = ?", (address,)).fetchone():
            flash("Those outlets are already added. You can change them here.")
            return redirect(url_for("sensor_settings", type="outlets"))
        start = request.args.get("animal", type=int)
        if request.method == "GET":
            return render_template("outlet_add.html", h=heard, sides=db.SIDES, mac=govee.app_mac(address),
                                   animals=active_animals(), colors=COLORS, animal_id=start)
        name, outlets = outlet_form()
        pair_id = con.execute("INSERT INTO outlet_pairs (name, address, state, read_at) VALUES (?, ?, ?, ?)",
                              (name, address, heard["state"], heard["read_at"])).lastrowid
        con.executemany("INSERT INTO sockets (name, color, animal_id, side, pair_id) VALUES (?, ?, ?, ?, ?)",
                        [(*o, pair_id) for o in outlets])
        con.commit()
        flash(f"{name} added.")
        if start and find_animal(start):
            return redirect(url_for("animal_page", animal_id=start))
        return redirect(url_for("find_sensor"))  # there may be more to add

    @app.get("/outlets/<int:pair_id>")
    def outlet_page(pair_id):
        now, (_, tz) = int(time.time()), rules()
        pair = next((p for p in outlet_pairs(now) if p["id"] == pair_id), None) or abort(404)
        period, start, end = graph_window(now, tz)
        return render_template("outlet.html", p=pair, period=period, periods=readings.PERIODS,
                               window=[feeding.local(t, tz).strftime("%Y-%m-%dT%H:%M") for t in (start, end)],
                               fmt=lambda t: feeding.format_time(t, tz),
                               **readings.outlet_charts(get_history(), pair["address"], pair["outlets"], start, end, tz))

    @app.post("/outlets/<int:pair_id>")
    def edit_outlets(pair_id):
        con = get_db()
        if request.form.get("remove"):
            con.execute("DELETE FROM outlet_pairs WHERE id = ?", (pair_id,))
        else:
            name, outlets = outlet_form()
            if not con.execute("UPDATE outlet_pairs SET name = ? WHERE id = ?", (name, pair_id)).rowcount:
                abort(404)
            con.executemany("UPDATE sockets SET name = ?, color = ?, animal_id = ? WHERE side = ? AND pair_id = ?",
                            [(*o, pair_id) for o in outlets])
        con.commit()
        flash("Outlets removed." if request.form.get("remove") else "Saved.")
        return redirect(url_for("sensor_settings", type="outlets"))

    @app.get("/animals")
    def animals():
        rows = get_db().execute("SELECT * FROM animals ORDER BY retired_at IS NOT NULL, "
                                "name COLLATE NOCASE").fetchall()
        return render_template("animals.html", animals=rows)

    @app.post("/animals")
    def add_animal():
        con = get_db()
        values = animal_form()
        con.execute(f"INSERT INTO animals ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                    tuple(values.values()))
        con.commit()
        flash("Animal added.")
        return redirect(url_for("animals"))

    @app.get("/animals/<int:animal_id>")
    def animal_page(animal_id):
        animal = find_animal(animal_id) or abort(404)
        _, tz = rules()
        now = int(time.time())
        today = feeding.local(now, tz).date()
        items = care.entries(get_db(), tz, animal_id)
        months = {"3": 3, "12": 12, "all": None}.get(request.args.get("range"), 12)
        order = [a["id"] for a in active_animals()]
        near = [find_animal(order[i]) for i in ((order.index(animal_id) + d) % len(order) for d in (-1, 1))] \
            if animal_id in order and len(order) > 1 else None
        age = born = None
        if animal["born"]:
            day = date.fromisoformat(animal["born"])
            born, days = f"{day:%b} {day.day}, {day.year}", max(0, (today - day).days)
            age = f"{int(days / 365.25)} yr" if days >= 730 else f"{int(days / 30.44)} mo" if days >= 61 else f"{days} days"
        sensors = environment(now, animal_id)
        return render_template("animal.html", animal=animal, a=tile(animal, now), near=near, age=age, today=today,
                               usual=care.meal(*(animal[k] for k in db.MEAL)), months=months,
                               charts=care.charts(items, now, months, tz), days=care.by_day(items[:PET_HISTORY]), reminding=active_reminders(animal_id), shown=PET_HISTORY,
                               total=len(items), born=born, photos=photo_list(animal_id),
                               cameras=cameras(animal_id), sensors=with_sparks(sensors, now), pairs=outlet_pairs(now, animal_id),
                               fmt=lambda t: feeding.format_time(t, tz))

    @app.route("/animals/<int:animal_id>/edit", methods=["GET", "POST"])
    def edit_animal(animal_id):
        animal = find_animal(animal_id) or abort(404)
        if request.method == "GET":
            return render_template("animal_edit.html", animal=animal, sensors=environment(int(time.time()), animal_id),
                                   ranges=[r for r in range_list() if r["animal_id"] == animal_id])
        con = get_db()
        values = animal_form()
        con.execute(f"UPDATE animals SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                    (*values.values(), animal_id))
        con.commit()
        flash("Saved.")
        return redirect(url_for("animal_page", animal_id=animal_id))

    @app.post("/animals/<int:animal_id>/ranges")
    def add_range(animal_id):
        find_animal(animal_id) or abort(404)
        con, values = get_db(), dict(range_form(animal_id), animal_id=animal_id)
        con.execute(f"INSERT INTO ranges ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                    tuple(values.values()))
        con.commit()
        flash(f"{values['name']} range added.")
        return redirect(url_for("edit_animal", animal_id=animal_id, _anchor="ranges"))

    @app.post("/animals/<int:animal_id>/ranges/<int:range_id>")
    def edit_range(animal_id, range_id):
        con = get_db()
        if not con.execute("SELECT 1 FROM ranges WHERE id = ? AND animal_id = ?", (range_id, animal_id)).fetchone():
            abort(404)
        if request.form.get("remove"):
            con.execute("UPDATE sensors SET range_id = NULL WHERE range_id = ?", (range_id,))
            con.execute("DELETE FROM ranges WHERE id = ?", (range_id,))
        else:
            values = range_form(animal_id, range_id)
            con.execute(f"UPDATE ranges SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                        (*values.values(), range_id))
        con.commit()
        flash("Range removed." if request.form.get("remove") else "Range saved.")
        return redirect(url_for("edit_animal", animal_id=animal_id, _anchor="ranges"))

    @app.get("/animals/<int:animal_id>/photos")
    def photo_gallery(animal_id):
        return render_template("photos.html", animal=find_animal(animal_id) or abort(404), photos=photo_list(animal_id))

    @app.post("/animals/<int:animal_id>/photos")
    def add_photos(animal_id):
        request.max_content_length = MAX_PHOTO
        animal = find_animal(animal_id) or abort(404)
        files = [f.read() for f in request.files.getlist("photo")]
        if not files or not all(data.startswith(b"\xff\xd8\xff") for data in files):
            abort(400, "Choose JPEG photos.")
        photos.mkdir(exist_ok=True)
        con, highlight = get_db(), animal["photo"]
        for data in files:
            name = f"{animal_id}-{hashlib.sha256(data).hexdigest()[:12]}.jpg"
            (photos / name).write_bytes(data)
            con.execute("INSERT OR IGNORE INTO photos (animal_id, name, added_at) VALUES (?, ?, ?)",
                        (animal_id, name, int(time.time())))
            highlight = highlight or name
        con.execute("UPDATE animals SET photo = ? WHERE id = ?", (highlight, animal_id))
        con.commit()
        if request.form.get("batch"):  # the page's script sends them one at a time, then reloads
            return "", 204
        flash("Photo added." if len(files) == 1 else f"{len(files)} photos added.")
        return redirect(url_for("photo_gallery", animal_id=animal_id))

    @app.route("/animals/<int:animal_id>/photos/<int:photo_id>", methods=["GET", "POST"])
    def photo_page(animal_id, photo_id):
        animal = find_animal(animal_id) or abort(404)
        rows = photo_list(animal_id)
        at = next((i for i, r in enumerate(rows) if r["id"] == photo_id), None)
        if at is None:
            abort(404)
        if request.method == "GET":
            return render_template("photo.html", animal=animal, p=rows[at], number=at + 1, total=len(rows),
                                   before=rows[at - 1] if at else None, after=rows[at + 1] if at + 1 < len(rows) else None)
        con, name, highlight = get_db(), rows[at]["name"], animal["photo"]
        remove = bool(request.form.get("remove"))
        if remove:
            con.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
            if highlight == name:
                highlight = next((r["name"] for r in rows if r["id"] != photo_id), None)
        else:
            highlight = name
        con.execute("UPDATE animals SET photo = ? WHERE id = ?", (highlight, animal_id))
        con.commit()
        if remove:
            (photos / name).unlink(missing_ok=True)
        flash("Photo deleted." if remove else f"This is now {animal['name']}'s highlight.")
        return redirect(url_for("photo_gallery", animal_id=animal_id) if remove else request.path)

    @app.get("/photos/<name>")
    def photo(name):
        # The name changes whenever the photo does.
        return send_from_directory(photos, name, max_age=30 * 86400)

    @app.post("/animals/<int:animal_id>/retire")
    def retire_animal(animal_id):
        find_animal(animal_id) or abort(404)
        con = get_db()
        if request.form.get("restore"):
            con.execute("UPDATE animals SET retired_at = NULL WHERE id = ?", (animal_id,))
        else:
            con.execute("UPDATE animals SET retired_at = ? WHERE id = ?", (int(time.time()), animal_id))
            con.execute("UPDATE sensors SET range_id = NULL WHERE animal_id = ?", (animal_id,))
            for table in ("tags", "cameras", "sensors", "sockets"):
                con.execute(f"UPDATE {table} SET animal_id = NULL WHERE animal_id = ?", (animal_id,))
        con.commit()
        return redirect(url_for("animals"))

    @app.get("/tags")
    def tags():
        con = get_db()
        _, tz = rules()
        return render_template(
            "tags.html", fmt=lambda t: feeding.format_time(t, tz),
            tags=con.execute("SELECT * FROM tags ORDER BY animal_id IS NOT NULL, mac").fetchall(),
            animals=active_animals())

    @app.get("/tags/add")
    def add_tag():
        job = flasher.job()
        tag = get_db().execute("SELECT * FROM tags WHERE mac = ?", (job.get("mac"),)).fetchone()
        return render_template("tag_add.html", job=job, tag=tag, ready=flasher.ready(), found=flasher.plugged_in(),
                               boards=flasher.BOARDS, wifi=flasher.load_wifi(database), animals=active_animals())

    @app.post("/tags/add")
    def flash_tag():
        port, board = request.form.get("port"), request.form.get("board")
        wifi = flasher.load_wifi(database)
        if board not in flasher.BOARDS or port not in [b["port"] for b in flasher.plugged_in()]:
            abort(400, "That tag isn't plugged in any more.")
        if not wifi:
            abort(400, "Enter the WiFi details first.")
        if not flasher.start(port, board, dict(wifi, host=f"{socket.gethostname()}.local")):
            flash("Another tag is being flashed. Wait for it to finish.")
        return redirect(url_for("add_tag"))

    @app.post("/tags/wifi")
    def tag_wifi():
        name, password, saved = request.form.get("ssid", ""), request.form.get("password", ""), flasher.load_wifi(database)
        if not password and saved and saved["ssid"] == name:
            password = saved["pass"]
        if not 1 <= len(name.encode()) <= 32 or (password and not 8 <= len(password.encode()) <= 63):
            abort(400, "Enter the network name, and a password of 8 to 63 characters (or none for an open network).")
        flasher.save_wifi(database, name, password)
        flasher.clear()
        flash("WiFi saved.")
        return redirect(url_for("add_tag"))

    @app.post("/tags/<mac>")
    def assign_tag(mac):
        con = get_db()
        if not con.execute("UPDATE tags SET animal_id = ? WHERE mac = ?", (active_animal_id(), mac)).rowcount:
            abort(404)
        con.commit()
        flasher.clear()
        flash("Saved. The tag updates at its next check-in.")
        return redirect(url_for("tags"))

    @app.post("/tags/<mac>/remove")
    def remove_tag(mac):
        con = get_db()
        if not con.execute("DELETE FROM tags WHERE mac = ?", (mac,)).rowcount:
            abort(404)
        con.commit()
        flash("Tag removed.")
        return redirect(url_for("tags"))

    @app.get("/cameras")
    def camera_settings():
        return render_template("cameras.html", cameras=cameras(), saved=video.saved(database))

    def camera_page(camera=None):
        """The add and change pages. A camera's address and login are only saved once it sends video."""
        con, error, streams = get_db(), None, video.saved(database)
        now = streams.get(camera["stream"]) if camera else None
        shared = next(iter(streams.values()), None)
        name, animal_id = (camera["name"], camera["animal_id"]) if camera else ("", request.args.get("animal", type=int))
        ip = now[0] if now else ""
        if request.method == "POST":
            animal_id, name, ip = active_animal_id(), text_field("name", 40), request.form.get("ip", "").strip()
            user, password = request.form.get("username", "").strip(), request.form.get("password", "")
            try:
                if not name and animal_id is None:
                    raise video.CameraError("Pick an animal or enter a name.")
                name, ip = name or find_animal(animal_id)["name"], video.home_address(ip)
                if bool(user) != bool(password):
                    raise video.CameraError("Enter both the username and the password, or leave both blank.")
                login = (user, password) if user else (now or shared or ())[1:]
                if not login:
                    raise video.CameraError("Enter the Camera Account username and password from step 1.")
                stream, wanted = camera["stream"] if camera else video.new_stream(), (ip, *login)
                taken = next((c["name"] for c in cameras() if c["stream"] != stream
                              and streams.get(c["stream"], ("",))[0] == ip), None)
                if taken:
                    raise video.CameraError(f"{taken} already uses that address.")
                if wanted != now:
                    video.check(*wanted)
            except video.CameraError as e:
                error = str(e)
            else:
                playing = wanted == now or video.save(database, stream, wanted)
                if camera:
                    con.execute("UPDATE cameras SET name = ?, animal_id = ? WHERE id = ?", (name, animal_id, camera["id"]))
                    camera_id = camera["id"]
                else:
                    camera_id = con.execute("INSERT INTO cameras (name, stream, animal_id) VALUES (?, ?, ?)",
                                            (name, stream, animal_id)).lastrowid
                con.commit()
                flash(("Saved." if camera else f"{name} added.") + (
                    "" if playing else " The video program didn't restart, so it may not play yet. "
                                       "Run bash server/install.sh on the Pi."))
                return redirect(url_for("webcam", camera_id=camera_id))
        return render_template("camera_edit.html", c=camera, name=name, animal_id=animal_id, ip=ip, ip_saved=bool(now),
                               shared=bool(shared), error=error, animals=active_animals()), 400 if error else 200

    @app.route("/cameras/add", methods=["GET", "POST"])
    def add_camera():
        return camera_page()

    @app.route("/cameras/<int:camera_id>", methods=["GET", "POST"])
    def edit_camera(camera_id):
        con = get_db()
        camera = con.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone() or abort(404)
        if not request.form.get("remove"):
            return camera_page(camera)
        con.execute("DELETE FROM cameras WHERE id = ?", (camera_id,))
        con.commit()
        if camera["stream"] in video.saved(database):
            video.save(database, camera["stream"], None)
        flash("Camera removed.")
        return redirect(url_for("camera_settings"))

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        con = get_db()
        if request.method == "POST":
            flip, zone = request.form.get("flip_time", ""), request.form.get("timezone", "")
            minutes = request.form.get("check_in_minutes", type=int)
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", flip) or zone not in available_timezones():
                abort(400, "Enter a valid time and timezone.")
            if minutes is None or not 1 <= minutes <= 1440:
                abort(400, "Enter a check-in interval of 1 to 1440 minutes.")
            con.executemany("UPDATE settings SET value = ? WHERE key = ?",
                            [(flip, "flip_time"), (zone, "timezone"), (str(minutes), "check_in_minutes")])
            con.commit()
            flash("Saved.")
            return redirect(url_for("settings"))
        saved = backup.last_success(database)
        return render_template("settings.html", s=db.settings(con), zones=sorted(available_timezones()),
                               backup_text=feeding.format_time(saved, rules()[1]) if saved else None)

    return app


if __name__ == "__main__":
    from waitress import serve
    # nginx passes the network's requests on to this (nginx.conf).
    serve(create_app(os.environ.get("PET_DB", "pets.db")), host="127.0.0.1",
          port=int(os.environ.get("PET_PORT", "8081")))
