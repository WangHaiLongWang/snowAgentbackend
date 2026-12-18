import io
import time

import pytest
from conftest import MOVIE, UPLOAD, upload, visit
from sqlalchemy import func, select

from coach.config import API, COOKIE
from coach.domain.contracts import CoachError
from coach.storage.tables import Analysis, Report
from coach.worker import LostLease


def task_path(c, key="movie", data=None):
    r = upload(c, key, data)
    assert r.status_code == 202, r.json()
    return API + "/analyses/" + r.json()["analysis_id"]


def test_permissions_idempotency_and_range(api, client, database, worker):
    assert upload(client, data={"allow_cloud_frames": "false"}).status_code == 403
    assert upload(client, movie=b"invalid").status_code == 415
    assert upload(client, data={"focus": "公园动作"}).status_code == 503
    assert upload(client, data={"skill_level": "expert"}).status_code == 503
    path = task_path(client)
    assert task_path(client) == path
    assert upload(client, movie=MOVIE + b"x").status_code == 409
    assert len(list(database.config.media.iterdir())) == 1
    assert client.get(path + "/report").status_code == 409
    assert client.get(path).json()["status"] == "queued"
    other = visit(api)
    for suffix in ["", "/report", "/media"]:
        assert other.get(path + suffix).status_code == 404
    assert other.delete(path).status_code == 404
    r = client.get(path + "/media", headers={"Range": "bytes=1-5"})
    assert r.status_code == 206 and r.content == MOVIE[1:6]
    assert worker.run_once() and not worker.run_once()
    assert client.get(path).json()["status"] == "succeeded"
    assert client.get(path + "/report").json()["mode"] == (
        "fused" if database.config.pose_ready else "vision_only"
    )
    with database.write() as db:
        db.get(Analysis, path.split("/")[-1]).media_expires_at = time.time() - 1
    assert client.get(path + "/media").status_code == 410
    worker.cleanup()
    assert not list(database.config.media.iterdir())
    assert client.get(path + "/report").status_code == 200


def test_report_followup_training_comparison_and_delete(api, client, worker, fake, database):
    path = task_path(client)
    aid = path.split("/")[-1]
    worker.run_once()
    assert visit(api).post(API + "/conversations", json={"analysis_id": aid}).status_code == 404
    cid = client.post(API + "/conversations", json={"analysis_id": aid}).json()["conversation_id"]
    chat = f"{API}/conversations/{cid}/messages"
    r = client.post(chat, json={"message": "为什么先练这个？", "finding_id": "obs_1"})
    assert r.json()["citations"][0]["times_ms"] == [500, 1000]
    assert fake.calls[-1]["context"]["本次选中的报告"]["analysis_id"] == aid
    plan = client.post(
        API + "/plans",
        json={
            "ski_type": "ski",
            "skill_level": "intermediate",
            "goals": "换弯",
            "analysis_id": aid,
            "sessions_per_week": 2,
        },
    ).json()
    assert plan["source"] == "report"
    pid = plan["plan_id"]
    subsequent = task_path(client, "second", {"previous_analysis_id": aid})
    worker.run_once()
    assert client.get(subsequent).json()["review"]["comparable"] == database.config.pose_ready
    changed_view = task_path(client, "third", {"previous_analysis_id": aid, "camera_view": "front"})
    worker.run_once()
    assert not client.get(changed_view).json()["review"]["comparable"]
    assert client.delete(path).status_code == 202
    for suffix in ["", "/media", "/report"]:
        assert client.get(path + suffix).status_code == 404
    assert client.get(chat).json()["items"] == []
    assert client.get(subsequent).json()["review"] is None
    redacted = client.get(f"{API}/plans/{pid}").json()
    assert redacted["needs_review"] and "drill" not in redacted
    worker.cleanup()
    assert len(list(database.config.media.iterdir())) == 2
    with database.session() as db:
        assert db.get(Analysis, aid) is None


def test_stale_worker_fenced(client, worker, database):
    path = task_path(client)
    old = worker.claim()
    assert old.attempts == 1 and not worker.claim()
    with database.write() as db:
        db.get(Analysis, old.id).lease_until = time.time() - 1
    assert worker.run_once()
    with pytest.raises(LostLease):
        worker.succeed(old, {})
    assert client.get(path).json()["status"] == "succeeded"
    with database.session() as db:
        assert db.scalar(select(func.count(Report.id))) == 1


def test_delete_during_processing(client, worker, fake):
    path = task_path(client)
    job = worker.claim()
    client.delete(path)
    with pytest.raises(LostLease):
        worker.before_call(job)
    with pytest.raises(LostLease):
        worker.succeed(job, {})
    assert not fake.calls


def test_retry_bounded(client, worker, fake, database):
    path = task_path(client)

    def timeout(**kwargs):
        raise CoachError(503, "TIMEOUT", "上游超时", True, 15)

    fake.callback = timeout
    for i in range(3):
        assert worker.run_once()
        with database.write() as db:
            row = db.get(Analysis, path.split("/")[-1])
            if i < 2:
                assert row.status == "queued" and row.next_run_at > time.time() + 10
                row.next_run_at = time.time() - 1
    assert client.get(path).json()["status"] == "failed"
    assert not worker.run_once()
    assert len(fake.calls) == 3


def test_bad_report_limited_repair(client, worker, fake):
    path = task_path(client)
    fake.callback = lambda **kw: '{"findings":[]}'
    worker.run_once()
    assert len(fake.calls) == 2
    assert client.get(path).json()["error"]["code"] == "REPORT_INVALID"
    assert client.get(path + "/report").status_code == 409


def test_unverified_video_stays_closed(client, database):
    (database.config.root / "vision.verified").write_text("wrong", encoding="ascii")
    assert not client.get(API + "/capabilities").json()["video"]
    assert upload(client).status_code == 503
    assert not database.config.media.exists()


def test_flask_two_step_no_body_and_status(client, flask_app, worker, database):
    with flask_app.test_client() as c:
        c.set_cookie(COOKIE, client.cookies[COOKIE], path="/api/agent")
        headers = {"X-CSRF-Token": client.headers["X-CSRF-Token"]}
        r = c.post(
            "/api/agent/video/upload",
            headers=headers,
            data={**UPLOAD, "video": (io.BytesIO(MOVIE), "video.mp4")},
        )
        aid = r.json["task_id"]
        start, result = "/api/agent/analysis/process/" + aid, "/api/agent/analysis/result/" + aid
        assert c.get(result).json["status"] == "uploaded"
        assert c.post(start, headers=headers, json={"llm_provider": "other"}).status_code == 400
        assert c.get(result).json["status"] == "uploaded"
        assert c.post(start, headers=headers, data=b"", content_type="application/json").status_code == 200
        assert c.post(start, headers=headers).status_code == 200
        assert c.get(result).json["status"] == "processing"
        worker.run_once()
        assert not worker.run_once()
        assert c.get(result).json["evaluation"]["overall_rating"] is None
        assert client.get(API + "/analyses/" + aid).json()["status"] == "succeeded"
