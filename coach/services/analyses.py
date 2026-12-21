"""Original media lifecycle, authorization and stable analysis resource IDs."""

import hashlib
import json
import os
import re
import time
import zlib
from pathlib import Path

from sqlalchemy import delete, select, update

from coach.config import MAX_UPLOAD
from coach.domain.contracts import CoachError, UploadInput, conflict, invalid
from coach.models.gateway import unavailable
from coach.services.chat import clear_messages
from coach.services.common import (
    commit_key,
    owned,
    page,
    report_for,
    reserve,
    take_quota,
    timestamp,
    uid,
)
from coach.storage.tables import (
    Analysis,
    CheckIn,
    Conversation,
    MotionTrack,
    Plan,
    Report,
)

ACTIVE = ("queued", "running", "uploaded")


def allowed(config, args):
    if args.analysis_mode == "motion":
        if not args.allow_local_analysis:
            raise CoachError(403, "CONSENT_REQUIRED", "请先确认有权处理此视频")
        if not config.local_motion_enabled or not config.pose_ready:
            raise CoachError(503, "POSE_UNAVAILABLE", "本地骨架分析暂不可用")
        if args.use_mimo and not config.text_ready:
            raise unavailable()
        return
    if not args.allow_cloud_frames:
        raise CoachError(403, "CONSENT_REQUIRED", "请先确认有权上传并授权处理必要的关键帧")
    skill = f"{args.ski_type}:{args.discipline}"
    if (
        args.skill_level == "expert"
        or skill not in config.available_skills()
        or re.search("空翻|公园|跳台|道具|平花|刻平|park|jump|freestyle", args.focus, flags=re.IGNORECASE)
    ):
        raise unavailable(True)


def copy_upload(config, stream, filename):
    suffix = Path(filename or "").suffix.lower()
    if suffix not in (".mp4", ".mov", ".webm"):
        raise CoachError(415, "UNSUPPORTED_FILE", "支持 MP4、MOV 或 WebM 文件")
    config.media.mkdir(parents=True, exist_ok=True, mode=0o700)
    storage_key = uid() + suffix
    temp = config.media / (storage_key + ".part")
    size, sha = 0, hashlib.sha256()
    try:
        with temp.open("xb") as dest:
            while chunk := stream.read(256 * 1024):
                if not size:
                    valid_header = (
                        chunk.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in chunk[:256]
                        if suffix == ".webm"
                        else len(chunk) >= 12 and chunk[4:8] == b"ftyp"
                    )
                    if not valid_header:
                        raise CoachError(415, "UNSUPPORTED_FILE", "文件头与所选视频格式不符")
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise CoachError(413, "TOO_LARGE", "视频请控制在 50 MiB 以内")
                sha.update(chunk)
                dest.write(chunk)
            if not size:
                raise invalid("没有收到视频内容")
            dest.flush()
            os.fsync(dest.fileno())
        temp.replace(config.media / storage_key)
    finally:
        temp.unlink(missing_ok=True)
    return storage_key, sha.hexdigest()


def view(config, a, report=None):
    active = a.status in ACTIVE
    return {
        "analysis_id": a.id,
        "analysis_mode": a.analysis_mode,
        "use_mimo": a.use_mimo,
        "template_name": a.template_name,
        "progress": 100 if a.status == "succeeded" else a.progress or 0,
        "skeleton_available": bool(
            a.skeleton_key
            and a.media_expires_at > time.time()
            and (config.media / a.skeleton_key).is_file()
        ),
        "status": a.status,
        "stage": a.stage,
        "ski_type": a.ski_type,
        "skill_level": a.skill_level,
        "discipline": a.discipline,
        "focus": a.focus,
        "camera_view": a.camera_view,
        "stance": a.stance,
        "created_at": timestamp(a.created_at),
        "updated_at": timestamp(a.updated_at),
        "poll_after_ms": 2500 if active else None,
        "error": a.error,
        "guidance": a.guidance,
        "previous_analysis_id": a.previous_analysis_id,
        "report_id": report.id if report else None,
        "review": report.review if report else None,
        "media_available": bool(
            a.media_key and a.media_expires_at > time.time() and (config.media / a.media_key).is_file()
        ),
        "media_expires_at": timestamp(a.media_expires_at),
    }


