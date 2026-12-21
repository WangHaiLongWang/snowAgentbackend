"""One writer for every turn, independent of the web framework."""

import re
import time

from sqlalchemy import delete, select

from coach.config import DAY
from coach.domain.contracts import CoachError, conflict, invalid
from coach.domain.guidance import verify_guidance
from coach.services.common import (
    check_model,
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
    CheckIn,
    Conversation,
    Message,
    MotionTrack,
    Plan,
    Profile,
    RequestKey,
)


def conversation_view(c):
    return {
        "conversation_id": c.id,
        "analysis_id": c.analysis_id,
        "title": c.title or "新对话",
        "updated_at": timestamp(c.updated_at),
    }


def message_view(m):
    return {
        "message_id": m.id,
        "role": m.role,
        "content": m.content,
        "citations": m.citations,
        "created_at": timestamp(m.created_at),
        "seq": m.seq,
    }


def answer(m):
    return {
        "conversation_id": m.conversation_id,
        "message_id": m.id,
        "response": m.content,
        "citations": m.citations,
        "created_at": timestamp(m.created_at),
    }


def clear_messages(db, c):
    c.version += 1
    c.last_seq = 0
    c.pending_turn = None
    c.pending_until = 0
    c.title = ""
    c.updated_at = time.time()
    db.execute(delete(Message).where(Message.conversation_id == c.id, Message.owner_id == c.owner_id))


def report_context(db, owner, analysis_id, finding_id):
    if not analysis_id:
        if finding_id:
            raise invalid("请先选择报告")
        return None, []
    doc = report_for(db, owner, analysis_id).document
    findings = [f for f in doc["findings"] if not finding_id or f["finding_id"] == finding_id]
    if not findings:
        raise invalid("未找到报告中的该项观察")
    selected = {ref for f in findings for ref in f["frame_ids"]}
    report = {
        **doc,
        "findings": findings,
        "evidence": [e for e in doc["evidence"] if e["frame_id"] in selected],
    }
    if doc.get("scorecard"):
        track = db.scalar(select(MotionTrack).filter_by(analysis_id=analysis_id, owner_id=owner))
        if track:
            report["运动摘要"] = {
                "完整段数": sum(s["complete"] for s in track.segments),
                "关节内角幅度P90减P10": track.summary.get("excursion"),
                "模型复核": track.summary.get("ai"),
                "同向对照相似度": (track.summary.get("comparison") or {}).get("similarity"),
            }
    refs = [
        {
            "report_id": doc["report_id"],
            "analysis_id": analysis_id,
            "finding_id": f["finding_id"],
            "frame_ids": f["frame_ids"],
            "times_ms": [e["t_ms"] for e in report["evidence"] if e["frame_id"] in f["frame_ids"]],
        }
        for f in findings
    ]
    return report, refs


def training_context(db, owner, ski_type, analysis_id):
    if not ski_type:
        return {}
    profile = db.scalar(select(Profile).where(Profile.owner_id == owner, Profile.ski_type == ski_type))
    context = {}
    if profile:
        context["自述"] = {"板型": profile.ski_type, "目标": profile.goals}
        if profile.level != "unknown":
            context["自述"]["水平"] = profile.level
    plan = db.scalar(
        select(Plan)
        .where(
            Plan.owner_id == owner,
            Plan.ski_type == ski_type,
            Plan.needs_review.is_(False),
            Plan.analysis_id == analysis_id,
        )
        .order_by(Plan.created_at.desc())
        .limit(1)
    )
    if plan:
        days = plan.document.get("days") or []
        context["训练计划"] = [
            {key: day[key] for key in ("day", "title", "prerequisite", "success_criterion", "warning")}
            for day in days
        ] or plan.document["drill"]
        day_numbers = {day["drill_id"]: day["day"] for day in days}
        feedback = db.scalars(
            select(CheckIn)
            .where(CheckIn.owner_id == owner, CheckIn.plan_id == plan.id)
            .order_by(CheckIn.created_at.desc())
            .limit(3)
        )
        context["自述练习"] = [
            {"训练日": day_numbers.get(r.drill_id), "尝试次数": r.attempts, "完成次数": r.successes, "备注": r.notes}
            for r in feedback
        ]
    return context


def earlier_goals(db, owner, cid, aid, recent):
    """Bounded extractive memory. Keep the source pointer, never summarize another thread."""
    if len(recent) < 12:
        return []
    older = db.scalars(
        select(Message)
        .where(
            Message.owner_id == owner,
            Message.conversation_id == cid,
            Message.analysis_id == aid,
            Message.role == "user",
            Message.seq < recent[-1].seq,
        )
        .order_by(Message.seq.desc())
        .limit(60)
    )
    rules = {
        "称呼": r"(?:我叫|可以叫我|练习代号是)[^\s，。！？,.!?]{1,18}",
        "板型和水平": r"我(?:是|练|在学|用)[^，。！？]{0,24}(?:单板|双板|初学者|入门|中级|高级|专家)[^，。！？]{0,12}",
        "训练目标": r"(?:我的目标是|我希望练好|我想学会)[^，。！？]{1,70}",
    }
    seen = set()
    for m in reversed(recent):
        if m.role == "user":
            seen.update(name for name, rule in rules.items() if re.search(rule, m.content))
    facts = []
    for m in older:
        for name, rule in rules.items():
            if name in seen:
                continue
            match = re.search(rule, m.content)
            if match:
                facts.append({"来源序号": m.seq, "自述": match.group()})
                seen.add(name)
        if len(seen) == len(rules):
            break
    return facts


