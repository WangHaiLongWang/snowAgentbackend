"""Legacy Flask adapter. Only the transport and response shapes differ from v2."""

from flask import Blueprint, current_app, g, jsonify, request
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException

from coach.config import COOKIE, DAY, REQUEST_LIMIT, settings
from coach.domain.contracts import (
    LEVELS,
    SKIS,
    ChatInput,
    CoachError,
    PlanInput,
    UploadInput,
    invalid,
)
from coach.services.common import check_model, uid
from coach.services.identity import authorize, open_guest, verify_origin
from coach.services.plans import plan_text
from coach.services.runtime import Coach
from coach.storage.database import Database

bp = Blueprint("agent", __name__, url_prefix="/api/agent")


@bp.record_once
def configure(state):
    state.app.extensions["coach"] = Coach(Database(settings()))
    if not state.app.config.get("MAX_CONTENT_LENGTH"):
        state.app.config["MAX_CONTENT_LENGTH"] = REQUEST_LIMIT


@bp.before_request
def access():
    g.request_id = uid()
    g.coach = current_app.extensions["coach"]
    origin, site = request.headers.get("Origin"), request.headers.get("Sec-Fetch-Site")
    if request.endpoint == "agent.guest":
        verify_origin(g.coach.config, origin, site)
        return
    g.owner = authorize(
        g.coach.db,
        request.cookies.get(COOKIE),
        request.method not in ("GET", "HEAD"),
        origin,
        site,
        request.headers.get("X-CSRF-Token"),
    )
    g.key = request.headers.get("Idempotency-Key") or uid()


@bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Request-ID"] = g.request_id
    return response


@bp.errorhandler(Exception)
def handle_error(err):
    if isinstance(err, CoachError):
        return jsonify(error=err.message, error_code=err.code, retryable=err.retryable), err.status
    if isinstance(err, ValidationError):
        return jsonify(error="请检查必填字段及输入格式"), 422
    if isinstance(err, HTTPException):
        return jsonify(error="无法读取请求内容"), err.code
    current_app.logger.error("request_id=%s exception=%s", g.request_id, type(err).__name__)
    return jsonify(error="教练暂时无法完成请求"), 500


@bp.post("/sessions/guest")
def guest():
    visitor, new = open_guest(g.coach.db, request.cookies.get(COOKIE), request.remote_addr or "local")
    response = jsonify(csrf_token=visitor.csrf, expires_at=int(visitor.expires))
    if new:
        response.set_cookie(
            COOKIE,
            visitor.token,
            httponly=True,
            secure=g.coach.config.production,
            samesite="Strict",
            max_age=g.coach.config.session_days * DAY,
            path="/api/agent",
        )
    return response, 201 if new else 200


def parse():
    data = request.get_json() if request.get_data() else {}
    if not isinstance(data, dict):
        raise invalid()
    check_model(g.coach.config, data.get("llm_provider", "openai"), data.get("llm_model"))
    return data


def skill(fields):
    ski, level = fields.get("ski_type", "双板"), fields.get("skill_level", "中级")
    if not isinstance(ski, str) or not isinstance(level, str):
        raise invalid()
    return {"ski_type": SKIS.get(ski, ski), "skill_level": LEVELS.get(level, level)}


def default_id():
    return g.coach.chat.create(g.owner, legacy=True)["conversation_id"]


@bp.post("/video/upload")
def upload_video():
    if "video" not in request.files:
        raise invalid("请选择视频")
    video = request.files["video"]
    args = UploadInput(
        **skill(request.form),
        focus=request.form.get("focus", "连续转弯"),
        camera_view=request.form.get("camera_view", "unknown"),
        allow_cloud_frames=request.form.get("allow_cloud_frames", False),
        analysis_mode=request.form.get("analysis_mode", "coach"),
        allow_local_analysis=request.form.get("allow_local_analysis", False),
        use_mimo=request.form.get("use_mimo", False),
        stance=request.form.get("stance", "unknown"),
        discipline=request.form.get("discipline", "turns"),
    )
    job = g.coach.analyses.upload(g.owner, video.stream, video.filename, args, g.key, legacy=True)
    return jsonify(task_id=job["analysis_id"], message="已上传", status=legacy_status(job)["status"])


def legacy_status(job):
    status = {
        "uploaded": "uploaded",
        "queued": "processing",
        "running": "processing",
        "succeeded": "completed",
    }.get(job["status"], "error")
    text = job["guidance"] or (job["error"] or {}).get("message") or job["stage"]
    return {"task_id": job["analysis_id"], "status": status, "message": text, "progress": job["progress"]}


@bp.post("/analysis/process/<task_id>")
def process_video(task_id):
    parse()
    return jsonify(legacy_status(g.coach.analyses.start(g.owner, task_id)))


@bp.get("/video/status/<task_id>")
def get_video_status(task_id):
    return jsonify(legacy_status(g.coach.analyses.get(g.owner, task_id)))


@bp.get("/analysis/result/<task_id>")
def get_analysis_result(task_id):
    data = legacy_status(g.coach.analyses.get(g.owner, task_id))
    if data["status"] == "completed":
        doc = g.coach.analyses.report(g.owner, task_id)
        data["evaluation"] = {
            "technical_evaluation": "\n".join(f["observation"] for f in doc["findings"]),
            "improvement_suggestions": "\n".join(f["cue"] for f in doc["findings"]),
            "learning_plan": doc["next_skill"],
            "safety_tips": doc["safety"],
            "overall_rating": doc.get("scorecard", {}).get("total"),
        }
    return jsonify(data)


@bp.post("/chat/message")
def send_chat_message():
    data = parse()
    body = ChatInput(message=data.get("message", ""), model=data.get("llm_model"))
    return jsonify(g.coach.chat.send(g.owner, default_id(), body, g.key))


@bp.get("/chat/history/<user_id>")
def get_chat_history(user_id):
    return jsonify(history=g.coach.chat.history(g.owner, default_id(), limit=200)["items"])


@bp.post("/chat/clear/<user_id>")
def clear_chat_history(user_id):
    g.coach.chat.clear(g.owner, default_id())
    return jsonify(message="聊天历史已清空")


@bp.post("/plan/generate")
def generate_plan():
    data = parse()
    args = PlanInput(
        ski_type=skill(data)["ski_type"] if "ski_type" in data else None,
        skill_level=skill(data)["skill_level"] if "skill_level" in data else None,
        goals=data.get("goals", ""),
        analysis_id=data.get("analysis_id"),
    )
    doc = g.coach.plans.create(g.owner, args, g.key)
    return jsonify(plan=plan_text(doc), plan_id=doc["plan_id"])
