import html
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as server
import backup
import care
import db
import feeding
import govee
import readings
import reminders
import video

TZ, FIVE = ZoneInfo("America/Chicago"), time(5)
MAC = "aa:bb:cc:dd:ee:ff"


def at(*parts):
    return int(datetime(*parts, tzinfo=TZ).timestamp())


class Rules(unittest.TestCase):
    def hungry(self, now, fed, days=1):
        return feeding.status(now, fed, None, days, FIVE, TZ).hungry

    def test_daily_flips_at_five_not_midnight(self):
        fed = at(2026, 1, 1, 20)
        self.assertFalse(self.hungry(at(2026, 1, 2, 1), fed))
        self.assertFalse(self.hungry(at(2026, 1, 2, 4, 59), fed))
        self.assertTrue(self.hungry(at(2026, 1, 2, 5), fed))

    def test_four_am_feeding_skips_that_days_flip(self):
        fed = at(2026, 1, 2, 4)
        self.assertFalse(self.hungry(at(2026, 1, 2, 5), fed))
        self.assertTrue(self.hungry(at(2026, 1, 3, 5), fed))

    def test_interval_and_never_fed(self):
        fed = at(2026, 1, 1, 9)
        self.assertFalse(self.hungry(at(2026, 1, 8, 4), fed, 7))
        self.assertTrue(self.hungry(at(2026, 1, 8, 5), fed, 7))
        self.assertTrue(self.hungry(fed, None))

    def test_daylight_saving_changes(self):
        for y, m, d in ((2026, 3, 8), (2026, 11, 1)):
            fed = at(y, m, d - 1, 20) if d > 1 else at(2026, 10, 31, 20)
            self.assertFalse(self.hungry(at(y, m, d, 4, 59), fed))
            self.assertTrue(self.hungry(at(y, m, d, 5), fed))

    def test_next_flip(self):
        self.assertEqual(feeding.next_flip(at(2026, 1, 1, 4), FIVE, TZ), at(2026, 1, 1, 5))
        self.assertEqual(feeding.next_flip(at(2026, 1, 1, 5), FIVE, TZ), at(2026, 1, 2, 5))


