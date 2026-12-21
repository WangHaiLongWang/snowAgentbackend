from contextlib import contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from coach.config import Settings


class Database:
    """Short-lived sessions. On SQLite acquire the write lock before reading state."""

    def __init__(self, config: Settings):
        self.config = config
        self.sqlite = config.database_url.startswith("sqlite")
        args = {"timeout": 10, "check_same_thread": False} if self.sqlite else {}
        self.engine = create_engine(config.database_url, connect_args=args, hide_parameters=True)
        if self.sqlite:
            event.listen(self.engine, "connect", self._connect)
        self.session = sessionmaker(self.engine, expire_on_commit=False)

    @staticmethod
    def _connect(dbapi, _):
        dbapi.execute("PRAGMA foreign_keys=ON")
        dbapi.execute("PRAGMA busy_timeout=10000")
        dbapi.execute("PRAGMA journal_mode=WAL")

    @contextmanager
    def write(self):
        with self.session.begin() as db:
            if self.sqlite:
                db.execute(text("BEGIN IMMEDIATE"))
            yield db

    def ready(self):
        try:
            with self.engine.connect() as conn:
                return (
                    conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0002_motion"
                )
        except SQLAlchemyError:
            return False
