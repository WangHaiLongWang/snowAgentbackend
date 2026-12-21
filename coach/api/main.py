"""Same-origin HTTP interface. No inference or model loading on the event loop."""

import logging
import time
from typing import Annotated

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from coach.api import responses as out
from coach.config import API, COOKIE, DAY, REQUEST_LIMIT, settings
from coach.domain.contracts import (
    ChatInput,
    CheckInput,
    CoachError,
    Discipline,
    NewConversation,
    PlanInput,
    RetryMotionInput,
    SkiType,
    TemplateInput,
    UploadInput,
    invalid,
)
from coach.services.common import uid
from coach.services.identity import authorize, open_guest, verify_origin
from coach.services.runtime import Coach
from coach.storage.database import Database

logger = logging.getLogger("coach.api")
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]
Cursor = Annotated[int, Query(ge=0, le=100000)]
Limit = Annotated[int, Query(ge=1, le=100)]


def error_response(request, err):
    headers = {"Retry-After": str(err.retry_after)} if err.retry_after else {}
    return JSONResponse(
        {"error": err.payload(), "request_id": request.state.request_id},
        status_code=err.status,
        headers=headers,
    )


def owner_id(request: Request):
    return request.state.owner


Owner = Annotated[str, Depends(owner_id)]


def create_app(database=None, gateway=None):
    coach = Coach(database or Database(settings()), gateway)
    config = coach.config
    app = FastAPI(
        title="SnowAgent Coach",
        version="2.0.0",
        docs_url=None if config.production else "/docs",
        redoc_url=None if config.production else "/redoc",
    )
    app.state.coach = coach

    @app.exception_handler(CoachError)
    async def coach_error(request, exc):
        return error_response(request, exc)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request, exc):
        return error_response(request, invalid("输入不符合要求，请检查必填项和请求标识"))

    @app.exception_handler(StarletteHTTPException)
    async def invalid_request(request, exc):
        return error_response(
            request, CoachError(exc.status_code, "HTTP_ERROR", "请求格式、路径或方法不正确")
        )

    @app.middleware("http")
    async def guard(request: Request, call_next):
        request.state.request_id = uid()
        start = time.monotonic()
        path, headers = request.url.path, request.headers
        try:
            if path.startswith(API):
                write = request.method not in {"GET", "HEAD"}
                if write:
                    length = headers.get("content-length", "0")
                    upload = path == API + "/analyses" and request.method == "POST"
                    if upload and "content-length" not in headers:
                        raise CoachError(411, "LENGTH_REQUIRED", "请提供文件长度")
                    if (
                        headers.get("transfer-encoding")
                        or not length.isdecimal()
                        or len(length) > 10
                        or int(length) > (REQUEST_LIMIT if upload else 32 * 1024)
                    ):
                        raise CoachError(413, "TOO_LARGE", "请求过大，请缩小后重试")
                if path == API + "/sessions/guest" and request.method == "POST":
                    verify_origin(config, headers.get("origin"), headers.get("sec-fetch-site"))
                else:
                    request.state.owner = await run_in_threadpool(
                        authorize,
                        coach.db,
                        request.cookies.get(COOKIE),
                        write,
                        headers.get("origin"),
                        headers.get("sec-fetch-site"),
                        headers.get("x-csrf-token"),
                    )
            result = await call_next(request)
        except CoachError as exc:
            result = error_response(request, exc)
        except Exception as exc:  # noqa: BLE001 - boundary must never expose a provider payload
            logger.error("request_id=%s exception=%s", request.state.request_id, type(exc).__name__)
            result = error_response(request, CoachError(500, "INTERNAL_ERROR", "服务暂时无法完成请求"))
        result.headers["X-Request-ID"] = request.state.request_id
        result.headers["Cache-Control"] = "private, no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        logger.info(
            "request_id=%s status=%s elapsed_ms=%d",
            request.state.request_id,
            result.status_code,
            int((time.monotonic() - start) * 1000),
        )
        return result

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        if not coach.db.ready():
            raise CoachError(503, "MIGRATION_REQUIRED", "请先执行 Agent 数据库迁移")
        return {"database": True, "worker": coach.worker_live(), "text": config.text_ready}

    @app.post(
        API + "/sessions/guest",
        status_code=201,
        responses={200: {"description": "Reused session"}},
        response_model=out.SessionInfo,
    )
    def guest(request: Request, response: Response):
        visitor, new = open_guest(
            coach.db, request.cookies.get(COOKIE), request.client.host if request.client else "local"
        )
        if new:
            response.set_cookie(
                COOKIE,
                visitor.token,
                httponly=True,
                secure=config.production,
                samesite="strict",
                max_age=config.session_days * DAY,
                path="/api/agent",
            )
        else:
            response.status_code = 200
        return {"csrf_token": visitor.csrf, "expires_at": int(visitor.expires)}

    @app.get(API + "/capabilities", response_model=out.Capabilities)
    def capabilities():
        return coach.capabilities()

    @app.post(API + "/conversations", status_code=201, response_model=out.Conversation)
    def create_conversation(owner: Owner, body: NewConversation):
        return coach.chat.create(owner, body.analysis_id)

    @app.get(API + "/conversations", response_model=out.Page[out.Conversation])
    def conversations(owner: Owner, cursor: Cursor = 0, limit: Limit = 20):
        return coach.chat.list(owner, cursor, limit)

    @app.get(API + "/conversations/{cid}/messages", response_model=out.History)
    def history(owner: Owner, cid: str, cursor: Cursor = 0, limit: Limit = 60):
        return coach.chat.history(owner, cid, cursor, limit)

    @app.post(API + "/conversations/{cid}/messages", response_model=out.Reply)
    def send(owner: Owner, cid: str, body: ChatInput, key: Key):
        return coach.chat.send(owner, cid, body, key)

    @app.delete(API + "/conversations/{cid}/messages", status_code=204)
    def clear(owner: Owner, cid: str):
        coach.chat.clear(owner, cid)

    @app.post(API + "/plans", status_code=201, response_model=out.TrainingPlan | out.ArchivedPlan)
    def create_plan(owner: Owner, body: PlanInput, key: Key):
        return coach.plans.create(owner, body, key)

    @app.get(API + "/plans", response_model=out.Page[out.PlanSummary])
    def plans(owner: Owner, cursor: Cursor = 0, limit: Limit = 20, ski_type: SkiType | None = None):
        return coach.plans.list(owner, cursor, limit, ski_type)

    @app.get(API + "/plans/{pid}", response_model=out.TrainingPlan | out.ArchivedPlan)
    def plan(owner: Owner, pid: str):
        return coach.plans.get(owner, pid)

    @app.post(API + "/plans/{pid}/check-ins", status_code=201, response_model=out.Feedback)
    def check_in(owner: Owner, pid: str, body: CheckInput, key: Key):
        return coach.plans.check_in(owner, pid, body, key)

    @app.post(API + "/analyses", status_code=202, response_model=out.Analysis)
    def upload(
        owner: Owner,
        key: Key,
        video: Annotated[UploadFile, File()],
        ski_type: Annotated[SkiType, Form()],
        skill_level: Annotated[str, Form()],
        focus: Annotated[str, Form()],
        camera_view: Annotated[str, Form()],
        allow_cloud_frames: Annotated[bool, Form()] = False,
        analysis_mode: Annotated[str, Form()] = "coach",
        allow_local_analysis: Annotated[bool, Form()] = False,
        use_mimo: Annotated[bool, Form()] = False,
        stance: Annotated[str, Form()] = "unknown",
        discipline: Annotated[Discipline, Form()] = "turns",
        previous_analysis_id: Annotated[str | None, Form()] = None,
    ):
        try:
            args = UploadInput(
                ski_type=ski_type,
                skill_level=skill_level,
                focus=focus,
                camera_view=camera_view,
                allow_cloud_frames=allow_cloud_frames,
                analysis_mode=analysis_mode,
                allow_local_analysis=allow_local_analysis,
                use_mimo=use_mimo,
                stance=stance,
                discipline=discipline,
                previous_analysis_id=previous_analysis_id,
            )
        except ValidationError:
            raise invalid() from None
        return coach.analyses.upload(owner, video.file, video.filename, args, key)

    @app.get(API + "/analyses", response_model=out.Page[out.Analysis])
    def analyses(
        owner: Owner,
        cursor: Cursor = 0,
        limit: Limit = 20,
        ski_type: SkiType | None = None,
        templates_only: bool = False,
    ):
        return coach.analyses.list(owner, cursor, limit, ski_type, templates_only)

    @app.get(API + "/analyses/{aid}", response_model=out.Analysis)
    def status(owner: Owner, aid: str):
        return coach.analyses.get(owner, aid)

    @app.get(API + "/analyses/{aid}/report")
    def report(owner: Owner, aid: str):
        return coach.analyses.report(owner, aid)

    @app.post(API + "/analyses/{aid}/retry-motion", status_code=202, response_model=out.Analysis)
    def retry_motion(owner: Owner, aid: str, body: RetryMotionInput, key: Key):
        return coach.analyses.retry_motion(owner, aid, body, key)

    @app.get(API + "/analyses/{aid}/media")
    def media(owner: Owner, aid: str):
        path = coach.analyses.media(owner, aid)
        return FileResponse(
            path,
            media_type={".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}[path.suffix],
        )

    @app.get(API + "/analyses/{aid}/motion", response_model=out.MotionReport)
    def motion(owner: Owner, aid: str):
        return coach.analyses.motion(owner, aid)

    @app.put(API + "/analyses/{aid}/template", response_model=out.Analysis)
    def update_template(owner: Owner, aid: str, body: TemplateInput):
        return coach.analyses.template(owner, aid, body.name)

    @app.get(API + "/analyses/{aid}/skeleton-video")
    def skeleton(owner: Owner, aid: str):
        return FileResponse(coach.analyses.media(owner, aid, skeleton=True), media_type="video/mp4")

    @app.delete(API + "/analyses/{aid}", status_code=202)
    def remove(owner: Owner, aid: str):
        coach.analyses.remove(owner, aid)
        return {"status": "cancelled"}

    out.describe_contract(app)
    return app


app = create_app()
