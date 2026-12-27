import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as server
import backup
import db
import feeding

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

    def add(self, name="Noodle", days=7, buttons=2):
        self.assertEqual(self.c.post("/animals", data=dict(name=name, interval_days=days, buttons=buttons)).status_code, 302)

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
        self.assertEqual((a["name"], a["status"]), ("Noodle", "HUNGRY"))

    def test_feed_refuse_undo_and_retries(self):
        self.add()
        self.sync()
        self.c.post(f"/tags/{MAC}", data=dict(animal_id=1))
        fed = self.press("1", "fed", self.now)
        r = self.sync(fed)
        self.assertEqual((r["animal"]["status"], r["animal"]["due_text"]), ("FED", "Thu Jan 8"))
        self.assertEqual(self.sync(fed)["results"][0]["result"], "duplicate")
        self.now += 60
        r = self.sync(self.press("2", "refused", self.now))["animal"]
        self.assertEqual((r["status"], r["last_refused"]), ("FED", self.now))
        self.now += 60
        undo = self.press("3", "undo", self.now)
        self.assertIsNone(self.sync(undo)["animal"]["last_refused"])
        # A retried undo must not also remove the feeding.
        r = self.sync(undo)
        self.assertEqual((r["results"][0]["result"], r["animal"]["status"]), ("duplicate", "FED"))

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

    def test_late_undo_leaves_newer_event(self):
        self.add()
        t = self.now
        self.now += 1000
        self.c.post("/animals/1/log", data=dict(type="fed"))
        self.assertEqual(self.sync(self.press("9", "undo", t))["results"][0]["result"], "nothing_to_undo")

    def test_undo_removes_only_the_named_entry(self):
        self.add()
        self.sync(self.press("1", "fed", self.now))
        first = self.now
        self.now += 100
        self.sync(self.press("2", "fed", self.now))
        by_time = dict(self.press("3", "undo", self.now), undo_type="fed", undo_at=self.now)
        self.c.post("/animals/1/log", data=dict(type="undo"))
        # Already undone on the web page, so the older feeding must stay.
        self.assertEqual(self.sync(by_time)["results"][0]["result"], "nothing_to_undo")
        by_time = dict(self.press("4", "undo", self.now), undo_type="fed", undo_at=first)
        self.assertEqual(self.sync(by_time)["results"][0]["result"], "ok")

    def test_undo_by_id_works_when_the_tag_clock_is_ahead(self):
        self.add()
        fed = self.press("1", "fed", self.now + 5)  # the server moves this back to its own time
        undo = dict(self.press("2", "undo", self.now + 6), undo_id="1", undo_type="fed", undo_at=self.now + 5)
        self.assertEqual([r["result"] for r in self.sync(fed, undo)["results"]], ["ok", "ok"])
        again = dict(self.press("3", "undo", self.now + 7), undo_id="1")
        self.assertEqual(self.sync(again)["results"][0]["result"], "nothing_to_undo")

    def test_bad_tag_input(self):
        self.add(buttons=1)
        r = self.sync(self.press("1", "refused"), self.press("2", "fed", animal=99), self.press("3", ["x"]), "junk")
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
        self.assertIn(b"Fed Thu Jan 1, 12:00 PM", self.c.get("/animals/1").data)

    def test_pages_forms_and_escaping(self):
        self.add("<b>x</b>", 1)
        for path in ("/", "/animals", "/animals/1", "/tags", "/settings"):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertNotIn(b"<b>x</b>", r.data)
        self.assertEqual(self.c.get("/animals/77").status_code, 404)
        self.assertEqual(self.c.post("/animals", data=dict(name="", interval_days=1)).status_code, 400)
        self.assertEqual(self.c.post("/settings", data=dict(flip_time="99:00", timezone="UTC", check_in_minutes=15)).status_code, 400)
        self.assertEqual(self.c.post("/settings", data=dict(flip_time="06:30", timezone="America/Denver", check_in_minutes=30)).status_code, 302)
        self.assertIn(b"06:30", self.c.get("/settings").data)
        self.assertEqual(self.c.post("/animals/1/log", data=dict(type="fed"), headers={"Origin": "http://evil.test"}).status_code, 403)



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