def revoke(db, a, now):
    """Fence old leases before deleting evidence and dependent context."""
    owner, aid = a.owner_id, a.id
    a.deleted_at, a.status, a.updated_at = now, "cancelled", now
    a.media_expires_at, a.lease_token, a.lease_until = now, None, 0
    a.focus, a.error, a.guidance = "", None, None
    a.template_name = None
    db.execute(delete(MotionTrack).where(MotionTrack.owner_id == owner, MotionTrack.analysis_id == aid))
    db.execute(delete(Report).where(Report.owner_id == owner, Report.analysis_id == aid))
    for c in db.scalars(
        select(Conversation).where(Conversation.owner_id == owner, Conversation.analysis_id == aid)
    ):
        clear_messages(db, c)
        c.analysis_id = None
    children = list(
        db.scalars(select(Analysis).where(Analysis.owner_id == owner, Analysis.previous_analysis_id == aid))
    )
    for child in children:
        child.previous_analysis_id = None
        track = db.get(MotionTrack, child.id)
        if track:
            track.summary = {**track.summary, "comparison": None}
        db.execute(update(Report).where(Report.analysis_id == child.id).values(review=None))
    for plan in db.scalars(select(Plan).where(Plan.owner_id == owner)):
        if (
            plan.analysis_id == aid
            or (plan.document.get("review") or {}).get("previous_analysis_id") == aid
        ):
            plan.needs_review, plan.analysis_id = True, None
            plan.document = {
                k: plan.document[k]
                for k in ("ski_type", "skill_level", "goals", "sessions_per_week", "minutes_per_session")
                if k in plan.document
            }
    db.execute(
        update(CheckIn)
        .where(CheckIn.owner_id == owner, CheckIn.analysis_id == aid)
        .values(analysis_id=None)
    )


