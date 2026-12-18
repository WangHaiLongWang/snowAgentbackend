"""Dedicated weather process. Start with python -m app.task.weather_updater."""

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.db.models import WeatherSync, utc_now
from app.server import create_app
from app.server.extensions import db
from app.weather.catalog import INTERVAL, SITES, iso
from app.weather.providers import Batch, collect, weather_session
from app.weather.store import claim, save, sync_info

log = logging.getLogger("snowagent.weather")


class WeatherUpdater:
    def __init__(self, app=None, *, client=None, clock=utc_now):
        self.app = app or create_app()
        self.client = client or weather_session()
        self.clock = clock

    def refresh(self, site, *, force=False):
        with self.app.app_context():
            now = self.clock()
            token = claim(site, now, force)
            if not token:
                return "skipped"
            # No connection, transaction or row lock is held during network I/O.
            db.session.remove()
            try:
                batch = collect(site, now, self.client)
                state = save(site.id, token, batch, self.clock())
            except Exception as exc:  # noqa: BLE001 - don't let a single malformed site stop the other polls
                db.session.rollback()
                log.error("resort=%s unexpected=%s", site.id, type(exc).__name__)
                batch = Batch(errors=["worker:internal"])
                state = save(site.id, token, batch, self.clock())
            log.info(
                "resort=%s status=%s forecast=%s errors=%s next=%s",
                site.id,
                state,
                batch.forecast.meta.get("provider") if batch.forecast else None,
                ",".join(batch.errors) or "-",
                iso(now + INTERVAL),
            )
            return state

    def update_all_resorts(self, *, force=True, resort_ids=None):
        outcomes = {}
        for resort_id in resort_ids or SITES:
            try:
                outcomes[resort_id] = self.refresh(SITES[resort_id], force=force)
            except SQLAlchemyError as exc:
                log.error("resort=%s database_error=%s", resort_id, type(exc).__name__)
                outcomes[resort_id] = "failed"
        return outcomes

    def status(self, resort_ids=None):
        with self.app.app_context():
            now = self.clock()
            return {rid: sync_info(db.session.get(WeatherSync, rid), now) for rid in resort_ids or SITES}

    def run_due(self, resort_ids=None):
        """Check the persisted per-site clock with a single read between polls."""
        ids = tuple(resort_ids or SITES)
        now = self.clock()
        with self.app.app_context():
            rows = db.session.scalars(db.select(WeatherSync).where(WeatherSync.resort_id.in_(ids)))
            due_at = {row.resort_id: max(row.next_run_at or now, row.lease_until or now) for row in rows}
        due = [rid for rid in ids if due_at.get(rid, now) <= now]
        if due:
            self.update_all_resorts(force=False, resort_ids=due)
            return 5
        return min(60, max(1, (min(due_at.values()) - now).total_seconds()))

    def run_scheduler(self, resort_ids=None):
        log.info("weather scheduler running, interval=%s", INTERVAL)
        # Poll the persisted clock, not the external sites. A restart or resume
        # after sleep runs overdue sites once, without replaying missed slots.
        while True:
            try:
                delay = self.run_due(resort_ids)
            except SQLAlchemyError as exc:
                log.error("weather clock unavailable=%s", type(exc).__name__)
                delay = 30
            time.sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Refresh immediately except for active leases")
    mode.add_argument("--due", action="store_true", help="Run only overdue sites, then exit")
    mode.add_argument("--status", action="store_true", help="Read the poll clock without fetching weather")
    parser.add_argument("--resort", action="append", choices=sorted(SITES))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with weather_session() as client:
        updater = WeatherUpdater(client=client)
        if args.status:
            print(json.dumps(updater.status(args.resort), ensure_ascii=False, indent=2))
        elif args.once or args.due:
            states = updater.update_all_resorts(force=args.once, resort_ids=args.resort)
            print(json.dumps(states, ensure_ascii=False))
            return int(any(s in ("failed", "partial", "superseded") for s in states.values()))
        else:
            updater.run_scheduler(args.resort)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
