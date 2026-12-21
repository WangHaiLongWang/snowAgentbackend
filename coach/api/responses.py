"""Public response models. Never serialize ORM rows or provider payloads directly."""

import json
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel

from coach.config import API, ROOT
from coach.domain.contracts import CheckInput, Discipline, Level, SkiType, TrainingDay

Item = TypeVar("Item")


class Page(BaseModel, Generic[Item]):
    items: list[Item]
    next_cursor: int | None


class SessionInfo(BaseModel):
    csrf_token: str
    expires_at: int


class Capabilities(BaseModel):
    text: bool
    video: bool
    local_motion: bool
    worker: bool
    pose: bool
    vision_verified: bool
    models: list[str]
    skills: dict[str, Literal["text_only", "released"]]
    max_bytes: int
    max_seconds: int
    media_hours: int
    retention_days: int


class Conversation(BaseModel):
    conversation_id: str
    analysis_id: str | None
    title: str
    updated_at: str


class Citation(BaseModel):
    report_id: str
    analysis_id: str
    finding_id: str
    frame_ids: list[str]
    times_ms: list[int]


class Message(BaseModel):
    message_id: str
    role: Literal["assistant", "user"]
    content: str
    created_at: str
    citations: list[Citation]
    seq: int


class History(Page[Message]):
    analysis_id: str | None


class Reply(BaseModel):
    conversation_id: str
    message_id: str
    response: str
    created_at: str
    citations: list[Citation]


class Feedback(CheckInput):
    check_in_id: str
    created_at: str


class PlanSummary(BaseModel):
    plan_id: str
    version: int
    ski_type: SkiType
    goals: str
    created_at: str
    needs_review: bool
    analysis_id: str | None


class Drill(BaseModel):
    drill_id: str
    name: str
    terrain: str
    dose: str
    success_criterion: str
    stop_if: str


class Comparison(BaseModel):
    comparable: bool
    previous_analysis_id: str
    previous: str
    current: str
    decision: str


class ArchivedPlan(PlanSummary):
    needs_review: Literal[True]
    previous_plan_id: str | None
    skill_level: Level | None = None
    sessions_per_week: int | None = None
    minutes_per_session: int | None = None
    check_ins: list[Feedback]


class TrainingPlan(PlanSummary):
    needs_review: Literal[False]
    previous_plan_id: str | None
    skill_level: Level | None = None
    sessions_per_week: int | None = None
    minutes_per_session: int | None = None
    days: list[TrainingDay] | None = None
    model: str | None = None
    completed_days: list[int] = []
    check_ins: list[Feedback]
    source: Literal["self_report", "report"]
    cue: str
    reason: str
    progress: str
    regress: str
    sessions: list[str]
    drill: Drill
    review: Comparison | None
    drill_version: str
    prompt_version: str


class JointSummary(BaseModel):
    count: int
    min: float | None
    max: float | None
    avg: float | None


class MotionFrame(BaseModel):
    frame_index: int
    t_ms: int
    status: Literal["valid", "partial", "missing", "blurred", "multiple"]
    quality: float
    lean: float | None
    inclination: float | None
    inclination_source: str | None
    foot_axis: float | None
    angles: dict[str, float]
    points: dict[str, list[float]]


class Turn(BaseModel):
    number: int
    run: int
    start_ms: int
    end_ms: int
    peak_ms: int
    start_frame: int
    end_frame: int
    direction: Literal["left", "right", "flex", "extend"]
    edge: Literal["unknown", "heel_estimate", "toe_estimate"]
    complete: bool
    samples: int
    peak_inclination: float
    skeleton_score: int | None
    stats: dict[str, JointSummary]


class TurnMatch(BaseModel):
    turn: int
    reference_turn: int
    similarity: int
    mean_difference: float
    joint_differences: dict[str, float]


class MotionComparison(BaseModel):
    similarity: int | None
    matches: list[TurnMatch]
    reason: str | None


