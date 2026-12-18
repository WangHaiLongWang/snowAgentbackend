import secrets
import time
from dataclasses import dataclass

from coach.config import DAY
from coach.domain.contracts import CoachError
from coach.services.common import digest, take_quota, uid
from coach.storage.tables import GuestSession, Principal


@dataclass(frozen=True)
class Visitor:
    owner: str
    token: str
    expires: float

    @property
    def csrf(self):
        return digest("coach-csrf/" + self.token)


def verify_origin(config, origin, fetch_site=None):
    if (origin and origin not in config.origins) or fetch_site == "cross-site":
        raise CoachError(403, "ORIGIN_REJECTED", "请从本站操作")


def find_visitor(database, token):
    if not token or len(token) > 128:
        return None
    with database.session() as db:
        row = db.get(GuestSession, digest(token))
        if row and not row.revoked_at and row.expires_at > time.time():
            return Visitor(row.owner_id, token, row.expires_at)


def open_guest(database, token, ip):
    visitor = find_visitor(database, token)
    if visitor:
        return visitor, False
    now = time.time()
    with database.write() as db:
        take_quota(db, "guest:" + ip, 30, 600)
        owner, token = uid(), secrets.token_urlsafe(32)
        db.add(Principal(id=owner, created_at=now))
        db.flush()
        expires = now + DAY * database.config.session_days
        db.add(GuestSession(owner_id=owner, digest=digest(token), created_at=now, expires_at=expires))
    return Visitor(owner, token, expires), True


def authorize(database, token, write, origin, site, csrf):
    visitor = find_visitor(database, token)
    if not visitor:
        raise CoachError(401, "SESSION_REQUIRED", "会话已失效，请重新进入教练页面")
    if write:
        verify_origin(database.config, origin, site)
        if not csrf or not csrf.isascii() or not secrets.compare_digest(visitor.csrf, csrf):
            raise CoachError(403, "CSRF_REQUIRED", "页面会话已变更，请刷新重试")
    return visitor.owner
