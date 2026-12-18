"""Public response models. Never serialize ORM rows or provider payloads directly."""

import json
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel

from coach.config import API, ROOT
from coach.domain.contracts import CheckInput, Level, SkiType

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
    skill_level: Level
    sessions_per_week: int
    minutes_per_session: int
    check_ins: list[Feedback]


class TrainingPlan(PlanSummary):
    needs_review: Literal[False]
    previous_plan_id: str | None
    skill_level: Level
    sessions_per_week: int
    minutes_per_session: int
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


class ErrorInfo(BaseModel):
    code: str
    message: str
    retryable: bool


class Analysis(BaseModel):
    analysis_id: str
    status: Literal["uploaded", "queued", "running", "succeeded", "needs_reshoot", "cancelled", "failed"]
    stage: str
    ski_type: SkiType
    skill_level: Level
    focus: str
    discipline: str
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
                    for mime in ("video/mp4", "video/quicktime")
                },
            }
        return doc

    app.openapi = openapi
