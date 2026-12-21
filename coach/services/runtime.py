import time

from coach.config import MAX_UPLOAD, SKILLS
from coach.models.gateway import Gateway
from coach.services.analyses import AnalysisService
from coach.services.chat import ChatService
from coach.services.plans import PlanService
from coach.storage.tables import Heartbeat


class Coach:
    def __init__(self, database, gateway=None):
        self.db = database
        self.config = database.config
        self.gateway = gateway or Gateway(self.config)
        self.chat = ChatService(database, self.gateway)
        self.plans = PlanService(database, self.gateway)
        self.analyses = AnalysisService(database)

    def worker_live(self):
        with self.db.session() as db:
            heart = db.get(Heartbeat, "worker")
            return bool(heart and time.time() - heart.updated_at < 75)

    def capabilities(self):
        c = self.config
        approved = c.available_skills()
        worker = self.worker_live()
        return {
            "text": c.text_ready,
            "video": bool(approved and worker),
            "local_motion": bool(c.local_motion_enabled and c.pose_ready and worker),
            "worker": worker,
            "pose": c.pose_ready,
            "vision_verified": c.vision_ready,
            "models": list(c.models) if c.text_ready else [],
            "max_bytes": MAX_UPLOAD,
            "max_seconds": 60,
            "media_hours": c.media_hours,
            "retention_days": c.retention_days,
            "skills": {s: "released" if s in approved else "text_only" for s in SKILLS},
        }
