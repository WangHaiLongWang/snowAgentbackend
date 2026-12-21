"""Local operational checks. No session identifiers, media or messages in output."""

import argparse
import json
import time

from sqlalchemy import func, select

from coach.config import settings
from coach.services.runtime import Coach
from coach.storage.database import Database
from coach.storage.tables import Analysis, Heartbeat


def inspect_state(db):
    if not db.ready():
        return {"database": False, "alerts": ["database_not_ready"]}
    now = time.time()
    with db.session() as session:
        worker = session.get(Heartbeat, "worker")
        latest = session.execute(
            select(Analysis.status, func.count())
            .where(Analysis.deleted_at.is_(None), Analysis.updated_at >= now - 1800)
            .group_by(Analysis.status)
        )
        counts = dict(latest.all())
        oldest = session.scalar(select(func.min(Analysis.next_run_at)).where(Analysis.status == "queued"))
        stuck = session.scalar(
            select(func.count())
            .select_from(Analysis)
            .where(Analysis.status == "running", Analysis.lease_until < now)
        )
        stale = session.scalar(
            select(func.count())
            .select_from(Analysis)
            .where(Analysis.media_key.is_not(None), Analysis.media_expires_at < now - 120)
        )
    capabilities = Coach(db).capabilities()
    wait = max(0, round(now - oldest)) if oldest else 0
    finished = sum(counts.get(state, 0) for state in ("failed", "succeeded", "needs_reshoot"))
    alerts = []
    if not capabilities["worker"]:
        alerts.append("worker_not_ready")
    if stuck:
        alerts.append("expired_lease")
    if stale:
        alerts.append("media_cleanup_late")
    if wait > 90:
        alerts.append("queue_wait_over_90s")
    if finished >= 5 and counts.get("failed", 0) / finished > 0.20:
        alerts.append("failures_over_20_percent")
    if db.config.video_enabled and not capabilities["video"]:
        alerts.append("video_gated")
    return {
        "database": True,
        "worker_heartbeat_age_s": round(now - worker.updated_at) if worker else None,
        "text_configured": capabilities["text"],
        "video_enabled": capabilities["video"],
        "local_motion": capabilities["local_motion"],
        "pose_asset_ok": capabilities["pose"],
        "counts_last_30m": counts,
        "oldest_queue_wait_s": wait,
        "expired_leases": stuck,
        "late_media_cleanup": stale,
        "alerts": alerts,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Return non-zero on operational alerts")
    args = parser.parse_args()
    state = inspect_state(Database(settings()))
    print(json.dumps(state, indent=2))
    if args.check and state["alerts"]:
        raise SystemExit(1)