class CoachAssessment(BaseModel):
    model: str
    score: int
    dimension: str
    at_ms: int
    explanation: str
    practice: str


class MotionSummary(BaseModel):
    fps: float
    duration_ms: int
    source_frames: int
    sampled_frames: int
    valid_frames: int
    full_frame_valid: int | None = None
    coverage: float
    mean_quality: float
    frame_counts: dict[str, int]
    stats: dict[str, JointSummary]
    excursion: dict[str, float | None]
    comparison: MotionComparison | None
    ai: CoachAssessment | None
    ai_status: Literal["not_requested", "unavailable", "insufficient", "ok"]


class MotionReport(BaseModel):
    analysis_id: str
    summary: MotionSummary
    segments: list[Turn]
    frames: list[MotionFrame]


class ErrorInfo(BaseModel):
    code: str
    message: str
    retryable: bool


class Analysis(BaseModel):
    analysis_id: str
    status: Literal["uploaded", "queued", "running", "succeeded", "needs_reshoot", "cancelled", "failed"]
    stage: str
    analysis_mode: Literal["coach", "motion"]
    use_mimo: bool
    progress: int
    skeleton_available: bool
    template_name: str | None
    ski_type: SkiType
    skill_level: Level
    focus: str
    discipline: Discipline
    camera_view: str
    stance: str
    created_at: str
    updated_at: str
    poll_after_ms: int | None
    error: ErrorInfo | None
    guidance: str | None
    report_id: str | None
    review: Comparison | None
    previous_analysis_id: str | None
    media_available: bool
    media_expires_at: str


def describe_contract(app):
    generate = app.openapi

    def openapi():
        if app.openapi_schema:
            return app.openapi_schema
        doc = generate()
        components = doc["components"]
        schema = json.loads(
            (ROOT / "docs/agent/report.schema.json")
            .read_text(encoding="utf-8")
            .replace("#/$defs/", "#/components/schemas/")
        )
        components["schemas"].update(schema.pop("$defs"))
        schema.pop("$schema", None)
        components["schemas"]["CoachReport"] = schema
        components["schemas"]["RequestError"] = {
            "type": "object",
            "required": ["error", "request_id"],
            "properties": {
                "error": {"$ref": "#/components/schemas/ErrorInfo"},
                "request_id": {"type": "string"},
            },
        }
        components["securitySchemes"] = {
            "Guest": {"type": "apiKey", "in": "cookie", "name": "snow_coach"},
            "CSRF": {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"},
        }
        for path, operations in doc["paths"].items():
            if not path.startswith(API):
                continue
            for method, operation in operations.items():
                error_response = {
                    "description": "Request rejected or service unavailable",
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/RequestError"}}
                    },
                }
                operation["responses"]["default"] = error_response
                if "422" in operation["responses"]:
                    operation["responses"]["422"] = error_response
                if path.endswith("/sessions/guest"):
                    operation["responses"]["200"] = operation["responses"]["201"]
                    continue
                operation["security"] = [{"Guest": [], "CSRF": []}] if method != "get" else [{"Guest": []}]
        report = doc["paths"][API + "/analyses/{aid}/report"]["get"]
        report["responses"]["200"]["content"]["application/json"]["schema"] = {
            "$ref": "#/components/schemas/CoachReport"
        }
        media = doc["paths"][API + "/analyses/{aid}/media"]["get"]
        for code in ("200", "206"):
            media["responses"][code] = {
                "description": "Private media",
                "content": {
                    mime: {"schema": {"type": "string", "format": "binary"}}
                    for mime in ("video/mp4", "video/quicktime", "video/webm")
                },
            }
        skeleton = doc["paths"][API + "/analyses/{aid}/skeleton-video"]["get"]
        for code in ("200", "206"):
            skeleton["responses"][code] = {
                "description": "Private skeletal overlay",
                "content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}},
            }
        return doc

    app.openapi = openapi
