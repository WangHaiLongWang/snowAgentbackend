import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import upload, visit
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from coach.api.main import create_app
from coach.config import API, DAY, ROOT, settings
from coach.media.evidence import select_windows
from coach.media.pose import track
from coach.media.video import Frame, Reshoot
from coach.migrate import Database, upgrade
from coach.snapshot import copy_database
from coach.storage.tables import Analysis, GuestSession, Report


def test_earlier_memory_source_and_clear(client, fake):
    cid = client.post(API + "/conversations", json={}).json()["conversation_id"]
    path = f"{API}/conversations/{cid}/messages"
    for idx in range(8):
        res = client.post(
            path,
            json={"message": "我叫冰冰，我想学会小回转" if not idx else "说说转弯节奏"},
            headers={"Idempotency-Key": f"message{idx}"},
        )
        assert res.status_code == 200
    context = fake.calls[-1]["context"]
    assert len(context["近期对话"]) == 12
    assert context["早期自述（以最新消息为准）"][0] == {"来源序号": 1, "自述": "我叫冰冰"}
    assert client.delete(path).status_code == 204
    assert client.post(path, json={"message": "我叫啥"}).status_code == 200
    assert fake.calls[-1]["context"]["早期自述（以最新消息为准）"] == []


def test_lease_race_same_owner_key_and_two_workers(api, client, worker, database):
    def send(_):
        with TestClient(api) as c:
            c.headers.update(client.headers)
            c.cookies.update(client.cookies)
            resp = upload(c)
            assert resp.status_code == 202
            return resp.json()["analysis_id"]

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(send, range(5)))
        assert len(set(results)) == 1
        assert sum(pool.map(lambda _: worker.run_once(), range(3))) == 1
    assert len(list(database.config.media.iterdir())) == 1
    with database.session() as db:
        assert db.scalar(select(func.count(Report.id))) == 1


def test_multiple_guests_queued(client, api, worker):
    clients = [client] + [visit(api) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        r = list(pool.map(upload, clients))
    assert all(x.status_code == 202 for x in r)
    for _ in range(5):
        assert worker.run_once()
    assert not worker.run_once()
    for c, reply in zip(clients, r):
        assert c.get(API + "/analyses/" + reply.json()["analysis_id"]).json()["status"] == "succeeded"


def test_snapshot_restore_without_overwrite(database, client, tmp_path, fake):
    cid = client.post(API + "/conversations", json={}).json()["conversation_id"]
    path = f"{API}/conversations/{cid}/messages"
    client.post(path, json={"message": "我想学单板"}).raise_for_status()
    source = Path(database.engine.url.database)
    backup, restored = tmp_path / "backup.sqlite", tmp_path / "restored.sqlite"
    copy_database(source, backup)
    with pytest.raises(FileExistsError):
        copy_database(source, backup)
    copy_database(backup, restored)
    db = Database(
        settings(
            {"AGENT_DATA_ROOT": str(tmp_path), "AGENT_DATABASE_URL": "sqlite:///" + restored.as_posix()}
        )
    )
    upgrade(db)
    with TestClient(create_app(db, fake)) as c:
        c.cookies.update(client.cookies)
        assert len(c.get(path).json()["items"]) == 2
    db.engine.dispose()


def test_retention_cleans_private_video_files(client, database, worker):
    aid = upload(client).json()["analysis_id"]
    assert worker.run_once()
    with database.write() as db:
        db.get(Analysis, aid).created_at -= 31 * DAY
    worker.cleanup()
    assert client.get(API + "/analyses/" + aid).status_code == 404
    assert not list(database.config.media.iterdir())
    with database.session() as db:
        assert not db.scalar(select(func.count(Report.id)))


def test_asset_missing_and_model_mismatch(tmp_path):
    cfg = settings({"AGENT_DATA_ROOT": str(tmp_path), "POSE_MODEL_PATH": str(tmp_path / "bad.task")})
    assert not cfg.pose_ready
    cfg.pose_file.write_bytes(b"damaged")
    assert not cfg.pose_ready
    assert cfg.available_skills() == []


def test_official_pose_fixture_if_available(database):
    source = ROOT.parent / ".venv/mp-pose-fixture.jpg"
    if not source.exists() or not database.config.pose_ready:
        pytest.skip("Optional local MediaPipe pose.jpg not installed")
    data = source.read_bytes()
    assert (
        hashlib.sha256(data).hexdigest()
        == "c8a830ed683c0276d713dd5aeda28f415f10cd6291972084a40d0d8b934ed62b"
    )
    frames = [Frame(t, data, 200, 1000, 667) for t in range(0, 1800, 200)]
    rows = track(frames, database.config)
    assert all(
        r.measured and set(r.angles) == {"left_knee", "right_knee", "left_hip", "right_hip"} for r in rows
    )
    assert rows[0].angles["left_knee"] > rows[0].angles["right_knee"] + 30
    with pytest.raises(Reshoot, match="静止"):
        select_windows(rows)


def test_bad_payload_and_private_fields(client):
    r = client.post(
        API + "/plans",
        content=b'{"goals":"private", "bad_key":123}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 422 and "private" not in r.text
    assert r.headers["cache-control"] == "private, no-store"
    x = client.post(API + "/analyses", content=b"x", headers={"Content-Length": str(51 * 1024 * 1024)})
    assert x.status_code == 413


def test_session_revocation_immediate(database, client):
    with database.write() as db:
        db.scalar(select(GuestSession)).revoked_at = time.time()
    assert client.get(API + "/capabilities").status_code == 401


def test_private_state_not_in_model_list_or_openapi(api, client):
    capabilities = client.get(API + "/capabilities").json()
    assert "offline-only" not in str(capabilities)
    assert "offline-only" not in str(api.openapi())
    assert api.openapi()["paths"][API + "/analyses/{aid}/report"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"] == {"$ref": "#/components/schemas/CoachReport"}
