"""Create a consistent copy of an Agent SQLite database at a new path."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy.engine import make_url

from coach.config import settings


def copy_database(source: Path, destination: Path):
    if not source.is_file() or source.resolve() == destination.resolve():
        raise ValueError("Select a valid Agent database and a new destination")
    destination.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT version_num FROM alembic_version").fetchone() not in {
            ("0001_coach",),
            ("0002_motion",),
        }:
            raise ValueError("Unexpected schema version")
        os.close(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with closing(sqlite3.connect(destination)) as copy:
                db.backup(copy)
                if copy.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise ValueError("Snapshot integrity check failed")
                if copy.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Inconsistent references")
        except Exception:
            destination.unlink(missing_ok=True)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--from-snapshot", type=Path)
    args = parser.parse_args()
    url = make_url(settings().database_url)
    if not args.from_snapshot and (url.get_backend_name() != "sqlite" or not url.database):
        raise SystemExit("Use the deployment database backup service for non-SQLite databases")
    copy_database(args.from_snapshot or Path(url.database), args.destination)
    print("Snapshot integrity and references verified")
