import re
import time

from pydantic import Field, ValidationError
from sqlalchemy import delete, select

from coach.config import DAY, ROOT
from coach.domain.contracts import (
    CoachError,
    Contract,
    DayLesson,
    Identifier,
    SkiType,
    TrainingDay,
    conflict,
    invalid,
)
from coach.domain.drills import CATALOG, DRILL_VERSION, GROUND, eligible, pick
from coach.domain.guidance import verify_guidance
from coach.models.gateway import parse_object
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
from coach.storage.tables import CheckIn, Plan, Profile, RequestKey

DAY_PROMPT = (ROOT / "coach" / "prompts" / "training-days.zh-CN.v2.md").read_text(encoding="utf-8")
DAY_PROMPT_VERSION = "training-days-v2"


class RouteDraft(Contract):
    ski_type: SkiType
    drill_id: Identifier
    reason: str = Field(min_length=5, max_length=360)
    days: list[DayLesson] = Field(min_length=1, max_length=7)
    progress: str = Field(min_length=4, max_length=300)


def plan_model(config):
    model = next((m for m in config.models if m.lower().startswith("mimo-")), None)
    if not model or not config.text_ready:
        raise CoachError(503, "PLAN_MODEL_UNAVAILABLE", "MiMo 暂不可用，请检查模型配置后重试")
    return model


def options_for(board, level, goal, report):
    # The catalogue identifies the intended skill, never the learner's level.
    if re.search(
        r"公园|跳台|道具|空翻|跳跃|腾空|高难平花|栏杆|大跳|受伤|疼痛|带伤|park|kicker|rail|backflip",
        goal,
        re.IGNORECASE,
    ):
        return [GROUND]
    boards = (board,) if board else ("ski", "snowboard")
    choices = []
    for b in boards:
        choices.extend(eligible(b, level, goal) if level else [drill for _, drill in CATALOG[b]])
    if report:
        main = report.document["findings"][0]["drill"]["drill_id"]
        if main == "ground_01":
            return [GROUND]
        return [pick(choices, main)]
    return choices


def day_text(day):
    return "\n".join(
        [
            f"第 {day['day']} 天 · {day['title']}",
            "必备能力　" + day["prerequisite"],
            "开始前自测　" + day["readiness_test"],
            "未满足请勿尝试　" + day["warning"],
            "场地　" + day["terrain"],
            *(f"{i}. {step}" for i, step in enumerate(day["steps"], 1)),
            "达标验证　" + day["success_criterion"],
            "未通过　" + day["regress"],
            "立即停止　" + day["stop_if"],
        ]
    )


def build_route(raw, board, options, report):
    draft = RouteDraft.model_validate(parse_object(raw))
    if board and draft.ski_type != board:
        raise ValueError("Board changed")
    reference = pick(options, draft.drill_id)
    if reference != GROUND:
        pick([d for _, d in CATALOG[draft.ski_type]], draft.drill_id)
    if len({d.title for d in draft.days}) != len(draft.days):
        raise ValueError("Repeated training day")
    days = []
    for i, lesson in enumerate(draft.days, 1):
        if not re.search(
            r"不要|不能|不应|不可|不做|禁止|严禁|勿|暂停|停止|切忌|避免|不得|先别|暂缓|取消",
            lesson.warning,
        ):
            raise ValueError("Missing safety gate")
        if re.search(
            r"(?:连续|累计|两次|多次|反复|[2-9]次).{0,5}(?:失控|停不住|无法停|疼痛)", lesson.stop_if
        ):
            raise ValueError("Delayed stop")
        if len(set(lesson.steps)) != len(lesson.steps):
            raise ValueError("Repeated step")
        if reference == GROUND:
            instructions = " ".join(
                [lesson.readiness_test, *lesson.steps, lesson.regress, draft.progress]
            )
            if (
                not re.search("平地|平坦|地面|室内|平缓空地|平整空地", lesson.terrain)
                or "教练" not in lesson.terrain
                or re.search(
                    "进入跳台|滑上道具|飞出跳台|离地起跳|尝试空翻|自行上台|独自起跳", instructions
                )
            ):
                raise ValueError("Ground-only training required")
        days.append(
            TrainingDay(
                **lesson.model_dump(),
                day=i,
                drill_id=draft.drill_id if i == 1 else f"{draft.drill_id}_d{i}",
            ).model_dump()
        )
    # Old clients can still display the first day and the full text of each session.
    first = days[0]
    result = {
        "ski_type": draft.ski_type,
        "reason": draft.reason,
        "progress": draft.progress,
        "days": days,
        "sessions": [day_text(day) for day in days],
        "cue": first["steps"][0],
        "regress": first["regress"],
        "drill": {
            "drill_id": draft.drill_id,
            "name": first["title"],
            "terrain": first["terrain"],
            "dose": " ".join(first["steps"]),
            "success_criterion": first["success_criterion"],
            "stop_if": first["stop_if"],
        },
    }
    verify_guidance(
        "\n".join([draft.reason, *result["sessions"], draft.progress]),
        report.document if report else None,
    )
    return result