class Web(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.c = server.create_app(os.path.join(self.dir.name, "t.db")).test_client()
        self.now = at(2026, 1, 1, 12)
        p = mock.patch.object(server.time, "time", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def add(self, name="Noodle", days=7):
        self.assertEqual(self.c.post("/animals", data=dict(name=name, interval_days=days)).status_code, 302)

    def sync(self, *events):
        r = self.c.post("/api/tag/sync", json=dict(mac=MAC, board="4.2", width=400, height=300, events=list(events)))
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def press(self, eid, kind, when=None, animal=1):
        return dict(id=eid, type=kind, animal_id=animal, at=when)

    def test_tag_registers_then_is_assigned(self):
        self.assertIsNone(self.sync()["animal"])
        self.assertIn(MAC.encode(), self.c.get("/tags").data)
        self.add()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        a = self.sync()["animal"]
        self.assertEqual((a["display_name"], a["statuses"]), ("Noodle", ["HUNGRY", "CLEAN", "HAPPY"]))
        self.assertTrue(a["url"].endswith(".local/animals/1"))
        self.assertEqual(self.c.post(f"/tags/{MAC}/remove").status_code, 302)
        self.assertNotIn(MAC, self.c.get("/tags").text)
        self.assertEqual(self.c.post(f"/tags/{MAC}/remove").status_code, 404)
        self.assertIsNone(self.sync()["animal"])  # still powered on, so it's back as a new tag

    def test_feed_refuse_and_retries(self):
        self.add()
        self.sync()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        fed = self.press("1", "fed", self.now)
        a = self.sync(fed)["animal"]
        self.assertEqual((a["statuses"][0], a["last_fed"], a["feed_days"]), ("JUST FED", self.now, 7))
        self.assertEqual(self.sync(fed)["results"][0]["result"], "duplicate")
        self.now += 60
        self.assertEqual(self.sync(self.press("2", "refused", self.now))["animal"]["statuses"][0], "JUST FED")
        self.assertIn("Refused <b>today</b>", self.c.get("/").text)
        self.c.post("/animals/1/log", data=dict(type="undo"))
        page = self.c.get("/").text
        self.assertNotIn("Refused <b>", page)
        self.assertIn("Ate <b>today</b>", page)

    def test_tag_gets_offline_rules_and_plain_name(self):
        self.add("Zo\u00eb\u2019s \U0001F40D")
        self.sync()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        r = self.sync()
        self.assertEqual((r["tz"], r["flip_minutes"]), ("CST6CDT,M3.2.0,M11.1.0", 300))
        self.assertEqual(r["animal"]["display_name"], "Zoe's ?")

    def test_next_wake_is_check_in_or_flip(self):
        self.assertEqual(self.sync()["next_wake"], self.now + 15 * 60)
        self.now = at(2026, 1, 2, 4, 50)
        self.assertEqual(self.sync()["next_wake"], at(2026, 1, 2, 5))
        form = dict(flip_time="05:00", timezone="America/Chicago")
        self.assertEqual(self.c.post("/settings", data=dict(form, check_in_minutes=0)).status_code, 400)
        self.c.post("/settings", data=dict(form, check_in_minutes=2))
        self.assertEqual(self.sync()["next_wake"], self.now + 120)

    def test_care_presses_are_logged_once(self):
        self.add()
        self.sync()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        clean = self.press("1", "clean", self.now)
        self.assertEqual(self.sync(clean)["animal"]["last_clean"], self.now)
        self.assertEqual(self.sync(clean)["results"][0]["result"], "duplicate")
        self.c.post("/entries/care/1", data=dict(remove=1))
        self.assertEqual(self.sync(clean)["results"][0]["result"], "duplicate")  # removed on the web page, so it stays gone
        self.assertIsNone(self.sync()["animal"]["last_clean"])

    def test_tag_statuses(self):
        self.c.post("/animals", data=dict(name="Noodle", interval_days=7, clean_days=30, handle_days=3))
        self.sync()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        show = lambda *events: self.sync(*events)["animal"]["statuses"]
        self.assertEqual(show(), ["HUNGRY", "DIRTY", "LONELY"])
        presses = [self.press(k, k, self.now) for k in ("fed", "clean", "handled")]
        self.assertEqual(show(*presses), ["JUST FED", "CLEAN", "HAPPY"])
        self.now = at(2026, 1, 4, 4, 59)
        self.assertEqual(show()[2], "HAPPY")
        self.assertIn("Handling: 1 due", self.c.get("/").text)  # the top bar also counts what's due by tomorrow
        self.now = at(2026, 1, 4, 5)
        self.assertEqual(show()[2], "LONELY")
        self.assertEqual(show(self.press("a", "in_shed", self.now))[2], "IN SHED")
        self.assertIn("Handling: none due", self.c.get("/").text)
        self.assertEqual(show(self.press("b", "handled", self.now))[2], "IN SHED")
        self.now = at(2026, 1, 7, 5)
        self.assertEqual(show(self.press("c", "shed", self.now))[2], "LONELY")
        self.c.post("/animals/1/edit", data=dict(name="Noodle", interval_days=7))
        self.assertEqual(show(), ["FED", "CLEAN", "HAPPY"])

    def test_just_fed_lasts_two_days(self):
        fed = at(2026, 1, 1, 20)
        for days, later, expected in ((7, 48 * 3600 - 1, True), (7, 48 * 3600, False), (3, 60, True), (2, 60, False), (1, 60, False)):
            self.assertEqual(feeding.just_fed(fed + later, fed, days), expected, (days, later))
        self.assertFalse(feeding.just_fed(fed, None, 7))

    def test_handling_from_the_web(self):
        self.add()
        self.assertEqual(self.log("handled", "2025-12-29T12:00"), 302)  # needs no note
        self.assertIn("<small>Handled</small><b>3d ago</b>", self.c.get("/animals/1").text)

    def test_bad_tag_input(self):
        self.add()
        r = self.sync(self.press("1", "dance"), self.press("2", "fed", animal=99), self.press("3", ["x"]), "junk")
        self.assertEqual([x["result"] for x in r["results"]], ["rejected"] * 4)
        self.assertEqual(self.c.post("/api/tag/sync", json=dict(mac="nope")).status_code, 400)
        self.assertEqual(self.c.post("/api/tag/sync", json=[1]).status_code, 400)
        future = self.sync(self.press("4", "fed", self.now + 9999))
        self.assertEqual(future["results"][0]["result"], "ok")

    def test_retire_keeps_history_and_frees_tag(self):
        self.add()
        self.sync()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        self.c.post("/animals/1/log", data=dict(type="fed"))
        self.c.post("/animals/1/retire")
        self.assertIsNone(self.sync()["animal"])
        self.assertNotIn(b"Noodle</h2>", self.c.get("/").data)
        self.assertIn("Fed \u00b7 Thu Jan 1, 12:00 PM", self.c.get("/animals/1").text)

    def main(self, path):
        """A page without the top bar, which lists animals on every page."""
        return self.c.get(path).text.split("<main>")[1]

    def test_pages_forms_and_escaping(self):
        self.add("<b>x</b>", 1)
        self.c.post("/animals/1/log", data=dict(type="fed"))
        for path in ("/", "/animals", "/animals/1", "/animals/1/edit", "/tags", "/settings", "/calendar", "/history", "/feeding?days=7", "/log/fed?animal=1", "/entries/feeding/1"):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertNotIn(b"<b>x</b>", r.data)
        self.assertEqual(self.c.get("/animals/77").status_code, 404)
        self.assertEqual(self.c.post("/animals", data=dict(name="", interval_days=1)).status_code, 400)
        self.assertEqual(self.c.post("/settings", data=dict(flip_time="99:00", timezone="UTC", check_in_minutes=15)).status_code, 400)
        self.assertEqual(self.c.post("/settings", data=dict(flip_time="06:30", timezone="America/Denver", check_in_minutes=30)).status_code, 302)
        self.assertIn(b"06:30", self.c.get("/settings").data)
        self.assertEqual(self.c.post("/animals/1/log", data=dict(type="fed"), headers={"Origin": "http://evil.test"}).status_code, 403)

    def test_home_tile_details(self):
        self.c.post("/animals", data=dict(name="Noodle", interval_days=7, full_name="Sir Noodle", morph="Ghost", sex="Male"))
        page = self.c.get("/").text
        self.assertIn('aria-label="Feeding: 1 due"', page)
        self.assertIn('aria-label="Maintenance: none due"', page)
        self.assertIn("Sir Noodle \u00b7 Ghost", page)
        self.assertIn("No feedings yet", page)
        self.log("weight", grams="1024")
        r = self.c.post("/animals/1/log", data=dict(type="fed", back="animal"))
        self.assertEqual(r.location, "/animals/1")
        self.now = at(2026, 1, 3, 1)  # 37 hours later, but two calendar days
        page = self.c.get("/").text
        self.assertIn("Ate <b>2d ago</b>", page)
        self.assertIn("1,024 g", page)

    def log(self, kind, when=None, animal=1, **data):
        when = when or datetime.fromtimestamp(self.now, TZ).strftime("%Y-%m-%dT%H:%M")
        return self.c.post(f"/log/{kind}", data=dict(data, animal_id=animal, at=when)).status_code

    def test_weights(self):
        self.add()
        for bad in ("", "0", "-4", "nan", "inf", "x"):
            self.assertEqual(self.log("weight", grams=bad), 400, bad)
        self.log("weight", grams="52.5")
        self.assertIn("52.5 g", self.c.get("/animals/1").text)
        self.c.post("/entries/care/1", data=dict(remove=1))
        self.assertNotIn("52.5 g", self.c.get("/animals/1").text)
        self.assertEqual(self.c.get("/entries/care/1").status_code, 404)

    def test_past_feedings_can_be_added_moved_and_removed(self):
        self.add()
        self.assertEqual(self.log("fed", "2026-01-01T12:05"), 400)  # the future
        self.assertEqual(self.log("fed", "junk"), 400)
        self.assertEqual(self.log("fed", animal=99), 400)
        self.assertEqual(self.log("fed", "2025-12-20T18:30", food="Rat"), 302)
        self.assertIn("HUNGRY", self.c.get("/").text)
        self.c.post("/entries/feeding/1", data=dict(at="2025-12-30T18:30", food="Mouse"))
        page = self.c.get("/animals/1").text
        self.assertIn("Due in 5d", page)
        self.assertIn("Mouse", page)
        self.c.post("/entries/feeding/1", data=dict(remove=1))
        self.assertIn("No feedings yet", self.c.get("/").text)
        self.assertEqual(self.c.get("/entries/feeding/1").status_code, 404)

    def test_editing_without_changing_the_time_keeps_its_seconds(self):
        self.add()
        self.now += 42
        self.sync(self.press("1", "fed", self.now))
        self.c.post("/entries/feeding/1", data=dict(at="2026-01-01T12:00", notes="slow"))
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        self.assertEqual(self.sync()["animal"]["last_fed"], self.now)

    def test_tag_press_logs_the_usual_meal(self):
        self.c.post("/animals", data=dict(name="Noodle", interval_days=7, food="Rat Frozen", food_size="Rat Small", food_count=2, food_grams=75))
        self.sync(self.press("1", "fed", self.now))
        self.c.post("/animals/1/edit", data=dict(name="Noodle", interval_days=7, food="Mouse"))  # must not rewrite history
        self.assertIn("Rat Frozen \u00b7 2 \u00d7 Rat Small \u00b7 75 g", self.c.get("/animals/1").text)

    def test_undo_never_touches_other_care(self):
        self.add()
        self.sync(self.press("1", "fed", self.now))
        self.now += 60
        self.log("clean", detail="Full clean")
        self.now += 60
        self.c.post("/animals/1/log", data=dict(type="undo"))
        self.assertIn("Full clean", self.c.get("/history").text)
        self.assertIn("No feedings yet", self.c.get("/").text)

    def test_only_a_full_clean_resets_the_reminder(self):
        self.c.post("/animals", data=dict(name="Noodle", interval_days=7, clean_days=30, weigh_days=10))
        self.assertIn("Maintenance: 1 due", self.c.get("/").text)
        self.log("clean", "2025-11-22T12:00", detail="Full clean")  # 40 days ago
        self.assertIn("Clean: 10d overdue", self.c.get("/").text)
        self.log("clean", detail="Water bowl")
        self.assertIn("Clean: 10d overdue", self.c.get("/").text)
        self.log("clean", detail="Full clean")
        self.assertIn("Maintenance: none due", self.c.get("/").text)
        self.assertEqual(self.log("clean", detail="Nope"), 400)

    def test_maintenance_for_several_animals(self):
        for name in ("Ann", "Bob"):
            self.add(name)
        self.assertEqual(self.c.post("/maintenance", data=dict(animal=1, detail="Nope")).status_code, 400)
        self.assertEqual(self.c.post("/maintenance", data=dict(animal=[1, 2], detail="Spot clean")).status_code, 302)
        self.assertIn("Spot clean", self.main("/history?animal=2"))

    def test_custom_reminders(self):
        self.add("Ann")
        bulb = dict(title="Change UVB", category="Maintenance", due="2026-02-01", unit="day", every=180, lead_days=30)
        for bad in (dict(title=""), dict(due="soon"), dict(category="x"), dict(unit="year"), dict(every=0), dict(lead_days=180), dict(animal=9)):
            self.assertEqual(self.c.post("/reminders/add", data={**bulb, **bad}).status_code, 400, bad)
        self.c.post("/reminders/add", data=dict(bulb, animal=1))
        self.c.post("/reminders/add", data=dict(title="Order rats", category="Supplies", due="2026-01-01"))
        act = lambda n, action, due, when="2026-01-01T09:00": self.c.post(
            f"/reminders/{n}", data=dict(action=action, due=due, at=when)).status_code
        bell = lambda: self.c.get("/").text.split('id="due-reminder"')[1].split("</section>")[0]
        self.assertNotIn("Change UVB", bell())  # 31 days before
        self.assertIn("due today", bell())
        self.assertEqual(act(2, "done", "2026-01-01"), 302)  # once, so it's gone for good
        self.assertEqual(self.c.get("/reminders/2").status_code, 404)
        self.assertIn("Order rats", self.main("/history?kind=reminder:Supplies"))
        self.now = at(2026, 1, 2, 12)
        self.assertIn("due in 30d", bell())
        self.assertEqual(act(1, "skipped", "2026-02-01"), 400)  # only once it's due
        self.assertEqual(act(1, "notice", "2026-02-01"), 302)
        self.assertNotIn("Change UVB", bell())
        self.assertIn("Sun Feb 1", self.main("/animals/1"))  # the due date didn't move
        self.now = at(2026, 2, 3, 12)
        self.assertIn("2d overdue", bell())
        self.assertEqual(act(1, "skipped", "2026-02-01", "2026-02-03T09:00"), 302)
        self.assertEqual(act(1, "skipped", "2026-02-01", "2026-02-03T09:00"), 400)  # tapped twice
        self.assertIn("Sun Aug 2", self.main("/animals/1"))
        self.assertIn("Skipped: Change UVB", self.main("/history"))
        self.now = at(2026, 7, 10, 12)
        self.assertIn("due in 23d", bell())  # the heads-up is back for the next round
        self.assertIn("Change UVB", self.main("/calendar?month=2026-08"))
        self.assertEqual(self.c.get("/entries/reminder/2").status_code, 200)
        self.c.post("/entries/reminder/2", data=dict(remove=1))
        self.assertIn("Sun Feb 1", self.main("/animals/1"))  # taking back the skip brings it back
        self.c.post("/reminders/1/edit", data=dict(bulb, due="2026-12-01", unit="", animal=""))
        self.assertIn("General", self.main("/reminders"))
        self.c.post("/reminders/1/edit", data=dict(remove=1))
        self.assertIn("No reminders yet", self.main("/reminders"))

    def test_reminder_months_end_early(self):
        self.assertEqual(reminders.later(date(2026, 1, 31), 1, "month"), date(2026, 2, 28))
        self.assertEqual(reminders.later(date(2026, 11, 30), 3, "month"), date(2027, 2, 28))

    def test_in_shed_lasts_until_the_shed_is_complete(self):
        self.add()
        self.log("shed", "2025-11-22T12:00", detail="Shed complete")
        self.assertIn("Shedding: none", self.c.get("/").text)
        self.log("shed", "2025-12-30T12:00", detail="In shed")
        page = self.c.get("/").text
        self.assertIn("Shedding: 1", page)
        self.assertIn("In shed, day 3", page)
        self.assertIn('value="Shed complete" required checked', self.c.get("/log/shed?animal=1").text)
        self.log("shed", detail="Shed complete")
        self.assertIn("Shedding: none", self.c.get("/").text)

    def test_feeding_several_at_once(self):
        for name in ("Ann", "Bob", "Cat"):
            self.add(name)
        self.assertEqual(self.c.post("/feeding").status_code, 400)
        self.c.post("/feeding", data=dict(animal=[1, 3, 3]))
        page = self.c.get("/feeding").text  # shows the notice too
        self.assertIn("Feeding logged for Ann, Cat.", page)
        page = self.main("/feeding")
        self.assertIn("Bob", page)
        self.assertNotIn("Ann", page)
        self.assertIn("Ann", self.c.get("/feeding?days=7").text)
        self.assertEqual(self.c.get("/history").text.count("Edit "), 2)

    def plans(self, day, month):
        page = self.c.get(f"/calendar?month={month}&day={day}").text
        return page[page.index('id="day"'):page.index('class="legend"')]

    def test_calendar_shows_due_likely_and_overdue(self):
        self.c.post("/animals", data=dict(name="Noodle", interval_days=7, born="2024-02-29"))
        self.log("fed", "2025-12-28T12:00")
        self.assertIn("Noodle", self.plans("2025-12-28", "2025-12"))
        self.assertIn("Feeding &middot; due in 3d", self.plans("2026-01-04", "2026-01"))
        self.assertIn("likely", self.plans("2026-01-11", "2026-01"))
        self.assertIn("likely", self.plans("2027-01-10", "2027-01"))
        self.assertIn("Nothing on this day", self.plans("2026-01-12", "2026-01"))
        self.assertIn("turns 2", self.plans("2026-03-01", "2026-03"))
        self.now = at(2026, 1, 6, 12)
        self.assertIn("2d overdue", self.plans("2026-01-06", "2026-01"))
        self.assertIn("Nothing on this day", self.plans("2026-01-04", "2026-01"))
        for bad in ("month=2026-13", "month=9999-12", "day=x"):
            self.assertEqual(self.c.get(f"/calendar?{bad}").status_code, 400, bad)

    def test_history_folds_groups_and_filters(self):
        for name in ("Ann", "Bob", "Cat"):
            self.add(name)
        self.c.post("/feeding", data=dict(animal=[1, 2, 3]))
        self.log("shed", detail="Shed complete", animal=2)
        self.assertIn("Fed \u00b7 3 animals", self.c.get("/history").text)
        page = self.c.get("/history?animal=2&kind=shed").text
        self.assertIn("Shed complete", page)
        self.assertNotIn("Fed \u00b7", page)

    def test_charts_handle_little_and_flat_data(self):
        self.add()
        for grams in (None, "50", "50", "50.4", "1200"):
            if grams:
                self.now += 86400
                self.log("weight", grams=grams)
            for span in ("3", "12", "all"):
                self.assertEqual(self.c.get(f"/animals/1?range={span}").status_code, 200)
        self.assertIn("polyline", self.c.get("/animals/1").text)

    def test_photos_and_the_highlight(self):
        self.add()
        self.add("Other")
        def send(*bodies, animal=1, **data):
            return self.c.post(f"/animals/{animal}/photos", content_type="multipart/form-data",
                               data=dict(data, photo=[(io.BytesIO(b), "p.jpg") for b in bodies]))
        jpeg = lambda n: b"\xff\xd8\xff" + bytes([n]) * 50
        folder = Path(self.dir.name) / "photos"
        shown = lambda: re.search(r'/photos/(1-\w+\.jpg)', self.c.get("/").text)[1]
        self.assertEqual(send(b"<svg>").status_code, 400)
        self.assertEqual(send().status_code, 400)
        self.assertEqual(send(jpeg(1), b"<svg>").status_code, 400)  # all or nothing
        self.assertEqual(self.main("/animals/1/photos").count("<img"), 0)
        self.assertEqual(send(jpeg(1), jpeg(2)).status_code, 302)
        self.assertEqual(send(jpeg(3), batch=1).status_code, 204)
        send(jpeg(3))  # the same photo again isn't added twice
        self.assertEqual(self.main("/animals/1/photos").count("<img"), 3)
        self.assertEqual(len(list(folder.iterdir())), 3)
        first = shown()  # the first photo stays the highlight until another is picked
        self.assertIn("3 photos", self.c.get("/animals/1").text)
        self.c.post("/animals/1/photos/3")
        self.assertNotEqual(shown(), first)
        self.assertEqual(self.c.get("/animals/1/photos").text.count('aria-label="Highlight'), 1)
        r = self.c.get(f"/photos/{first}")
        self.assertEqual((r.data, r.mimetype), (jpeg(1), "image/jpeg"))
        r.close()
        self.assertEqual(self.c.get("/photos/../t.db").status_code, 404)
        self.assertEqual(send(jpeg(4) + b"0" * 5_000_000).status_code, 413)
        self.assertEqual(self.c.post("/animals/2/photos/1").status_code, 404)  # another animal's photo
        self.c.post("/animals/1/photos/3", data=dict(remove=1))  # deleting the highlight picks another
        self.assertTrue((folder / shown()).exists())
        self.c.post("/animals/1/photos/1", data=dict(remove=1))
        self.c.post("/animals/1/photos/2", data=dict(remove=1))
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual(self.c.get("/").text.count("<img"), 0)

    @mock.patch.object(video, "_restarted", return_value=True)
    @mock.patch.object(video, "_ask")
    def test_cameras_are_checked_then_saved(self, ask, _):
        self.add()
        form = dict(ip="192.168.1.20", animal_id=1, username="keeper", password="p@ss:w/${x}")
        challenge = 'RTSP/1.0 401 Unauthorized\nWWW-Authenticate: Digest realm="r", nonce="n"\n'
        ask.return_value = (401, challenge)
        r = self.c.post("/cameras/add", data=form)
        self.assertEqual(r.status_code, 400)
        self.assertIn("accept that username", r.text)
        self.assertNotIn("p@ss", r.text)
        self.assertIn("No cameras yet", self.c.get("/webcams").text)
        ask.side_effect = ConnectionRefusedError
        self.assertIn("video is turned off", self.c.post("/cameras/add", data=form).text)
        self.assertIn("on your home network", self.c.post("/cameras/add", data=form | dict(ip="8.8.8.8")).text)
        ask.side_effect = lambda ip, url, extra: (200, "") if extra else (401, challenge)
        self.assertEqual(self.c.post("/cameras/add", data=form).location, "/webcams/1")
        path = os.path.join(self.dir.name, "t.db")
        (stream, saved), = video.saved(path).items()
        self.assertEqual(saved, ("192.168.1.20", "keeper", "p@ss:w/${x}"))
        self.assertNotIn("${", video.cameras_file(path).read_text())  # go2rtc would fill it in
        for page in ("/webcams", "/animals/1"):
            self.assertIn(f"embed.html?src={stream}", self.c.get(page).text)
        self.assertIn(f"src={stream}_hd", self.c.get("/webcams/1").text)
        self.assertIn("already uses that address", self.c.post("/cameras/add", data=form).text)
        # A second camera can use the first one's login, and a new name alone isn't checked again.
        self.c.post("/cameras/add", data=dict(ip="192.168.1.21", name="Door"))
        self.assertEqual({s[1:] for s in video.saved(path).values()}, {("keeper", "p@ss:w/${x}")})
        ask.side_effect = OSError
        self.assertEqual(self.c.post("/cameras/2", data=dict(ip="192.168.1.21", name="Gate")).status_code, 302)
        self.assertIn("reach a camera", self.c.post("/cameras/2", data=dict(ip="192.168.1.22", name="Gate")).text)
        self.c.post("/cameras/2", data=dict(remove=1))
        self.assertEqual(list(video.saved(path)), [stream])
        self.c.post("/animals/1/retire")
        self.assertIn("Unassigned", self.c.get("/cameras").text)
        self.assertEqual(self.c.get("/webcams/2").status_code, 404)

    def test_old_readings_give_no_warning(self):
        self.add()
        self.assertIn("None added yet", self.c.get("/environment").text)
        self.c.post("/animals/1/ranges", data=dict(name="Bask", temp_min=78, temp_max=90, humidity_min=60, humidity_max=90))
        self.hear(temp_f=95, humidity=75)
        self.c.post("/sensors/add/aa:bb:cc:00:1a:51", data=dict(name="Warm", animal_id=1, range_id=1))
        page = self.c.get("/environment").text
        self.assertIn("Too warm", page)
        self.assertNotIn("Too dry", page)
        self.now += 3600  # an old reading can't be trusted either way
        page = self.c.get("/environment").text
        self.assertNotIn("Too warm", page)
        self.assertIn("No reading since", page)

    def test_named_ranges_and_their_sensors(self):
        self.add("Pebbles")
        self.add("Graham")
        ranges = "/animals/1/ranges"
        bask = dict(name="Bask", temp_min=115, temp_max=130)
        for bad in (dict(bask, name=""), dict(bask, temp_max=90), dict(name="Bask"), dict(bask, temp_min="nan"),
                    dict(bask, humidity_max=101)):
            self.assertEqual(self.c.post(ranges, data=bad).status_code, 400)
        self.assertEqual(self.c.post(ranges, data=bask).status_code, 302)
        self.assertEqual(self.c.post(ranges, data=dict(bask, name="bask")).status_code, 400)  # the name is taken
        self.assertEqual(self.c.post("/animals/2/ranges", data=bask).status_code, 302)  # but not for another animal
        self.c.post(ranges, data=dict(name="Hide", temp_max=85, humidity_min=20))
        self.hear(temp_f=123.6, humidity=10.5)
        link, sensor = "/sensors/add/aa:bb:cc:00:1a:51", dict(name="Probe", animal_id=1)
        self.assertEqual(self.c.post(link, data=dict(sensor, range_id=2)).status_code, 400)  # Graham's range
        self.assertEqual(self.c.post(link, data=dict(name="Probe", animal_id="", range_id=1)).status_code, 400)
        self.c.post(link, data=sensor)
        text = self.c.get("/environment").text
        self.assertNotIn("Target", text)  # no range, no warnings
        self.assertIn("Pick a range", self.c.get("/sensors/1").text)
        self.c.post("/sensors/1", data=dict(sensor, range_id=1))
        for page in ("/environment", "/animals/1"):
            text = self.c.get(page).text
            self.assertIn("Bask", text)
            self.assertIn("Target 115\u2013130", text)
            self.assertNotIn("Too", text)
        self.assertIn("Sensors: Probe", self.c.get("/animals/1/edit").text)
        self.c.post("/sensors/1", data=dict(sensor, range_id=3))
        text = self.c.get("/environment").text
        for part in ("Too warm", "Too dry", "Target 85 or less", "Target 20 or more"):
            self.assertIn(part, text)
        self.assertEqual(self.c.post("/animals/2/ranges/3", data=bask).status_code, 404)
        self.c.post(ranges + "/3", data=dict(name="Hide", temp_max=125))
        self.assertNotIn("Too warm", self.c.get("/environment").text)
        self.c.post(ranges + "/3", data=dict(remove=1))
        self.assertIn("Pick a range", self.c.get("/sensors/1").text)
        self.c.post("/sensors/1", data=dict(sensor, range_id=1))
        self.c.post("/animals/1/retire")
        self.assertNotIn("Target", self.c.get("/environment").text)

    def past(self, *rows, address="aa:bb:cc:00:1a:51", animal=1):
        con = readings.connect(os.path.join(self.dir.name, "t.db"))
        for ago, temp, humidity in rows:
            readings.save(con, address, animal, self.now - ago, temp, humidity)
        con.commit()
        con.close()

    def points(self, period="24h", sensor=1):
        found = re.findall(r'data-points="([^"]*)"', self.c.get(f"/sensors/{sensor}?period={period}").text)
        return [json.loads(html.unescape(f)) for f in found]

    def test_sensor_graphs(self):
        self.add()
        self.add("Other")
        self.c.post("/animals/1/ranges", data=dict(name="Bask", temp_min=110, temp_max=130))
        self.hear()
        self.c.post("/sensors/add/aa:bb:cc:00:1a:51", data=dict(name="Probe", animal_id=1, range_id=1))
        self.assertIn("No history", self.c.get("/sensors/1").text)
        self.past((3590, 120, 10), (3591, 121, 11), (3592, 125, 12), (7200, 118, 14), (3 * 86400, 60, 50), (40 * 86400, 50, 40))
        temp, humidity = self.points()
        self.assertEqual([p[2] for p in temp], ["118.0\u00b0F", "122.0\u00b0F"])  # averaged over five minutes
        self.assertIn("120.0\u2013125.0", temp[1][3])
        self.assertEqual([p[2] for p in humidity], ["14%", "11%"])
        page = self.c.get("/sensors/1").text
        self.assertIn("Highest 130", page)
        self.assertEqual(re.search(r'class="trace" d="([^"]*)"', page)[1].count("M"), 2)  # silence isn't bridged
        self.assertEqual(len(self.points("week")[0]), 3)
        self.assertEqual(len(self.points("year")[0]), 3)
        self.assertEqual(self.c.get("/sensors/1?period=nope").status_code, 200)
        self.assertEqual(self.c.get("/sensors/9").status_code, 404)
        self.assertEqual([p[2] for p in self.points("4h")[0]], ["118.0\u00b0F", "122.0\u00b0F"])
        self.assertEqual(len(self.points("60m")[0]), 1)
        self.assertIn('?period=4h" aria-current', self.c.get("/sensors/1").text)
        custom = self.c.get("/sensors/1?from=2025-12-29T11:00&to=2025-12-29T13:00").text
        self.assertIn("60.0\u00b0F", html.unescape(custom))
        self.assertNotIn("aria-current=\"true\">4 hours", custom)
        self.assertNotIn("data-refresh", custom)
        for bad in ("from=2025-12-30T11:00&to=2025-12-29T13:00", "from=x&to=y", "from=2027-01-01T00:00&to=2027-01-02T00:00",
                    "from=0001-01-01T00:00&to=0001-01-02T00:00", "to=2025-12-29T13:00"):
            page = self.c.get("/sensors/1?" + bad)
            self.assertEqual(page.status_code, 200)
            self.assertIn("before the end", html.unescape(page.text))
        self.assertEqual(self.c.get("/sensors/1?from=0001-01-01T00:00&to=9999-12-31T23:59").status_code, 200)
        self.assertIn('class="trace"', self.c.get("/environment").text)
        page = self.c.get("/animals/1").text
        card = page[page.index('<a class="env'):]
        card = card[:card.index("</a>")]
        self.assertIn('href="/sensors/1"', card)
        self.assertEqual(card.count("<a "), 1)  # the whole card is the only link
        self.assertEqual(card.count('class="trace"'), 2)
        self.assertEqual(re.findall(r"<span>([\d.]+(?:\u00b0|%))</span>", card), ["130\u00b0", "120\u00b0", "110\u00b0", "14.5%", "12%", "9.5%"])
        self.c.post("/sensors/1", data=dict(name="Probe", animal_id=2))  # the history stays with the first animal
        self.assertIn("No history", self.c.get("/sensors/1").text)

    def test_graph_dates_across_a_clock_change(self):
        self.now = at(2026, 11, 3, 12)
        for length in [p[1] for p in readings.PERIODS.values()] + [2 * 86400, 60 * 86400, readings.KEEP]:
            ticks = readings.time_ticks(self.now - length, self.now, TZ)
            self.assertTrue(3 <= len(ticks) <= 13, (length, ticks))
            if length != 2 * 86400:  # noon comes round twice
                self.assertEqual(len({t["text"] for t in ticks}), len(ticks))
            self.assertTrue(all(0 <= t["left"] <= 100 for t in ticks))
        change = at(2026, 11, 1, 4)
        self.assertEqual([t["text"] for t in readings.time_ticks(change - 4 * 3600, change, TZ)],
                         ["1 AM", "1 AM", "2 AM", "3 AM"])

    def test_scale_covers_readings_and_limits(self):
        rows = [dict(temp_low=75.2, temp_high=80, humidity_low=99, humidity_high=100)]
        limits = dict(temp_min=72, temp_max=88, humidity_min=None, humidity_max=None)
        self.assertEqual(readings.scale(rows, limits, "temp"), (72, 88, [72, 75, 80, 85, 88]))
        self.assertEqual(readings.scale(rows, dict(limits, temp_min=77), "temp")[:2], (75.2, 88))
        self.assertEqual(readings.scale(rows, dict(limits, temp_min=None, temp_max=None), "temp")[:2], (75.2, 80))
        self.assertEqual(readings.scale(rows, limits, "humidity")[:2], (95, 100))

    def test_history_is_deleted_after_two_years(self):
        self.past((readings.KEEP + 7200, 50, 40), (readings.KEEP - 7200, 60, 40), (0, 70, 40))
        con = readings.connect(os.path.join(self.dir.name, "t.db"))
        readings.prune(con, self.now)
        for table in readings.TABLES:
            self.assertEqual([r[0] for r in con.execute(f"SELECT temp FROM {table} ORDER BY at")], [60, 70])
        con.close()

    def hear(self, address="aa:bb:cc:00:1a:51", name="GVH5075_1A51", **over):
        con = db.connect(os.path.join(self.dir.name, "t.db"))
        db.hear(con, dict(dict(address=address, name=name, temp_f=91.8, humidity=41, battery=61, rssi=-79, at=self.now), **over))
        con.commit()
        con.close()

    def test_adding_a_sensor_to_an_animal(self):
        self.add()
        self.assertIn("isn't hearing", self.c.get("/sensors/add").text)
        self.hear()
        self.hear("aa:bb:cc:00:93:f5", "<b>93F5")
        page = self.c.get("/sensors/add?animal=1").text
        self.assertIn("GVH5075_1A51", page)
        self.assertIn("91.8", page)
        self.assertNotIn("<b>93F5", page)
        link = "/sensors/add/aa:bb:cc:00:1a:51?animal=1"
        self.assertIn('value="1" selected', self.c.get(link).text)
        self.assertEqual(self.c.post(link, data=dict(name="", animal_id=1)).status_code, 400)
        self.assertEqual(self.c.post(link, data=dict(name="Warm side", animal_id=99)).status_code, 400)
        self.assertTrue(self.c.post(link, data=dict(name="Warm side", animal_id=1)).location.endswith("/animals/1"))
        page = self.c.get("/animals/1").text
        self.assertIn("Warm side", page)
        self.assertIn("91.8", page)
        self.assertNotIn("GVH5075_1A51", self.c.get("/sensors/add").text)  # not offered twice
        self.assertTrue(self.c.post(link, data=dict(name="Again", animal_id=1)).location.endswith("/sensors"))
        self.now += 60
        self.hear(name="", temp_f=70.5, battery=9)  # later readings follow it
        page = self.c.get("/environment").text
        self.assertIn("70.5", page)
        self.assertIn("Battery low", page)
        self.c.post("/sensors/1", data=dict(name="Cool side", animal_id=""))
        self.assertNotIn("Cool side", self.c.get("/animals/1").text)
        self.assertIn("Cool side", self.c.get("/sensors").text)
        self.c.post("/sensors/1", data=dict(remove=1))
        self.assertIn("GVH5075_1A51", self.c.get("/sensors/add").text)  # can be added again
        self.now += 3600
        self.assertNotIn("GVH5075_1A51", self.c.get("/sensors/add").text)
        self.assertEqual(self.c.get("/sensors/add/00:00:00:00:00:00").status_code, 404)


    def test_outlets_belong_to_animals_one_by_one(self):
        address = "5c:e7:53:93:99:d3"
        def hear(state):
            con = db.connect(os.path.join(self.dir.name, "t.db"))
            db.hear_outlet(con, dict(address=address, name="ihoment_H5082_99D3", state=state, at=self.now))
            con.commit()
            con.close()
        self.add()
        self.c.post("/animals", data=dict(name="Biscuit", interval_days=7))
        hear(1)
        self.assertIn("5C:E7:53:93:99:D2", self.c.get("/sensors/add").text)  # the Govee app's version of the address
        form = dict(name="Top shelf", left_label="Heat lamp", left_color="red", left_animal=1,
                    right_label="UVB", right_color="purple", right_animal=2)
        self.c.post(f"/outlets/add/{address}", data=form)
        self.assertNotIn("5C:E7:53:93:99:D2", self.c.get("/sensors/add").text)
        state = lambda page: re.findall(r"(Heat lamp|UVB).*?>(On|Off|\?\?)<", self.c.get(page).text, re.S)
        self.assertEqual(state("/animals/1"), [("Heat lamp", "Off")])
        self.assertEqual(state("/animals/2"), [("UVB", "On")])
        hear(2)
        self.assertEqual(sorted(state("/environment?type=outlets")), [("Heat lamp", "On"), ("UVB", "Off")])
        self.now += 600
        self.assertEqual(state("/animals/1"), [("Heat lamp", "??")])
        self.c.post("/outlets/1", data=dict(form, right_label=""))
        self.assertEqual(state("/environment?type=outlets"), [("Heat lamp", "??")])
        self.c.post("/outlets/1", data=dict(remove=1))
        self.assertEqual(state("/environment?type=outlets"), [])

    def test_outlet_history(self):
        address = "5c:e7:53:93:99:d3"
        self.add()
        con = db.connect(os.path.join(self.dir.name, "t.db"))
        db.hear_outlet(con, dict(address=address, name="ihoment_H5082_99D3", state=2, at=self.now))
        con.commit()
        con.close()
        form = dict(name="Top shelf", left_label="Heat lamp", left_color="red", left_animal=1, right_label="", right_color="purple")
        self.c.post(f"/outlets/add/{address}", data=form)
        self.assertEqual(self.c.get("/outlets/1").text.count("No history"), 2)
        now = self.now // 60 * 60
        con = readings.connect(os.path.join(self.dir.name, "t.db"))
        for ago in [*range(180, 120, -1), *range(100, 0, -1)]:  # on for an hour, silent for 20 minutes, off, then on for 30
            readings.save_outlet(con, address, "left", 1, now - ago * 60, ago > 120 or ago <= 30)
        readings.save_outlet(con, address, "left", 1, now - readings.KEEP - 7200, True)
        readings.prune(con, self.now)
        con.commit()
        found = readings.stretches(con, (address, "left", 1), 0, now)
        self.assertEqual([((now - s["start"]) // 60, (now - s["end"]) // 60, s["text"]) for s in found],
                         [(180, 120, "On"), (100, 30, "Off"), (30, 0, "On")])
        con.close()
        page = self.c.get("/outlets/1").text
        self.assertIn("on 1 h 30 min", page)
        self.assertEqual(page.count("No history"), 1)
        self.assertEqual(re.search(r'class="trace" d="([^"]*)"', page)[1].count("M"), 2)  # silence isn't bridged
        self.assertIn("h a day", self.c.get("/outlets/1?period=year").text)
        for page in ("/animals/1", "/environment?type=outlets"):
            self.assertIn('href="/outlets/1"', self.c.get(page).text)
            self.assertNotIn('class="trace"', self.c.get(page).text)
        self.c.post("/outlets/1", data=dict(form, left_animal=""))  # the history stays with the animal
        self.assertEqual(self.c.get("/outlets/1").text.count("No history"), 2)
        self.assertEqual(self.c.get("/outlets/9").status_code, 404)


class Broadcasts(unittest.TestCase):
    """Real broadcasts heard from the Pi, except where noted."""
    SENSOR = "0d09475648353037355f34383630030388ec02010509ff88ec0007c0c93800"

    def test_sensor(self):
        self.assertEqual(govee.decode(bytes.fromhex(self.SENSOR)),
                         ("GVH5075_4860", {"temp_f": 123.4, "humidity": 10.5, "battery": 56}))

    def test_below_freezing(self):  # made up: -1.2 C, 45.6%
        self.assertEqual(govee.climate(bytes.fromhex("0080 30a8 3800")), {"temp_f": 29.8, "humidity": 45.6, "battery": 56})

    def test_outlets(self):
        self.assertEqual([govee.outlet_state(bytes.fromhex("0319000008ff4388ec000201" + s)) for s in ("00", "01", "03", "04")],
                         [0, 1, 3, None])
        self.assertIsNone(govee.outlet_state(bytes.fromhex("020105130969686f6d656e745f48353038325f39394433")))

    def test_other_devices_and_damaged_data_give_no_reading(self):
        for data in ("020105130969686f6d656e745f48353038325f45384239",  # outlet
                     "0201061109476f7665655f48373036435f3032343008ff4388ec00020100", "", "ff", "05ff88ec"):
            self.assertIsNone(govee.decode(bytes.fromhex(data))[1])
        whole = bytes.fromhex(self.SENSOR)
        for end in range(len(whole)):
            self.assertIsNone(govee.decode(whole[:end])[1])
        self.assertIsNone(govee.climate(bytes.fromhex("007fffff3800")))


class Upgrade(unittest.TestCase):
    def test_first_release_database_gets_the_new_columns(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "old.db")
            con = sqlite3.connect(path)
            con.executescript("CREATE TABLE animals (id INTEGER PRIMARY KEY, name TEXT NOT NULL, interval_days INTEGER NOT NULL, "
                              "retired_at INTEGER);"
                              "INSERT INTO animals (name, interval_days) VALUES ('Noodle', 7);")
            con.close()
            for _ in range(2):  # and starting again is harmless
                page = server.create_app(path).test_client().get("/")
                self.assertIn(b"Noodle", page.data)
                self.assertEqual(server.create_app(path).test_client().get("/animals/1").status_code, 200)


class Backup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db, self.repo, self.cloud = (str(self.dir / n) for n in ("pets.db", "backup", "cloud.git"))
        self.git("init", "-q", "--bare", "-b", "main", self.cloud)
        self.git("init", "-q", "-b", "main", self.repo)
        self.git("-C", self.repo, "remote", "add", "origin", self.cloud)
        db.init(self.db)
        self.add("Zo\u00eb's; 'snake'")

    def git(self, *args):
        return subprocess.run(["git", *args], check=True, capture_output=True, encoding="utf-8").stdout

    def add(self, name):
        con = db.connect(self.db)
        con.execute("INSERT INTO animals (name, interval_days) VALUES (?, 7)", (name,))
        con.execute("INSERT INTO events (animal_id, type, at, source) VALUES (last_insert_rowid(), 'fed', 1000, 'web')")
        con.commit()
        con.close()

    def rows(self, path):
        con = sqlite3.connect(path)
        try:
            return {t: con.execute(f"SELECT * FROM {t}").fetchall() for t in ("animals", "events", "tags", "settings")}
        finally:
            con.close()

    def test_cloud_copy_restores_to_the_same_data(self):
        backup.backup(self.db, self.repo)
        dump, new = self.dir / "from_cloud.sql", str(self.dir / "new.db")
        dump.write_text(self.git("-C", self.cloud, "show", "main:pets.sql"), encoding="utf-8")
        backup.restore(str(dump), new)
        self.assertEqual(self.rows(new), self.rows(self.db))
        with self.assertRaises(FileExistsError):
            backup.restore(str(dump), new)
        page = server.create_app(new).test_client().get("/")
        self.assertEqual(page.status_code, 200)

    def test_photos_are_backed_up_and_restored(self):
        live = backup.photo_dir(self.db)
        live.mkdir()
        (live / "1-old.jpg").write_bytes(b"old")
        backup.backup(self.db, self.repo)
        (live / "1-old.jpg").unlink()
        (live / "1-new.jpg").write_bytes(b"new")
        backup.backup(self.db, self.repo)
        copy, new = self.dir / "copy", self.dir / "restored"
        self.git("clone", "-q", self.cloud, str(copy))
        new.mkdir()
        backup.restore(str(copy / "pets.sql"), str(new / "pets.db"))
        self.assertEqual([(p.name, p.read_bytes()) for p in (new / "photos").iterdir()], [("1-new.jpg", b"new")])

    def test_sensor_history_is_left_out(self):
        con = readings.connect(self.db)
        readings.save(con, "aa:bb:cc:00:1a:51", 1, 1_700_000_000, 99.9, 50)
        con.commit()
        con.close()
        backup.backup(self.db, self.repo)
        self.assertEqual(self.git("-C", self.repo, "ls-files").split(), ["pets.sql"])
        self.assertNotIn("99.9", (Path(self.repo) / "pets.sql").read_text(encoding="utf-8"))

    def test_failed_push_is_not_a_success_and_is_sent_later(self):
        self.git("-C", self.repo, "remote", "set-url", "origin", str(self.dir / "missing.git"))
        with self.assertRaises(subprocess.CalledProcessError):
            backup.backup(self.db, self.repo)
        self.assertIsNone(backup.last_success(self.db))
        self.git("-C", self.repo, "remote", "set-url", "origin", self.cloud)
        backup.backup(self.db, self.repo)
        self.assertIsNotNone(backup.last_success(self.db))
        self.assertIn("snake", self.git("-C", self.cloud, "show", "main:pets.sql"))

    def test_missing_database_is_an_error(self):
        with self.assertRaises(sqlite3.OperationalError):
            backup.dump(str(self.dir / "nope.db"))

    def test_dashboard_warns_only_when_backups_stop(self):
        c = server.create_app(self.db).test_client()
        self.assertNotIn(b"cloud backup", c.get("/").data)
        self.assertIn(b"Not set up", c.get("/settings").data)
        backup.stamp_file(self.db).write_text(str(int(server.time.time()) - 86400))
        self.assertNotIn(b"cloud backup", c.get("/").data)
        backup.stamp_file(self.db).write_text(str(int(server.time.time()) - 3 * 86400))
        self.assertIn(b"cloud backup", c.get("/").data)


if __name__ == "__main__":
    unittest.main()
