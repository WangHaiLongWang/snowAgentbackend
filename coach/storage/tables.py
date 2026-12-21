"""Persistence schema. All times are UTC epoch seconds."""

from typing import ClassVar

from sqlalchemy import JSON, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict] = {dict: JSON, list: JSON}


class Owned:
    owner_id: Mapped[str] = mapped_column(ForeignKey("principals.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[float]


class Principal(Base):
    __tablename__ = "principals"
    id: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(default="guest")
    created_at: Mapped[float]


class GuestSession(Owned, Base):
    __tablename__ = "sessions"
    digest: Mapped[str] = mapped_column(primary_key=True)
    expires_at: Mapped[float] = mapped_column(index=True)
    revoked_at: Mapped[float | None]


class Conversation(Owned, Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(primary_key=True)
    analysis_id: Mapped[str | None] = mapped_column(index=True)
    title: Mapped[str] = mapped_column(default="")
    version: Mapped[int] = mapped_column(default=0)
    last_seq: Mapped[int] = mapped_column(default=0)
    pending_turn: Mapped[str | None]
    pending_until: Mapped[float] = mapped_column(default=0)
    updated_at: Mapped[float]
    legacy: Mapped[str | None]
    __table_args__ = (UniqueConstraint("owner_id", "legacy"),)


class Message(Owned, Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    seq: Mapped[int]
    turn_id: Mapped[str]
    role: Mapped[str]
    content: Mapped[str]
    citations: Mapped[list] = mapped_column(default=list)
    analysis_id: Mapped[str | None] = mapped_column(index=True)
    __table_args__ = (
        UniqueConstraint("conversation_id", "seq"),
        UniqueConstraint("conversation_id", "turn_id", "role"),
    )


class Analysis(Owned, Base):
    __tablename__ = "analyses"
    id: Mapped[str] = mapped_column(primary_key=True)
    media_key: Mapped[str | None] = mapped_column(unique=True)
    media_expires_at: Mapped[float]
    consent_at: Mapped[float]
    consent_version: Mapped[str]
    analysis_mode: Mapped[str] = mapped_column(default="coach", server_default="coach")
    use_mimo: Mapped[bool] = mapped_column(default=False, server_default="0")
    progress: Mapped[int] = mapped_column(default=0, server_default="0")
    skeleton_key: Mapped[str | None]
    template_name: Mapped[str | None] = mapped_column(String(80))
    ski_type: Mapped[str]
    skill_level: Mapped[str]
    focus: Mapped[str]
    discipline: Mapped[str]
    camera_view: Mapped[str]
    stance: Mapped[str]
    previous_analysis_id: Mapped[str | None]
    status: Mapped[str]
    stage: Mapped[str]
    attempts: Mapped[int] = mapped_column(default=0)
    lease_token: Mapped[str | None]
    lease_until: Mapped[float] = mapped_column(default=0)
    next_run_at: Mapped[float]
    updated_at: Mapped[float]
    deleted_at: Mapped[float | None]
    error: Mapped[dict | None]
    guidance: Mapped[str | None]
    __table_args__ = (
        Index("ix_analysis_ready", "status", "next_run_at"),
        Index("ix_analysis_history", "owner_id", "created_at"),
    )


class MotionTrack(Owned, Base):
    __tablename__ = "motion_tracks"
    analysis_id: Mapped[str] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"), primary_key=True
    )
    summary: Mapped[dict]
    segments: Mapped[list]
    frames: Mapped[bytes] = mapped_column(deferred=True)


class Report(Owned, Base):
    __tablename__ = "reports"
    id: Mapped[str] = mapped_column(primary_key=True)
    analysis_id: Mapped[str] = mapped_column(ForeignKey("analyses.id", ondelete="CASCADE"), unique=True)
    document: Mapped[dict]
    versions: Mapped[dict]
    summary: Mapped[str]
    review: Mapped[dict | None]


class Profile(Owned, Base):
    __tablename__ = "profiles"
    id: Mapped[str] = mapped_column(primary_key=True)
    ski_type: Mapped[str]
    level: Mapped[str]
    goals: Mapped[str]
    updated_at: Mapped[float]
    __table_args__ = (UniqueConstraint("owner_id", "ski_type"),)


class Plan(Owned, Base):
    __tablename__ = "plans"
    id: Mapped[str] = mapped_column(primary_key=True)
    ski_type: Mapped[str]
    analysis_id: Mapped[str | None] = mapped_column(index=True)
    previous_plan_id: Mapped[str | None]
    version: Mapped[int]
    document: Mapped[dict]
    needs_review: Mapped[bool] = mapped_column(default=False)


class CheckIn(Owned, Base):
    __tablename__ = "check_ins"
    id: Mapped[str] = mapped_column(primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("plans.id", ondelete="CASCADE"), index=True)
    drill_id: Mapped[str]
    attempts: Mapped[int]
    successes: Mapped[int]
    notes: Mapped[str]
    analysis_id: Mapped[str | None]


class RequestKey(Owned, Base):
    __tablename__ = "request_keys"
    id: Mapped[str] = mapped_column(primary_key=True)
    operation: Mapped[str]
    key: Mapped[str] = mapped_column(String(128))
    digest: Mapped[str]
    resource_id: Mapped[str | None]
    expires_at: Mapped[float] = mapped_column(index=True)
    __table_args__ = (UniqueConstraint("owner_id", "operation", "key"),)


class Quota(Base):
    __tablename__ = "quotas"
    id: Mapped[str] = mapped_column(primary_key=True)
    count: Mapped[int]
    expires_at: Mapped[float] = mapped_column(index=True)


class Heartbeat(Base):
    __tablename__ = "heartbeats"
    id: Mapped[str] = mapped_column(primary_key=True)
    updated_at: Mapped[float]
