"""Pet feeding server: tag API, dashboard and settings pages."""
import os
import re
import time
from datetime import time as clock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, available_timezones

from flask import Flask, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

import backup
import db
import feeding

MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
MAX_EVENTS = 200
BACKUP_LATE = 60 * 60 * 60  # 2.5 days, so one missed night doesn't warn


def get_db():
    if "db" not in g:
        g.db = db.connect(current_app.config["DATABASE"])
    return g.db


def rules():
    s = db.settings(get_db())
    return clock.fromisoformat(s["flip_time"]), ZoneInfo(s["timezone"])


def find_animal(animal_id):
    return get_db().execute("SELECT * FROM animals WHERE id = ?", (animal_id,)).fetchone()


def describe(animal, now: int) -> dict:
    """Everything a tag or the dashboard needs to show one animal."""
    flip, tz = rules()
    con = get_db()
    fed, refused = (db.last_event(con, animal["id"], k) for k in ("fed", "refused"))
    st = feeding.status(now, fed, refused, animal["interval_days"], flip, tz)
    daily = animal["interval_days"] == 1
    return {
        "id": animal["id"], "name": animal["name"], "display_name": feeding.plain_text(animal["name"]),
        "interval_days": animal["interval_days"], "two_buttons": bool(animal["two_buttons"]),
        "status": "HUNGRY" if st.hungry else "FED",
        "last_fed": fed, "last_fed_text": feeding.format_time(fed, tz) if fed else None,
        "last_refused": refused if st.refused_is_newer else None,
        "last_refused_text": feeding.format_time(refused, tz) if st.refused_is_newer else None,
        "due_text": feeding.format_date(st.due) if st.due and not daily else None,
    }


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def animal_form():
    name = request.form.get("name", "").strip()
    interval = request.form.get("interval_days", type=int)
    if not 1 <= len(name) <= 40 or interval is None or not 1 <= interval <= 365:
        abort(400, "Enter a name (up to 40 characters) and an interval of 1 to 365 days.")
    return name, interval, int(request.form.get("buttons") == "2")


def create_app(database: str) -> Flask:
    app = Flask(__name__)
    # Only signs one-time notices, so a new key at each start is fine.
    app.config.update(DATABASE=database, SECRET_KEY=os.urandom(32), MAX_CONTENT_LENGTH=256 * 1024)
    db.init(database)

    @app.teardown_appcontext
    def close(_exc):
        con = g.pop("db", None)
        if con is not None:
            con.close()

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
                    undo_id, undo_type, undo_at = e.get("undo_id"), e.get("undo_type"), e.get("undo_at")
                    result = db.record(
                        con, animal, e.get("type"), at, mac, f"{mac}/{eid}",
                        undo_id=f"{mac}/{undo_id}" if isinstance(undo_id, str) and undo_id else None,
                        undo_entry=(undo_type, undo_at) if isinstance(undo_type, str) and is_int(undo_at)
                        and 0 < undo_at < 2**63 else None)
            results.append({"id": eid, "result": result})
        con.commit()
        tag = con.execute("SELECT animal_id FROM tags WHERE mac = ?", (mac,)).fetchone()
        animal = find_animal(tag["animal_id"]) if tag["animal_id"] else None
        flip, tz = rules()
        check_in = now + 60 * int(db.settings(con)["check_in_minutes"])
        return jsonify(server_time=now, next_wake=min(check_in, feeding.next_flip(now, flip, tz)), results=results,
                       flip_minutes=flip.hour * 60 + flip.minute, tz=feeding.posix_tz(tz.key),
                       animal=describe(animal, now) if animal else None)

    # --- Web pages -------------------------------------------------------
    @app.get("/")
    def dashboard():
        now = int(time.time())
        rows = get_db().execute("SELECT * FROM animals WHERE retired_at IS NULL "
                                "ORDER BY name COLLATE NOCASE").fetchall()
        animals = sorted((describe(a, now) for a in rows), key=lambda a: a["status"] != "HUNGRY")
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
        return redirect(url_for("dashboard"))

    @app.get("/animals")
    def animals():
        rows = get_db().execute("SELECT * FROM animals ORDER BY retired_at IS NOT NULL, "
                                "name COLLATE NOCASE").fetchall()
        return render_template("animals.html", animals=rows)

    @app.post("/animals")
    def add_animal():
        con = get_db()
        con.execute("INSERT INTO animals (name, interval_days, two_buttons) VALUES (?, ?, ?)", animal_form())
        con.commit()
        flash("Animal added.")
        return redirect(url_for("animals"))

    @app.get("/animals/<int:animal_id>")
    def animal_page(animal_id):
        animal = find_animal(animal_id) or abort(404)
        _, tz = rules()
        events = get_db().execute("SELECT * FROM events WHERE animal_id = ? ORDER BY at DESC, id DESC "
                                  "LIMIT 100", (animal_id,)).fetchall()
        return render_template("animal.html", animal=animal, events=events,
                               fmt=lambda t: feeding.format_time(t, tz))

    @app.post("/animals/<int:animal_id>")
    def edit_animal(animal_id):
        find_animal(animal_id) or abort(404)
        con = get_db()
        con.execute("UPDATE animals SET name = ?, interval_days = ?, two_buttons = ? WHERE id = ?",
                    (*animal_form(), animal_id))
        con.commit()
        flash("Saved.")
        return redirect(url_for("animal_page", animal_id=animal_id))

    @app.post("/animals/<int:animal_id>/retire")
    def retire_animal(animal_id):
        find_animal(animal_id) or abort(404)
        con = get_db()
        if request.form.get("restore"):
            con.execute("UPDATE animals SET retired_at = NULL WHERE id = ?", (animal_id,))
        else:
            con.execute("UPDATE animals SET retired_at = ? WHERE id = ?", (int(time.time()), animal_id))
            con.execute("UPDATE tags SET animal_id = NULL WHERE animal_id = ?", (animal_id,))
        con.commit()
        return redirect(url_for("animals"))

    @app.get("/tags")
    def tags():
        con = get_db()
        _, tz = rules()
        return render_template(
            "tags.html", fmt=lambda t: feeding.format_time(t, tz),
            tags=con.execute("SELECT * FROM tags ORDER BY animal_id IS NOT NULL, mac").fetchall(),
            animals=con.execute("SELECT id, name FROM animals WHERE retired_at IS NULL "
                                "ORDER BY name COLLATE NOCASE").fetchall())

    @app.post("/tags/<mac>")
    def assign_tag(mac):
        con = get_db()
        animal_id = request.form.get("animal_id", type=int)
        if animal_id is not None:
            animal = find_animal(animal_id)
            if not animal or animal["retired_at"]:
                abort(400, "Choose an active animal.")
        if not con.execute("UPDATE tags SET animal_id = ? WHERE mac = ?", (animal_id, mac)).rowcount:
            abort(404)
        con.commit()
        flash("Saved. The tag updates at its next check-in.")
        return redirect(url_for("tags"))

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
    serve(create_app(os.environ.get("PET_DB", "pets.db")), host="0.0.0.0",
          port=int(os.environ.get("PET_PORT", "8080")))
