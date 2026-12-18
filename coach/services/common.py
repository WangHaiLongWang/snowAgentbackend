import hashlib
import json
import re
import secrets
import time
from datetime import UTC, datetime

from sqlalchemy import select

from coach.config import DAY
from coach.domain.contracts import CoachError, conflict, invalid, missing
from coach.storage.tables import Analysis, Quota, Report, RequestKey


def uid():
    return secrets.token_hex(16)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def timestamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


def owned(db, cls, owner, identifier, lock=False):
    q = select(cls).where(cls.id == identifier, cls.owner_id == owner)
    if cls is Analysis:
        q = q.where(Analysis.deleted_at.is_(None))
    row = db.scalar(q.with_for_update() if lock else q)
    if not row:
        raise missing()
    return row


def report_for(db, owner, analysis_id):
    a = owned(db, Analysis, owner, analysis_id)
    if a.status != "succeeded":
        raise CoachError(409, "REPORT_NOT_READY", f"报告尚不可用（{a.status}）")
    row = db.scalar(select(Report).where(Report.owner_id == owner, Report.analysis_id == analysis_id))
    if not row:
        raise missing()
    return row


def page(db, query, cls, cursor=0, limit=20):
    if not 0 <= cursor <= 100000 or not 1 <= limit <= 100:
        raise invalid()
    rows = list(
        db.scalars(query.order_by(cls.created_at.desc(), cls.id.desc()).offset(cursor).limit(limit + 1))
    )
    return rows[:limit], cursor + limit if len(rows) > limit else None


def take_quota(db, bucket, maximum, period):
    now = int(time.time())
    slot = now // period
    key = digest(f"{bucket}:{slot}")
    counter = db.get(Quota, key, with_for_update=True)
    if not counter:
        counter = Quota(id=key, count=0, expires_at=(slot + 1) * period)
        db.add(counter)
    if counter.count >= maximum:
        raise CoachError(
            429,
            "QUOTA_EXCEEDED",
            "请求过于频繁或已用完本时段额度",
            True,
            max(1, int(counter.expires_at - now)),
        )
    counter.count += 1


def reserve(db, owner, operation, key, body, ttl=120):
    """Reserve in the same short transaction as enqueue/version checks.

    Return the committed resource on replay. No model response or raw key goes
    into the idempotency ledger.
    """
    if not key or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", key):
        raise invalid("请提供有效的 Idempotency-Key")
    signature = digest(json.dumps(body, sort_keys=True, separators=(",", ":")))
    now = time.time()
    previous = db.scalar(
        select(RequestKey)
        .where(
            RequestKey.owner_id == owner, RequestKey.operation == operation, RequestKey.key == digest(key)
        )
        .with_for_update()
    )
    if previous and previous.expires_at > now:
        if previous.digest != signature:
            raise conflict("同一请求标识不能用于不同内容")
        if not previous.resource_id:
            raise conflict()
        return previous
    if previous:
        db.delete(previous)
        db.flush()
    item = RequestKey(
        id=uid(),
        owner_id=owner,
        operation=operation,
        key=digest(key),
        digest=signature,
        created_at=now,
        expires_at=now + ttl,
    )
    db.add(item)
    return item


def commit_key(entry, resource_id):
    entry.resource_id = resource_id
    entry.expires_at = time.time() + DAY


def check_model(config, provider, model):
    if provider != "openai" or (model is not None and model not in config.models):
        raise CoachError(400, "MODEL_NOT_ALLOWED", "该模型未启用")
    return model or config.chat_model
