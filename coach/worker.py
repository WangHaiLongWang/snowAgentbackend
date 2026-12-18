"""Durable video jobs. Run in a separate process with python -m coach.worker."""

import logging
import re
import threading
import time

from sqlalchemy import delete, or_, select, update

from coach.config import DAY, LEASE_SECONDS, PROMPT_VERSION, settings
from coach.domain.contracts import CoachError
from coach.domain.drills import DRILL_VERSION
from coach.media.evidence import collect
from coach.media.video import Reshoot
from coach.models.evaluator import compare, evaluate
from coach.models.gateway import Gateway, unavailable
from coach.services.analyses import revoke
from coach.services.common import take_quota, uid
from coach.storage.database import Database
from coach.storage.tables import (
    Analysis,
    Conversation,
    GuestSession,
    Heartbeat,
    Plan,
    Principal,
    Profile,
    Quota,
    Report,
    RequestKey,
)

logger = logging.getLogger("coach.worker")
MAX_ATTEMPTS = 3


class LostLease(Exception):
    pass


def heartbeat(db, now):
    db.merge(Heartbeat(id="worker", updated_at=now))


def lock_job(db, job):
    row = db.scalar(
        select(Analysis)
        .where(
            Analysis.id == job.id,
            Analysis.status == "running",
            Analysis.lease_token == job.lease_token,
            Analysis.lease_until > time.time(),
            Analysis.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if not row:
        raise LostLease
    return row


class Worker:
    def __init__(self, database, gateway=None, collector=collect):
        self.database = database
        self.config = database.config
        self.gateway = gateway or Gateway(self.config)
        self.collector = collector

    def claim(self):
        now = time.time()
        with self.database.write() as db:
            heartbeat(db, now)
            expired = (Analysis.status == "running") & (Analysis.lease_until <= now)
            db.execute(
                update(Analysis)
                .where(expired, Analysis.attempts >= MAX_ATTEMPTS)
                .values(
                    status="failed",
                    stage="error",
                    lease_token=None,
                    updated_at=now,
                    error={"code": "WORKER_TIMEOUT", "message": "分析超时，请稍后重试", "retryable": True},
                )
            )
            ready = or_(
                (Analysis.status == "queued") & (Analysis.next_run_at <= now),
                expired & (Analysis.attempts < MAX_ATTEMPTS),
            )
            task_id = db.scalar(
                select(Analysis.id)
                .where(ready, Analysis.deleted_at.is_(None))
                .order_by(Analysis.next_run_at, Analysis.created_at)
                .limit(1)
            )
            if not task_id:
                return None
            token = uid()
            result = db.execute(
                update(Analysis)
                .where(Analysis.id == task_id, ready, Analysis.deleted_at.is_(None))
                .values(
                    status="running",
                    stage="probe",
                    lease_token=token,
                    lease_until=now + LEASE_SECONDS,
                    updated_at=now,
                    error=None,
                    attempts=Analysis.attempts + 1,
                )
            )
            if result.rowcount != 1:
                return None
            return db.get(Analysis, task_id)

    def renew(self, job, stop):
        while not stop.wait(20):
            try:
                with self.database.write() as db:
                    current = lock_job(db, job)
                    current.lease_until = time.time() + LEASE_SECONDS
                    heartbeat(db, time.time())
            except LostLease:
                return
            except Exception as exc:  # noqa: BLE001 - retry renewal until the lease is lost
                logger.warning("renewal error=%s", type(exc).__name__)

    def check(self, job):
        with self.database.session() as db:
            lock_job(db, job)

    def stage(self, job, stage):
        with self.database.write() as db:
            current = lock_job(db, job)
            current.stage, current.updated_at = stage, time.time()
        logger.info("analysis_id=%s stage=%s attempt=%d", job.id, stage, job.attempts)

    def before_call(self, job, mode="fused"):
        with self.database.write() as db:
            row = lock_job(db, job)
            if (
                not row.consent_at
                or row.media_expires_at <= time.time()
                or mode not in self.config.modes_for(f"{row.ski_type}:{row.discipline}")
            ):
                raise unavailable(True)
            take_quota(db, "model:" + row.owner_id, self.config.max_daily_calls, DAY)

    def succeed(self, job, doc):
        now = time.time()
        with self.database.write() as db:
            row = lock_job(db, job)
            review = None
            if row.previous_analysis_id:
                previous = db.scalar(
                    select(Analysis).where(
                        Analysis.owner_id == row.owner_id,
                        Analysis.id == row.previous_analysis_id,
                        Analysis.deleted_at.is_(None),
                    )
                )
                prior = db.scalar(
                    select(Report).where(
                        Report.owner_id == row.owner_id, Report.analysis_id == row.previous_analysis_id
                    )
                )
                if previous and prior:
                    review = compare(row, previous, doc, prior.document)
            versions = {
                "prompt": PROMPT_VERSION,
                "model": self.config.vision_model,
                "schema": doc["schema_version"],
                "drills": DRILL_VERSION,
                "pose": self.config.pose_sha256 if doc["mode"] == "fused" else None,
            }
            db.add(
                Report(
                    id=doc["report_id"],
                    owner_id=row.owner_id,
                    analysis_id=row.id,
                    document=doc,
                    created_at=now,
                    versions=versions,
                    summary=doc["findings"][0]["observation"],
                    review=review,
                )
            )
            row.status, row.stage, row.updated_at = "succeeded", "done", now
            row.lease_token, row.lease_until = None, 0

    def fail(self, job, error):
        with self.database.write() as db:
            row = lock_job(db, job)
            row.lease_token, row.lease_until, row.updated_at = None, 0, time.time()
            if isinstance(error, Reshoot):
                row.status, row.stage, row.guidance = "needs_reshoot", "done", str(error)
            elif error.retryable and row.attempts < MAX_ATTEMPTS:
                row.status, row.stage = "queued", "retry"
                row.next_run_at = time.time() + max(2**row.attempts, error.retry_after)
            else:
                row.status, row.stage, row.error = "failed", "error", error.payload()

    def run_once(self):
        job = self.claim()
        if not job:
            return False
        start = time.monotonic()
        stop = threading.Event()
        renewal = threading.Thread(target=self.renew, args=(job, stop), daemon=True)
        renewal.start()

        def advance(stage):
            self.stage(job, stage)

        def check():
            self.check(job)

        try:
            try:
                skill = f"{job.ski_type}:{job.discipline}"
                if skill not in self.config.available_skills():
                    raise unavailable(True)
                if not job.media_key or job.media_expires_at <= time.time():
                    raise CoachError(410, "MEDIA_EXPIRED", "原片已过期，请重新上传")
                evidence = self.collector(
                    self.config.media / job.media_key, self.config, skill, advance, check
                )
                doc = evaluate(
                    job, evidence, self.gateway, lambda: self.before_call(job, evidence.mode), advance
                )
                self.succeed(job, doc)
            except (Reshoot, CoachError) as exc:
                self.fail(job, exc)
            except LostLease:
                raise
            except Exception as exc:  # noqa: BLE001 - fail the individual job without persisting raw errors
                logger.error("analysis_id=%s exception=%s", job.id, type(exc).__name__)
                self.fail(job, CoachError(500, "PROCESS_ERROR", "分析未能完成，请稍后重试"))
        except LostLease:
            logger.info("analysis_id=%s lease revoked", job.id)
        finally:
            stop.set()
            renewal.join(timeout=2)
            logger.info("analysis_id=%s elapsed_ms=%d", job.id, int((time.monotonic() - start) * 1000))
        return True

    def cleanup(self):
        now = time.time()
        cutoff = now - DAY * self.config.retention_days
        with self.database.write() as db:
            heartbeat(db, now)
            for a in db.scalars(
                select(Analysis).where(
                    Analysis.deleted_at.is_(None),
                    or_(
                        Analysis.created_at < cutoff,
                        (Analysis.status == "uploaded") & (Analysis.media_expires_at <= now),
                    ),
                )
            ):
                revoke(db, a, now)
            for cls in (Quota, RequestKey, GuestSession):
                db.execute(delete(cls).where(cls.expires_at < now))
            db.execute(delete(Conversation).where(Conversation.updated_at < cutoff))
            db.execute(delete(Plan).where(Plan.created_at < cutoff))
            db.execute(delete(Profile).where(Profile.updated_at < cutoff))
            expired = [
                (r.id, r.media_key)
                for r in db.scalars(
                    select(Analysis).where(
                        Analysis.media_expires_at <= now, Analysis.media_key.is_not(None)
                    )
                )
            ]
        for aid, key in expired:
            try:
                (self.config.media / key).unlink(missing_ok=True)
            except OSError:
                logger.warning("pending cleanup analysis_id=%s", aid)
                continue
            with self.database.write() as db:
                db.execute(
                    update(Analysis)
                    .where(Analysis.id == aid, Analysis.media_key == key)
                    .values(media_key=None)
                )
        with self.database.write() as db:
            db.execute(
                delete(Analysis).where(Analysis.deleted_at.is_not(None), Analysis.media_key.is_(None))
            )
            db.execute(
                delete(Principal).where(
                    Principal.kind == "guest",
                    Principal.created_at < cutoff,
                    ~Principal.id.in_(select(GuestSession.owner_id)),
                    ~Principal.id.in_(select(Analysis.owner_id)),
                )
            )
            names = set(db.scalars(select(Analysis.media_key).where(Analysis.media_key.is_not(None))))
        # Only remove aged, server-generated private filenames with no active row.
        if self.config.media.is_dir():
            for path in self.config.media.iterdir():
                if path.name not in names and re.fullmatch(r"[0-9a-f]{32}\.(mp4|mov)(\.part)?", path.name):
                    try:
                        if path.stat().st_mtime < now - 3600:
                            path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("orphan cleanup deferred")

    def run(self):
        last_cleanup = 0
        while True:
            try:
                if time.monotonic() - last_cleanup >= 30 or not last_cleanup:
                    self.cleanup()
                    last_cleanup = time.monotonic()
                if not self.run_once():
                    time.sleep(2)
            except Exception as exc:  # noqa: BLE001 - isolate job failures in the worker loop
                logger.error("worker loop error=%s", type(exc).__name__)
                time.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    database = Database(settings())
    if not database.ready():
        raise SystemExit("Run python -m coach.migrate first")
    Worker(database).run()
