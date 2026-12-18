from conftest import visit
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from coach.api.main import create_app
from coach.config import API, COOKIE
from coach.domain.contracts import CoachError
from coach.migrate import upgrade
from coach.storage.database import Database
from coach.storage.tables import Message, Plan


def messages(c):
    cid = c.post(API + "/conversations", json={}).json()["conversation_id"]
    return f"{API}/conversations/{cid}/messages"


def test_history_replay_clear_and_restart(api, client, database, fake):
    url = messages(client)
    for key in ("one", "one", "two"):
        r = client.post(url, headers={"Idempotency-Key": key}, json={"message": key})
        assert r.status_code == 200
    assert len(fake.calls) == 2
    assert len(fake.calls[1]["context"]["近期对话"]) == 2
    r = client.post(url, headers={"Idempotency-Key": "two"}, json={"message": "other"})
    assert r.status_code == 409
    assert client.get(url).status_code == 200
    other = visit(api)
    assert other.get(url).status_code == other.delete(url).status_code == 404
    db2 = Database(database.config)
    upgrade(db2)
    with TestClient(create_app(db2, fake)) as c:
        c.cookies.update(client.cookies)
        rows = c.get(url).json()["items"]
        assert [m["role"] for m in rows] == ["user", "assistant"] * 2
        assert [m["seq"] for m in rows] == [1, 2, 3, 4]
        batch = c.get(url, params={"limit": 2}).json()
        assert [r["seq"] for r in batch["items"]] == [3, 4]
        assert len(c.get(url, params={"cursor": batch["next_cursor"]}).json()["items"]) == 2
    db2.engine.dispose()
    assert client.delete(url).status_code == 204
    assert client.get(url).json()["items"] == []


def test_anonymous_session_boundaries(api, client):
    assert TestClient(api).get(API + "/plans").status_code == 401
    assert client.post(API + "/sessions/guest").status_code == 200
    assert (
        client.post(
            API + "/conversations", headers={"Origin": "https://example.invalid"}, json={}
        ).status_code
        == 403
    )
    assert client.post(API + "/conversations", headers={"X-CSRF-Token": ""}, json={}).status_code == 403
    assert client.get(API + "/capabilities").json()["text"]
    assert client.post(API + "/conversations", json={"user_id": "default"}).status_code == 422
    url = messages(client)
    assert client.post(url, json={"message": "  "}).status_code == 422
    assert client.post(url, json={"message": "hi", "model": "qianwen"}).status_code == 400


def test_error_is_not_memory_or_plan(client, fake, database):
    def fail(**kw):
        raise CoachError(503, "MODEL_ERROR", "未能完成")

    fake.callback = fail
    url = messages(client)
    assert client.post(url, json={"message": "hi"}).status_code == 503
    assert client.get(url).json()["items"] == []
    payload = {"ski_type": "ski", "skill_level": "advanced", "sessions_per_week": 1, "goals": "换刃"}
    assert client.post(API + "/plans", json=payload).status_code == 503
    with database.session() as db:
        assert not db.scalar(select(func.count(Plan.id)))
    fake.callback = None
    assert client.post(url, json={"message": "hi"}).status_code == 200


def test_clear_during_inference(client, fake):
    url = messages(client)

    def reply(**kwargs):
        assert client.delete(url).status_code == 204
        return "迟到的回答"

    fake.callback = reply
    assert client.post(url, json={"message": "hi"}).status_code == 409
    assert client.get(url).json()["items"] == []


def test_legacy_uses_same_identity(flask_app, client, api):
    with flask_app.test_client() as c:
        c.set_cookie(COOKIE, client.cookies[COOKIE], path="/api/agent")
        h = {"X-CSRF-Token": client.headers["X-CSRF-Token"]}
        assert c.post("/api/agent/chat/message", json={"message": "hey"}).status_code == 403
        assert (
            c.post(
                "/api/agent/chat/message", headers=h, json={"message": "hey", "llm_provider": "qianwen"}
            ).status_code
            == 400
        )
        r = c.post(
            "/api/agent/chat/message", headers=h, json={"user_id": "not-an-owner", "message": "你好"}
        )
        assert r.status_code == 200
        cid = r.json["conversation_id"]
        assert len(c.get("/api/agent/chat/history/any").json["history"]) == 2
        assert len(client.get(f"{API}/conversations/{cid}/messages").json()["items"]) == 2
        assert visit(api).get(f"{API}/conversations/{cid}/messages").status_code == 404
        assert c.post("/api/agent/chat/clear/any", headers=h).status_code == 200
        assert not client.get(f"{API}/conversations/{cid}/messages").json()["items"]
        for route in ("weather", "map", "slopes"):
            assert c.get("/api/resort/beidahu/" + route).status_code == 200


def test_plan_generation_and_feedback(client, database, api):
    plans = API + "/plans"
    data = {"ski_type": "snowboard", "skill_level": "beginner", "sessions_per_week": 2, "goals": "低速侧滑"}
    r = client.post(plans, json=data)
    assert r.status_code == 201
    doc = r.json()
    assert doc["source"] == "self_report" and len(doc["sessions"]) == 2
    assert client.post(plans, json=data).json()["plan_id"] == doc["plan_id"]
    pid = doc["plan_id"]
    path = f"{plans}/{pid}"
    assert visit(api).get(path).status_code == 404
    check = {"drill_id": doc["drill"]["drill_id"], "attempts": 4, "successes": 3}
    assert client.post(path + "/check-ins", json={**check, "successes": 5}).status_code == 422
    assert client.post(path + "/check-ins", json={**check, "drill_id": "other"}).status_code == 422
    assert client.post(path + "/check-ins", json=check).status_code == 201
    assert client.post(path + "/check-ins", json=check).status_code == 201
    assert len(client.get(path).json()["check_ins"]) == 1
    r = client.post(plans, json={**data, "previous_plan_id": pid}, headers={"Idempotency-Key": "next"})
    assert r.json()["version"] == 2
    with database.session() as db:
        assert not db.scalar(select(func.count(Message.id)))
