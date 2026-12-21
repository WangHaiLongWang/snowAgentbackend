import json

import pytest
from fastapi.testclient import TestClient

from coach.api.main import create_app
from coach.config import API, settings
from coach.migrate import upgrade
from coach.models.gateway import Gateway
from coach.release import record_path, version
from coach.storage.database import Database
from coach.worker import Worker


def allow_test_jobs(cfg):
    """Test-only receipts in the fixture's disposable directory, no actual release."""
    (cfg.root / "vision.verified").write_text(cfg.vision_fingerprint, encoding="ascii")
    for mode in ("fused", "vision_only"):
        record_path(cfg, "turns", mode).write_text(
            json.dumps(
                {
                    "version": version(cfg),
                    "discipline": "turns",
                    "mode": mode,
                    "review_sha256": "TEST-ONLY",
                    "usable": 24,
                    "reshoot": 16,
                    "reports": 24,
                    "accepted": 24,
                }
            ),
            encoding="utf-8",
        )


class LocalReplies:
    def __init__(self):
        self.calls, self.callback = [], None

    def invoke(self, **kwargs):
        self.calls.append(kwargs)
        if self.callback:
            return self.callback(**kwargs)
        if "frames" in kwargs:
            return json.dumps(
                {
                    "limitations": ["侧面观察，无法判定压力变化"],
                    "findings": [
                        {
                            "frame_ids": ["f01", "f02"],
                            "observation": "过渡中左膝较快伸直",
                            "possible_cause": None,
                            "cue": "双腿保持弹性",
                            "drill_id": kwargs["context"]["练习库"][0]["drill_id"],
                        }
                    ],
                    "next_skill": "维持弯宽",
                    "safety": "下方有人时停止",
                },
                ensure_ascii=False,
            )
        if "练习库" in kwargs["context"]:
            context = kwargs["context"]
            board = context["指定板型"] or ("snowboard" if "单板" in context["学习目标"] else "ski")
            prefix = "board_" if board == "snowboard" else "ski_"
            key = next(
                d["drill_id"] for d in context["练习库"] if d["drill_id"].startswith(("ground_", prefix))
            )
            return json.dumps(
                {
                    "ski_type": board,
                    "drill_id": key,
                    "reason": "先掌握基础动作。",
                    "progress": "重复练习。",
                    "days": [
                        {
                            "title": title,
                            "prerequisite": "能够平稳站立",
                            "readiness_test": "平地站稳后保持五秒",
                            "warning": "未稳定前不要尝试下一动作",
                            "terrain": "教练陪同的安全平地",
                            "steps": ["平地确认退出路线", title + "三次"],
                            "success_criterion": "连续三次平稳完成并保持平衡",
                            "regress": "回到平地静止站立",
                            "stop_if": "出现疼痛或失控时立即停下",
                        }
                        for title in ("平地平衡检查", "左右重心移动")
                    ],
                }
            )
        return "先练习低速安全停车。"


@pytest.fixture(autouse=True)
def block_models(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("Unexpected external model request")

    monkeypatch.setattr(Gateway, "_client", deny)


def offline_config(tmp_path):
    return settings(
        {
            "AGENT_DATA_ROOT": str(tmp_path),
            "OPENAI_API_KEY": "offline-only",
            "OPENAI_BASE_URL": "https://example.invalid/v1",
            "VISION_USE_CHAT_ENDPOINT": "1",
            "VIDEO_REVIEWED_SKILLS": "ski:turns,snowboard:turns",
            "VIDEO_ANALYSIS_ENABLED": "true",
            "VISION_ONLY_SKILLS": "ski:turns,snowboard:turns",
        }
    )


@pytest.fixture
def database(tmp_path):
    cfg = offline_config(tmp_path)
    allow_test_jobs(cfg)
    db = Database(cfg)
    upgrade(db)
    yield db
    db.engine.dispose()


@pytest.fixture
def fake():
    return LocalReplies()


@pytest.fixture
def api(database, fake):
    return create_app(database, fake)


def visit(api):
    c = TestClient(api)
    s = c.post(API + "/sessions/guest")
    assert s.status_code == 201
    c.headers["X-CSRF-Token"] = s.json()["csrf_token"]
    c.headers["Idempotency-Key"] = "action-1"
    return c


@pytest.fixture
def client(api):
    return visit(api)


@pytest.fixture
def flask_app(database, fake):
    from app import create_app as flask_factory
    from coach.services.runtime import Coach

    app = flask_factory("testing")
    app.extensions["coach"] = Coach(database, fake)
    return app


def evidence(path, config, skill, stage, check):
    from coach.media.evidence import Evidence

    check()
    frames = [
        {"frame_id": f"f{i:02d}", "t_ms": i * 500, "angles_2d_deg": {"left_knee": 120 + i}}
        for i in range(1, 5)
    ]
    if "fused" not in config.modes_for(skill):
        for frame in frames:
            del frame["angles_2d_deg"]
        return Evidence(
            4000, "vision_only", None, frames, [(item["frame_id"], b"offline") for item in frames]
        )
    return Evidence(4000, "fused", 0.8, frames, [(item["frame_id"], b"offline") for item in frames])


@pytest.fixture
def worker(database, fake):
    return Worker(database, fake, evidence)


UPLOAD = {
    "ski_type": "ski",
    "skill_level": "intermediate",
    "camera_view": "side",
    "focus": "换弯",
    "allow_cloud_frames": "true",
}
MOVIE = b"\x00\x00\x00\x18ftypisom" + bytes(128)


def upload(c, key="movie", data=None, movie=MOVIE):
    return c.post(
        API + "/analyses",
        headers={"Idempotency-Key": key},
        data={**UPLOAD, **(data or {})},
        files={"video": ("my ski.mp4", movie, "video/mp4")},
    )
