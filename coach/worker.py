"""Durable video jobs. Run in a separate process with python -m coach.worker."""

import json
import logging
import re
import threading
import time
import zlib

from sqlalchemy import delete, or_, select, update

from coach.config import DAY, LEASE_SECONDS, PROMPT_VERSION, settings
from coach.domain.contracts import CoachError
from coach.domain.drills import DRILL_VERSION
from coach.domain.scoring import compare_tracks
from coach.media.evidence import collect
from coach.media.motion import process_motion
from coach.media.video import Reshoot
from coach.models.evaluator import VALIDATOR, compare, evaluate
from coach.models.gateway import Gateway, unavailable
from coach.models.motion_review import local_report, review_metrics
from coach.services.analyses import revoke
from coach.services.common import take_quota, uid
from coach.storage.database import Database
from coach.storage.tables import (
    Analysis,
    Conversation,
    GuestSession,
    Heartbeat,
    MotionTrack,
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
    def __init__(self, database, gateway=None, collector=None, motion_processor=process_motion):
        self.database = database
        self.config = database.config
        self.gateway = gateway or Gateway(self.config)
        self.collector = collector
        self.motion_processor = motion_processor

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
                    progress=1,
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
            current.progress = max(
                current.progress, {"pose": 4, "scoring": 88, "evaluate": 92, "validate": 97}.get(stage, 2)
            )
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

    def progress(self, job, percent):
        with self.database.write() as db:
            row = lock_job(db, job)
            row.progress = max(row.progress, min(98, percent))
            row.updated_at = time.time()

    def before_summary(self, job):
        with self.database.write() as db:
            row = lock_job(db, job)
            if (
                not row.use_mimo
                or row.consent_version != "motion-summary-v1"
                or row.media_expires_at <= time.time()
            ):
                raise CoachError(403, "CONSENT_REQUIRED", "未授权发送匿名指标")
            take_quota(db, "model:" + row.owner_id, self.config.max_daily_calls, DAY)

    def reference(self, job, motion):
        if not job.previous_analysis_id:
            return None
        reason = "只有同板型、同专项、同机位和相同已知站姿的可评分片段才进行轨迹对照。"
        with self.database.session() as db:
            prior = db.scalar(
                select(Analysis).where(
                    Analysis.id == job.previous_analysis_id,
                    Analysis.owner_id == job.owner_id,
                    Analysis.deleted_at.is_(None),
                )
            )
            track = db.get(MotionTrack, prior.id) if prior else None
            report = db.scalar(
                select(Report).filter_by(analysis_id=job.previous_analysis_id, owner_id=job.owner_id)
            )
            if (
                prior
                and report
                and track
                and track.owner_id == job.owner_id
                and job.camera_view != "unknown"
                and (job.ski_type == "ski" or job.stance != "unknown")
                and all(
                    getattr(prior, k) == getattr(job, k)
                    for k in ("ski_type", "discipline", "camera_view", "stance")
                )
                and report.document.get("scorecard", {}).get("total") is not None
                and report.document["scorecard"]["version"] == motion.summary["scores"]["version"]
                and motion.summary["scores"]["total"] is not None
            ):
                match = compare_tracks(
                    motion.frames,
                    motion.segments,
                    json.loads(zlib.decompress(track.frames)),
                    track.segments,
                )
                if match:
                    return {**match, "reason": None}
                reason = "没有可配对的同向完整弯，或同名关节可用数据不足。"
        return {"similarity": None, "matches": [], "reason": reason}

    def succeed(self, job, doc, motion=None, skeleton_key=None):
        compressed = None
        if motion:
            motion.summary["comparison"] = self.reference(job, motion)
            compressed = zlib.compress(
                json.dumps(motion.frames, allow_nan=False, separators=(",", ":")).encode()
            )
        now = time.time()
        with self.database.write() as db:
            row = lock_job(db, job)
            review = None
            if row.media_expires_at <= now:
                raise CoachError(410, "MEDIA_EXPIRED", "分析期间原片已过期")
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
            if motion:
                if not row.previous_analysis_id:
                    motion.summary["comparison"] = None
                if review and (motion.summary["comparison"] or {}).get("reason"):
                    review["comparable"] = False
                    review["decision"] = motion.summary["comparison"]["reason"]
                row.skeleton_key = skeleton_key
                db.add(
                    MotionTrack(
                        analysis_id=row.id,
                        owner_id=row.owner_id,
                        created_at=now,
                        summary={k: v for k, v in motion.summary.items() if k != "scores"},
                        segments=motion.segments,
                        frames=compressed,
                    )
                )
            versions = {
                "prompt": PROMPT_VERSION,
                "model": self.config.vision_model
                if doc["mode"] != "motion"
                else (motion.summary.get("ai") or {}).get("model"),
                "schema": doc["schema_version"],
                "drills": DRILL_VERSION,
                "pose": self.config.pose_sha256 if doc["mode"] in ("fused", "motion") else None,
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
            row.progress = 100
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

    def process(self, job, advance, check):
        local = job.analysis_mode == "motion"
        skill = f"{job.ski_type}:{job.discipline}"
        modes = self.config.modes_for(skill) if not local else set()
        if local:
            if not self.config.local_motion_enabled or not self.config.pose_ready:
                raise CoachError(503, "POSE_UNAVAILABLE", "本地骨架模型未就绪")
            if job.consent_version not in ("motion-local-v1", "motion-summary-v1"):
                raise CoachError(403, "CONSENT_REQUIRED", "请授权本地处理")
        elif not modes:
            raise unavailable(True)
        if not job.media_key or job.media_expires_at <= time.time():
            raise CoachError(410, "MEDIA_EXPIRED", "原片已过期，请重新上传")
        path = self.config.media / job.media_key
        motion = None
        skeleton_key = None
        committed = False
        try:
            if local or (self.collector is None and "fused" in modes):
                skeleton_key = job.lease_token + ".skeleton.mp4"
                motion = self.motion_processor(
                    path,
                    self.config.media / skeleton_key,
                    job,
                    self.config,
                    advance,
                    check,
                    lambda pct: self.progress(job, pct),
                )
            if local:
                doc = local_report(job, motion)
                if job.use_mimo:
                    advance("evaluate")
                    review_metrics(
                        job,
                        motion.summary,
                        motion.segments,
                        self.gateway,
                        self.config.chat_model,
                        lambda: self.before_summary(job),
                    )
            else:
                evidence = (
                    motion.evidence
                    if motion
                    else (self.collector or collect)(path, self.config, skill, advance, check)
                )
                doc = evaluate(
                    job, evidence, self.gateway, lambda: self.before_call(job, evidence.mode), advance
                )
                if motion and evidence.mode == "fused":
                    doc["scorecard"] = motion.summary["scores"]
                elif motion:
                    # Qualitative mode cannot publish joint measurements or a score.
                    (self.config.media / skeleton_key).unlink(missing_ok=True)
                    skeleton_key = motion = None
            advance("validate")
            if not VALIDATOR.is_valid(doc):
                raise CoachError(502, "REPORT_INVALID", "报告未通过结构校验")
            self.succeed(job, doc, motion, skeleton_key)
            committed = True
        finally:
            if skeleton_key and not committed:
                (self.config.media / skeleton_key).unlink(missing_ok=True)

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
                self.process(job, advance, check)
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
                (r.id, field, getattr(r, field))
                for r in db.scalars(
                    select(Analysis).where(
                        Analysis.media_expires_at <= now,
                        or_(Analysis.media_key.is_not(None), Analysis.skeleton_key.is_not(None)),
                    )
                )
                for field in ("media_key", "skeleton_key")
                if getattr(r, field)
            ]
        for aid, field, key in expired:
            try:
                (self.config.media / key).unlink(missing_ok=True)
            except OSError:
                logger.warning("pending cleanup analysis_id=%s", aid)
                continue
            with self.database.write() as db:
                db.execute(
                    update(Analysis)
                    .where(Analysis.id == aid, getattr(Analysis, field) == key)
                    .values({field: None})
                )
        with self.database.write() as db:
            db.execute(
                delete(Analysis).where(
                    Analysis.deleted_at.is_not(None),
                    Analysis.media_key.is_(None),
                    Analysis.skeleton_key.is_(None),
                )
            )
            db.execute(
                delete(Principal).where(
                    Principal.kind == "guest",
                    Principal.created_at < cutoff,
                    ~Principal.id.in_(select(GuestSession.owner_id)),
                    ~Principal.id.in_(select(Analysis.owner_id)),
                )
            )
            names = {
                key
                for row in db.execute(select(Analysis.media_key, Analysis.skeleton_key))
                for key in row
                if key
            }
        # Only remove aged, server-generated private filenames with no active row.
        if self.config.media.is_dir():
            for path in self.config.media.iterdir():
                if path.name not in names and re.fullmatch(
                    r"[0-9a-f]{32}\.(mp4|mov|webm|skeleton\.mp4)(\.part)?", path.name
                ):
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
