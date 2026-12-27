"""Back up the database to a private git repo, or restore a copy.

  backup.py                        dump the database, commit it and push it
  backup.py restore <sql> <db>     rebuild a database from a dump (never overwrites),
                                   with the photos folder next to the dump, if there is one

setup_backup.sh creates the repo folder and the nightly timer.
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

DUMP = "pets.sql"


def stamp_file(database: str) -> Path:
    return Path(database).with_name("last-backup")


def photo_dir(database: str) -> Path:
    return Path(database).with_name("photos")


def last_success(database: str) -> int | None:
    """When the last backup reached the cloud. None if backups were never set up."""
    try:
        return int(stamp_file(database).read_text())
    except (OSError, ValueError):
        return None


def check(con) -> None:
    problems = [r[0] for r in con.execute("PRAGMA integrity_check")]
    if problems != ["ok"]:
        raise RuntimeError(f"Database check failed: {problems[:3]}")


def dump(database: str) -> str:
    # mode=rw: a missing database is an error, not a new empty one.
    with closing(sqlite3.connect(f"{Path(database).resolve().as_uri()}?mode=rw", uri=True, timeout=30)) as live, \
            closing(sqlite3.connect(":memory:")) as copy:
        live.backup(copy)
        check(copy)
        return "\n".join(copy.iterdump()) + "\n"


def restore(sql_file: str, database: str) -> None:
    target = Path(database)
    if target.exists():
        raise FileExistsError(f"{target} already exists. Move it away first.")
    photos, new_photos = Path(sql_file).with_name("photos"), photo_dir(database)
    if photos.is_dir() and photos.resolve() != new_photos.resolve():
        shutil.copytree(photos, new_photos)  # fails if the folder is already there
    with closing(sqlite3.connect(":memory:")) as copy:
        copy.executescript(Path(sql_file).read_text(encoding="utf-8"))
        check(copy)
        with closing(sqlite3.connect(target)) as new:
            copy.backup(new)


def backup(database: str, repo: str) -> None:
    def git(*args):
        return subprocess.run(["git", "-C", repo, *args], check=True, timeout=120, text=True,
                              stdout=subprocess.PIPE).stdout

    text = dump(database)
    with tempfile.NamedTemporaryFile("w", dir=repo, delete=False, encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(f.name, Path(repo) / DUMP)
    # The repo's copy follows the live folder; replaced photos stay in its history.
    saved = Path(repo) / "photos"
    shutil.rmtree(saved, ignore_errors=True)
    if photo_dir(database).is_dir():
        shutil.copytree(photo_dir(database), saved)
    git("add", "-A")
    if git("status", "--porcelain"):
        git("-c", "user.name=pet-tracking", "-c", "user.email=pet-tracking@localhost",
            "commit", "-q", "-m", time.strftime("Backup %Y-%m-%d %H:%M"))
    # Also sends commits left over from an earlier failed push.
    git("push", "-q", "origin", "HEAD:main")
    stamp_file(database).write_text(str(int(time.time())))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "restore":
        restore(sys.argv[2], sys.argv[3])
        print(f"Restored to {sys.argv[3]}")
    elif len(sys.argv) == 1:
        backup(os.environ["PET_DB"], os.environ["PET_BACKUP_REPO"])
        print("Backed up.")
    else:
        sys.exit(__doc__)
