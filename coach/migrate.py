"""Run with python -m coach.migrate from backend/."""

from pathlib import Path

from alembic import command
from alembic.config import Config

from coach.config import ROOT, settings
from coach.storage.database import Database


def upgrade(database):
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "coach_migrations"))
    database.config.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if database.sqlite and database.engine.url.database not in ("", ":memory:"):
        Path(database.engine.url.database).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with database.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")


if __name__ == "__main__":
    db = Database(settings())
    upgrade(db)
    print("SnowAgent database ready")