def completed_days(db, plan):
    days = plan.document.get("days") or []
    if not days:
        return []
    passed = set(
        db.scalars(
            select(CheckIn.drill_id)
            .where(
                CheckIn.plan_id == plan.id,
                CheckIn.owner_id == plan.owner_id,
                CheckIn.successes > 0,
            )
            .distinct()
        )
    )
    return [d["day"] for d in days if d["drill_id"] in passed]


def check_view(row):
    return {
        "check_in_id": row.id,
        "attempts": row.attempts,
        "successes": row.successes,
        "notes": row.notes,
        "drill_id": row.drill_id,
        "analysis_id": row.analysis_id,
        "created_at": timestamp(row.created_at),
    }


def plan_view(db, plan):
    feedback = db.scalars(
        select(CheckIn)
        .where(CheckIn.plan_id == plan.id, CheckIn.owner_id == plan.owner_id)
        .order_by(CheckIn.created_at.desc())
        .limit(100)
    )
    return {
        **plan.document,
        "completed_days": completed_days(db, plan),
        "plan_id": plan.id,
        "version": plan.version,
        "analysis_id": plan.analysis_id,
        "previous_plan_id": plan.previous_plan_id,
        "needs_review": plan.needs_review,
        "created_at": timestamp(plan.created_at),
        "check_ins": [check_view(f) for f in feedback],
    }


def plan_text(doc):
    if doc.get("days"):
        return "\n\n".join(
            [doc["goals"], doc["reason"], *(day_text(d) for d in doc["days"]), doc["progress"]]
        )
    d = doc["drill"]
    return "\n".join(
        (
            doc["goals"],
            doc["reason"],
            d["name"],
            doc["cue"],
            d["terrain"],
            d["dose"],
            *doc["sessions"],
            d["success_criterion"],
            doc["progress"],
            doc["regress"],
            d["stop_if"],
        )
    )


