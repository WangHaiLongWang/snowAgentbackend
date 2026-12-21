import time

from pydantic import Field, ValidationError
from sqlalchemy import delete, select

from coach.config import DAY, PROMPT_VERSION
from coach.domain.contracts import CoachError, Contract, Identifier, conflict, invalid
from coach.domain.drills import DRILL_VERSION, eligible, pick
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


class Lesson(Contract):
    drill_id: Identifier
    cue: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=300)
    progress: str = Field(min_length=1, max_length=300)
    regress: str = Field(min_length=1, max_length=300)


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
        "plan_id": plan.id,
        "version": plan.version,
        "analysis_id": plan.analysis_id,
        "previous_plan_id": plan.previous_plan_id,
        "needs_review": plan.needs_review,
        "created_at": timestamp(plan.created_at),
        "check_ins": [check_view(f) for f in feedback],
    }


def plan_text(doc):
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


def schedule(body):
    n = body.minutes_per_session
    prep, review = max(5, n // 6), max(5, n // 5)
    result = []
    for i in range(body.sessions_per_week):
        phase = (
            "记录基线" if i == 0 else "同一机位复测" if i == body.sessions_per_week - 1 else "复习同一口令"
        )
        result.append(
            f"第 {i + 1} 次 · {phase}。热身和停车检查 {prep} 分钟，分组练习与休息 {n - prep - review} 分钟，复盘 {review} 分钟。"
        )
    return result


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
            if body.previous_plan_id:
                previous = owned(db, Plan, owner, body.previous_plan_id)
                if previous.ski_type != body.ski_type or previous.needs_review:
                    raise invalid("请从相同板型的有效计划继续")
                feedback = [
                    {k: item[k] for k in ("drill_id", "attempts", "successes", "notes")}
                    for item in plan_view(db, previous)["check_ins"][:4]
                ]
            report = report_for(db, owner, body.analysis_id) if body.analysis_id else None
            options = eligible(body.ski_type, body.skill_level, body.goals)
            if report:
                if report.document["ski_type"] != body.ski_type:
                    raise invalid("板型与所选分析不一致")
                main_drill = report.document["findings"][0]["drill"]["drill_id"]
                if main_drill == "ground_01":
                    options = eligible(body.ski_type, body.skill_level, "公园")
                elif options[0]["drill_id"] != "ground_01":
                    options = [pick(options, main_drill)]
                review = report.review
            context = {
                "学员自述": body.model_dump(exclude={"previous_plan_id", "analysis_id"}),
                "首要观察": report.document["findings"][0] if report else None,
                "运动一致性（只参考可测分项，不用于定级）": report.document.get("scorecard")
                if report
                else None,
                "复测": review,
                "此前打卡": feedback,
                "练习库": options,
            }
            if previous:
                context["上次练习"] = previous.document["drill"]
            take_quota(db, "model:" + owner, self.database.config.max_daily_calls, DAY)
            take_quota(db, "plans:" + owner, 12, 3600)
            version = previous.version + 1 if previous else 1
            ledger_id = entry.id
        try:
            raw = self.gateway.invoke(
                instruction="为这周选一项符合程度和先修条件的练习，只输出一个 JSON 对象，"
                "只含 drill_id（从练习库原样选取）、cue（一句口令）、reason（选它的理由）、"
                "progress（达标后如何练）、regress（未达标时如何退阶），均为字符串。"
                "没有上次可比证据时不得宣称已进步。练习是训练目标，不发放进阶许可。",
                context=context,
            )
            try:
                result = Lesson.model_validate(parse_object(raw))
                drill = pick(options, result.drill_id)
                verify_guidance(
                    f"{result.cue}\n{result.reason}\n{result.progress}\n{result.regress}",
                    report.document if report else None,
                )
            except (ValueError, TypeError, ValidationError, CoachError):
                raise CoachError(502, "PLAN_INVALID", "计划未通过练习校验，请稍后重试", True) from None
            document = {
                **body.model_dump(exclude={"analysis_id", "previous_plan_id"}),
                **result.model_dump(exclude={"drill_id"}),
                "drill": drill,
                "sessions": schedule(body),
                "source": "report" if report else "self_report",
                "drill_version": DRILL_VERSION,
                "prompt_version": PROMPT_VERSION,
                "review": review,
            }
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
                    ski_type=body.ski_type,
                    document=document,
                    needs_review=False,
                )
                db.add(p)
                profile = db.scalar(
                    select(Profile).where(Profile.owner_id == owner, Profile.ski_type == body.ski_type)
                )
                if not profile:
                    profile = Profile(id=uid(), owner_id=owner, ski_type=body.ski_type, created_at=now)
                    db.add(profile)
                profile.level = body.skill_level
                profile.goals = body.goals
                profile.updated_at = now
                commit_key(active, p.id)
                return plan_view(db, p)
        except Exception:
            with self.database.write() as db:
                db.execute(
                    delete(RequestKey).where(RequestKey.id == ledger_id, RequestKey.resource_id.is_(None))
                )
            raise

    def check_in(self, owner, pid, body, key):
        with self.database.write() as db:
            plan = owned(db, Plan, owner, pid)
            entry = reserve(db, owner, "feedback:" + pid, key, body.model_dump())
            if entry.resource_id:
                return check_view(owned(db, CheckIn, owner, entry.resource_id))
            if plan.needs_review or plan.document["drill"]["drill_id"] != body.drill_id:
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