class AnalysisService:
    def __init__(self, database):
        self.database = database
        self.config = database.config

    def retry_motion(self, owner, aid, body, key):
        """Retry a retained, locally authorised clip without inheriting cloud options."""
        with self.database.session() as db:
            prior = owned(db, Analysis, owner, aid)
            if prior.analysis_mode != "motion" or prior.status != "needs_reshoot":
                raise conflict("仅可重试未能生成报告的本地骨架分析")
            args = UploadInput(
                analysis_mode="motion",
                allow_local_analysis=body.allow_local_analysis,
                ski_type=prior.ski_type,
                skill_level=prior.skill_level,
                discipline=prior.discipline,
                focus=prior.focus,
                stance=prior.stance,
                camera_view=prior.camera_view,
                previous_analysis_id=prior.previous_analysis_id,
            )
        path = self.media(owner, aid)
        try:
            source = path.open("rb")
        except FileNotFoundError:
            raise CoachError(410, "MEDIA_EXPIRED", "原片已过期，请重新上传") from None
        with source:
            return self.upload(owner, source, path.name, args, key, retry_of=aid)

    def upload(self, owner, stream, filename, args, key, legacy=False, *, retry_of=None):
        allowed(self.config, args)
        media_key, sha = copy_upload(self.config, stream, filename)
        keep = False
        try:
            with self.database.write() as db:
                fingerprint = {"args": args.model_dump(), "sha256": sha}
                if retry_of:
                    fingerprint["retry_of"] = retry_of
                entry = reserve(
                    db,
                    owner,
                    "upload" if legacy else "analysis",
                    key,
                    fingerprint,
                )
                if entry.resource_id:
                    return view(self.config, owned(db, Analysis, owner, entry.resource_id))
                count = db.scalars(
                    select(Analysis.id)
                    .where(Analysis.owner_id == owner, Analysis.status.in_(ACTIVE))
                    .limit(3)
                ).all()
                if len(count) >= 3:
                    raise CoachError(429, "TOO_MANY_VIDEOS", "请等待正在处理的视频完成")
                take_quota(db, "uploads:" + owner, 12, 3600)
                if args.previous_analysis_id:
                    report_for(db, owner, args.previous_analysis_id)
                now = time.time()
                expiry = now + self.config.media_hours * 3600
                if retry_of:
                    # Recheck ownership after copying. The source can expire or be
                    # revoked during I/O. Each job owns its own file, with no TTL extension.
                    prior = owned(db, Analysis, owner, retry_of, True)
                    if prior.media_key != filename or prior.media_expires_at <= now:
                        raise CoachError(410, "MEDIA_EXPIRED", "原片已过期，请重新上传")
                    expiry = min(expiry, prior.media_expires_at)
                a = Analysis(
                    id=uid(),
                    owner_id=owner,
                    created_at=now,
                    updated_at=now,
                    next_run_at=now,
                    media_key=media_key,
                    media_expires_at=expiry,
                    consent_at=now,
                    consent_version=("motion-summary-v1" if args.use_mimo else "motion-local-v1")
                    if args.analysis_mode == "motion"
                    else "frames-v1",
                    status="uploaded" if legacy else "queued",
                    stage="upload" if legacy else "queue",
                    **args.model_dump(exclude={"allow_cloud_frames", "allow_local_analysis"}),
                )
                db.add(a)
                commit_key(entry, a.id)
                result = view(self.config, a)
            keep = True
            return result
        finally:
            if not keep:
                (self.config.media / media_key).unlink(missing_ok=True)

    def start(self, owner, aid):
        with self.database.write() as db:
            a = owned(db, Analysis, owner, aid, True)
            if a.status == "uploaded":
                if a.analysis_mode == "motion":
                    if not self.config.local_motion_enabled or not self.config.pose_ready:
                        raise CoachError(503, "POSE_UNAVAILABLE", "本地骨架分析暂不可用")
                elif f"{a.ski_type}:{a.discipline}" not in self.config.available_skills():
                    raise unavailable(True)
                if a.media_expires_at <= time.time():
                    raise conflict("视频已过期，请重新上传")
                a.updated_at, a.status, a.stage = time.time(), "queued", "queue"
            return view(self.config, a)

    def list(self, owner, cursor=0, limit=20, ski_type=None, templates_only=False):
        with self.database.session() as db:
            query = select(Analysis).where(Analysis.owner_id == owner, Analysis.deleted_at.is_(None))
            if ski_type:
                query = query.where(Analysis.ski_type == ski_type)
            if templates_only:
                query = query.where(Analysis.template_name.is_not(None))
            rows, nxt = page(db, query, Analysis, cursor, limit)
            return {"items": [view(self.config, a) for a in rows], "next_cursor": nxt}

    def get(self, owner, aid):
        with self.database.session() as db:
            a = owned(db, Analysis, owner, aid)
            report = report_for(db, owner, aid) if a.status == "succeeded" else None
            return view(self.config, a, report)

    def report(self, owner, aid):
        with self.database.session() as db:
            return report_for(db, owner, aid).document

    def template(self, owner, aid, name):
        with self.database.write() as db:
            job = owned(db, Analysis, owner, aid, True)
            if name:
                doc = report_for(db, owner, aid).document
                if doc.get("scorecard", {}).get("total") is None:
                    raise conflict("当前片段证据不足，无法作为对照模板")
                if job.camera_view == "unknown" or (
                    job.ski_type == "snowboard" and job.stance == "unknown"
                ):
                    raise conflict("请用明确机位和站姿的片段建立模板")
                track = db.get(MotionTrack, aid)
                if not track or not any(s["complete"] for s in track.segments):
                    raise conflict("至少需要一个完整弯段作为参照")
            job.template_name = name
            return view(
                self.config, job, db.scalar(select(Report).filter_by(analysis_id=aid, owner_id=owner))
            )

    def motion(self, owner, aid):
        with self.database.session() as db:
            report_for(db, owner, aid)
            track = db.scalar(select(MotionTrack).filter_by(owner_id=owner, analysis_id=aid))
            if not track:
                raise CoachError(404, "NO_MOTION", "当前报告没有骨架轨迹")
            return {
                "analysis_id": aid,
                "summary": track.summary,
                "segments": track.segments,
                "frames": json.loads(zlib.decompress(track.frames)),
            }

    def media(self, owner, aid, *, skeleton=False):
        with self.database.session() as db:
            a = owned(db, Analysis, owner, aid)
            key = a.skeleton_key if skeleton else a.media_key
            if key and a.media_expires_at > time.time():
                path = self.config.media / key
                if path.is_file():
                    return path
            raise CoachError(410, "MEDIA_EXPIRED", "原片已过期，仍可阅读已生成的报告")

    def remove(self, owner, aid):
        with self.database.write() as db:
            revoke(db, owned(db, Analysis, owner, aid, True), time.time())