class ChatService:
    def __init__(self, database, gateway):
        self.database = database
        self.gateway = gateway

    def create(self, owner, analysis_id=None, legacy=False):
        with self.database.write() as db:
            if legacy:
                default = db.scalar(
                    select(Conversation).where(
                        Conversation.owner_id == owner, Conversation.legacy == "default"
                    )
                )
                if default:
                    return conversation_view(default)
            if analysis_id:
                report_for(db, owner, analysis_id)
            take_quota(db, "new-conversation:" + owner, 60, 3600)
            now = time.time()
            c = Conversation(
                id=uid(),
                owner_id=owner,
                created_at=now,
                updated_at=now,
                title="",
                analysis_id=analysis_id,
                legacy="default" if legacy else None,
            )
            db.add(c)
            return conversation_view(c)

    def list(self, owner, cursor=0, limit=20):
        with self.database.session() as db:
            rows, next_page = page(
                db, select(Conversation).where(Conversation.owner_id == owner), Conversation, cursor, limit
            )
            return {"items": [conversation_view(c) for c in rows], "next_cursor": next_page}

    def history(self, owner, cid, cursor=0, limit=60):
        if cursor < 0 or not 1 <= limit <= 200:
            raise invalid()
        with self.database.session() as db:
            c = owned(db, Conversation, owner, cid)
            q = select(Message).where(Message.owner_id == owner, Message.conversation_id == cid)
            if cursor:
                q = q.where(Message.seq < cursor)
            items = list(db.scalars(q.order_by(Message.seq.desc()).limit(limit + 1)))
            return {
                "items": [message_view(m) for m in reversed(items[:limit])],
                "next_cursor": items[limit - 1].seq if len(items) > limit else None,
                "analysis_id": c.analysis_id,
            }

    def clear(self, owner, cid):
        with self.database.write() as db:
            clear_messages(db, owned(db, Conversation, owner, cid, True))

    def send(self, owner, cid, body, key):
        model = check_model(self.database.config, "openai", body.model)
        with self.database.write() as db:
            c = owned(db, Conversation, owner, cid, True)
            pending = reserve(db, owner, "chat:" + cid, key, body.model_dump())
            if pending.resource_id:
                return answer(owned(db, Message, owner, pending.resource_id))
            if c.pending_turn and c.pending_until > time.time():
                raise conflict("上一条消息尚未完成")
            if body.analysis_id and c.analysis_id and body.analysis_id != c.analysis_id:
                raise conflict("请为不同报告创建独立会话")
            aid = body.analysis_id or c.analysis_id
            report, refs = report_context(db, owner, aid, body.finding_id)
            recent = list(
                db.scalars(
                    select(Message)
                    .where(
                        Message.owner_id == owner,
                        Message.conversation_id == cid,
                        Message.analysis_id == aid,
                    )
                    .order_by(Message.seq.desc())
                    .limit(12)
                )
            )
            ski_type = report["ski_type"] if report else None
            if not report and ("单板" in body.message) != ("双板" in body.message):
                ski_type = "ski" if "双板" in body.message else "snowboard"
            context = {
                "问题": body.message,
                "本次选中的报告": report,
                "早期自述（以最新消息为准）": earlier_goals(db, owner, cid, aid, recent),
                "近期对话": [{"role": m.role, "content": m.content[:1400]} for m in reversed(recent)],
                **training_context(db, owner, ski_type, aid),
            }
            take_quota(db, "chat-minute:" + owner, 12, 60)
            take_quota(db, "model:" + owner, self.database.config.max_daily_calls, DAY)
            c.pending_turn = turn = pending.id
            c.pending_until = pending.expires_at
            version = c.version
        try:
            content = self.gateway.invoke(
                instruction="请用简洁自然的中文回答问题。只依据本次选中的报告讨论个人动作。没有报告时可以一般教学，"
                "需要分析个人视频时请学员先选一份。涉及动作证据时只引用所给时间。运动分是二维一致性指标，"
                "不能作为考级依据。缺测分项保持未知，不能把动作分当成雪板轨迹、压力、走刃纯度或速度。不要输出 JSON。",
                context=context,
                model=model,
            )
            if not content.strip() or len(content) > 12000:
                raise CoachError(502, "INVALID_REPLY", "本次回复无效，请重新提问")
            verify_guidance(content, report)
            with self.database.write() as db:
                c = owned(db, Conversation, owner, cid, True)
                if c.pending_turn != turn or c.version != version or c.pending_until <= time.time():
                    raise conflict("会话已变更，未保存过期回复")
                if aid:
                    report_for(db, owner, aid)
                now = time.time()
                for role, text, citations in (("user", body.message, []), ("assistant", content, refs)):
                    c.last_seq += 1
                    message = Message(
                        id=uid(),
                        owner_id=owner,
                        conversation_id=cid,
                        analysis_id=aid,
                        seq=c.last_seq,
                        turn_id=turn,
                        role=role,
                        content=text,
                        citations=citations,
                        created_at=now,
                    )
                    db.add(message)
                c.analysis_id = aid
                c.title = c.title or body.message[:42]
                c.updated_at = now
                c.pending_turn = None
                c.pending_until = 0
                commit_key(owned(db, RequestKey, owner, turn), message.id)
                return answer(message)
        except Exception:
            with self.database.write() as db:
                c = db.get(Conversation, cid, with_for_update=True)
                if c and c.pending_turn == turn:
                    c.pending_turn = None
                    c.pending_until = 0
                db.execute(
                    delete(RequestKey).where(RequestKey.id == turn, RequestKey.resource_id.is_(None))
                )
            raise