class PlanService:
    def __init__(self, database, gateway):
        self.database = database
        self.gateway = gateway

    def list(self, owner, cursor=0, limit=20, ski_type=None):
        with self.database.session() as db:
            q = select(Plan).where(Plan.owner_id == owner)
            if ski_type:
                q = q.where(Plan.ski_type == ski_type)
            rows, nxt = page(db, q, Plan, cursor, limit)
            return {
                "items": [
                    {
                        "plan_id": r.id,
                        "version": r.version,
                        "created_at": timestamp(r.created_at),
                        "goals": r.document["goals"],
                        "ski_type": r.ski_type,
                        "needs_review": r.needs_review,
                        "analysis_id": r.analysis_id,
                    }
                    for r in rows
                ],
                "next_cursor": nxt,
            }

    def get(self, owner, pid):
        with self.database.session() as db:
            return plan_view(db, owned(db, Plan, owner, pid))

    def create(self, owner, body, key):
        with self.database.write() as db:
            entry = reserve(db, owner, "plan", key, body.model_dump())
            if entry.resource_id:
                return plan_view(db, owned(db, Plan, owner, entry.resource_id))
            previous, feedback, review = None, [], None
            board = body.ski_type
            model = plan_model(self.database.config)
            if body.previous_plan_id:
                previous = owned(db, Plan, owner, body.previous_plan_id)
                if previous.needs_review or (board and previous.ski_type != board):
                    raise invalid("请从相同板型的有效计划继续")
                board = previous.ski_type
                feedback = [
                    {k: item[k] for k in ("drill_id", "attempts", "successes", "notes")}
                    for item in plan_view(db, previous)["check_ins"][:7]
                ]
            report = report_for(db, owner, body.analysis_id) if body.analysis_id else None
            if report:
                if board and report.document["ski_type"] != board:
                    raise invalid("板型与所选分析不一致")
                board = report.document["ski_type"]
                review = report.review
            if ("单板" in body.goals) != ("双板" in body.goals):
                requested = "snowboard" if "单板" in body.goals else "ski"
                if board and requested != board:
                    raise invalid("目标与关联的板型不同，请取消关联或新建计划")
                board = requested
            options = options_for(board, body.skill_level, body.goals, report)
            context = {
                "学习目标": body.goals,
                "指定板型": board,
                "仅限地面准备": options == [GROUND],
                "练习库": options,
            }
            if body.skill_level:
                context["学员自述水平"] = body.skill_level
            if report:
                context["首要观察"] = report.document["findings"][0]
                context["运动一致性（只参考可测分项，不用于定级）"] = report.document.get("scorecard")
                if review:
                    context["复测"] = {k: v for k, v in review.items() if k != "previous_analysis_id"}
            if previous:
                context["此前打卡"] = feedback
                context["上次练习"] = [
                    {k: d[k] for k in ("day", "title", "drill_id", "success_criterion", "regress")}
                    for d in previous.document.get("days") or []
                ] or previous.document["drill"]
                context["上次自测通过的训练日"] = completed_days(db, previous)
            take_quota(db, "model:" + owner, self.database.config.max_daily_calls, DAY)
            take_quota(db, "plans:" + owner, 12, 3600)
            version = previous.version + 1 if previous else 1
            ledger_id = entry.id
        try:
            raw = self.gateway.invoke(
                instruction=DAY_PROMPT, context=context, model=model, training=True
            )
            try:
                route = build_route(raw, board, options, report)
            except (ValueError, TypeError, ValidationError, CoachError):
                raise CoachError(
                    502, "PLAN_INVALID", "MiMo 返回的训练日或安全要求不完整，请重试", True
                ) from None
            document = {
                "goals": body.goals,
                **route,
                "model": model,
                "source": "report" if report else "self_report",
                "drill_version": DRILL_VERSION,
                "prompt_version": DAY_PROMPT_VERSION,
                "review": review,
            }
            board = route["ski_type"]
            now = time.time()
            with self.database.write() as db:
                active = owned(db, RequestKey, owner, ledger_id)
                if active.expires_at <= now:
                    raise conflict("生成超时，请重新发起")
                if body.analysis_id and report_for(db, owner, body.analysis_id).review != review:
                    raise conflict("关联报告已变更，请重新生成")
                if body.previous_plan_id and owned(db, Plan, owner, body.previous_plan_id).needs_review:
                    raise conflict("之前的计划已失效")
                p = Plan(
                    id=uid(),
                    owner_id=owner,
                    created_at=now,
                    analysis_id=body.analysis_id,
                    previous_plan_id=body.previous_plan_id,
                    version=version,
                    ski_type=board,
                    document=document,
                    needs_review=False,
                )
                db.add(p)
                profile = db.scalar(
                    select(Profile).where(Profile.owner_id == owner, Profile.ski_type == board)
                )
                if not profile:
                    profile = Profile(id=uid(), owner_id=owner, ski_type=board, created_at=now)
                    db.add(profile)
                profile.level = body.skill_level or profile.level or "unknown"
                profile.goals = body.goals
                profile.updated_at = now
                commit_key(active, p.id)
                return plan_view(db, p)
        except Exception:
            with self.database.write() as db:
                db.execute(
                    delete(RequestKey).where(
                        RequestKey.id == ledger_id, RequestKey.resource_id.is_(None)
                    )
                )
            raise

    def check_in(self, owner, pid, body, key):
        with self.database.write() as db:
            plan = owned(db, Plan, owner, pid)
            entry = reserve(db, owner, "feedback:" + pid, key, body.model_dump())
            if entry.resource_id:
                return check_view(owned(db, CheckIn, owner, entry.resource_id))
            if plan.needs_review:
                raise invalid("计划需要重新评估")
            days = plan.document.get("days") or []
            if days:
                day = next((d for d in days if d["drill_id"] == body.drill_id), None)
                if not day:
                    raise invalid("请核对训练日和计划版本")
                if not set(range(1, day["day"])).issubset(completed_days(db, plan)):
                    raise invalid("请先完成前面训练日的达标验证")
            elif plan.document["drill"]["drill_id"] != body.drill_id:
                raise invalid("请核对练习和计划版本")
            if (
                body.analysis_id
                and report_for(db, owner, body.analysis_id).document["ski_type"] != plan.ski_type
            ):
                raise invalid("请使用相同板型的报告")
            row = CheckIn(
                id=uid(), plan_id=pid, created_at=time.time(), owner_id=owner, **body.model_dump()
            )
            db.add(row)
            commit_key(entry, row.id)
            return check_view(row)
