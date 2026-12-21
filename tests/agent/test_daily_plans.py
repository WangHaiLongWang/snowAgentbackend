"""Goal-only planning, daily gates and compatibility. No external model traffic."""

import json
from types import SimpleNamespace

import pytest
from conftest import LocalReplies, visit
from sqlalchemy import select

from coach.config import API
from coach.domain.contracts import CoachError
from coach.services.plans import plan_model, plan_text
from coach.storage.tables import Plan, Profile

PLANS = API + "/plans"
GOAL = {"goals": "想学单板搓雪小回转"}


def test_goal_alone_selects_mimo_and_preserves_model_authored_days(client, fake, database):
    response = client.post(PLANS, json=GOAL)
    assert response.status_code == 201, response.text
    p = response.json()
    assert p["ski_type"] == "snowboard" and p["model"].startswith("mimo-")
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["model"] == p["model"] and call["training"]
    assert call["context"]["学习目标"] == GOAL["goals"]
    assert "frames" not in call and "学员自述水平" not in call["context"]
    assert all(x not in str(call["context"]) for x in ("sessions_per_week", "minutes_per_session"))
    assert "训练日" in call["instruction"] and "readiness_test" in call["instruction"]
    assert p["completed_days"] == []
    assert len(p["days"]) == len(p["sessions"]) == 2
    raw = json.loads(LocalReplies().invoke(**call))
    for i, day in enumerate(p["days"], 1):
        assert day["day"] == i
        assert {k: day[k] for k in raw["days"][i - 1]} == raw["days"][i - 1]
        assert day["success_criterion"] in plan_text(p) and day["warning"] in plan_text(p)
    assert p["days"][0]["drill_id"] != p["days"][1]["drill_id"]
    assert client.post(PLANS, json=GOAL).json()["plan_id"] == p["plan_id"]
    assert len(fake.calls) == 1
    with database.session() as db:
        assert db.scalar(select(Profile)).level == "unknown"


def test_daily_order_feedback_and_revision(client, api, fake):
    p = client.post(PLANS, json=GOAL).json()
    url = PLANS + "/" + p["plan_id"]
    first, second = p["days"]

    def log(day, n, key):
        return client.post(
            url + "/check-ins",
            headers={"Idempotency-Key": key},
            json={"drill_id": day["drill_id"], "attempts": 1, "successes": n, "notes": "试做"},
        )

    assert log(second, 1, "early").status_code == 422
    assert log(first, 0, "try").status_code == 201
    assert client.get(url).json()["completed_days"] == []
    assert log(second, 1, "early").status_code == 422
    assert log(first, 1, "passed").status_code == 201
    assert client.get(url).json()["completed_days"] == [1]
    assert log(second, 1, "second").status_code == 201
    assert client.get(url).json()["completed_days"] == [1, 2]
    assert visit(api).get(url).status_code == 404
    next_plan = client.post(
        PLANS,
        headers={"Idempotency-Key": "again"},
        json={
            "goals": "把弯做圆",
            "previous_plan_id": p["plan_id"],
        },
    ).json()
    assert next_plan["version"] == 2 and next_plan["completed_days"] == []
    assert len(fake.calls) == 2
    context = fake.calls[-1]["context"]
    assert context["上次自测通过的训练日"] == [1, 2]
    assert len(context["此前打卡"]) == 3 and len(context["上次练习"]) == 2
    assert p["plan_id"] not in json.dumps(context)


@pytest.mark.parametrize(
    "flaw", ["no_days", "missing_gate", "unsafe", "wrong_board", "delay", "repeat", "bad_id"]
)
def test_invalid_mimo_output_is_not_replaced_with_a_template(client, fake, database, flaw):
    def broken(**call):
        raw = json.loads(LocalReplies().invoke(**call))
        day = raw["days"][1]
        if flaw == "no_days":
            raw["days"] = []
        if flaw == "missing_gate":
            day.pop("readiness_test")
        if flaw == "unsafe":
            day["steps"][1] = "建议直接尝试空翻"
        if flaw == "wrong_board":
            raw["ski_type"] = "ski"
        if flaw == "delay":
            day["stop_if"] = "连续两次失控时停止"
        if flaw == "repeat":
            day["title"] = raw["days"][0]["title"]
        if flaw == "bad_id":
            raw["drill_id"] = "other"
        return json.dumps(raw)

    fake.callback = broken
    response = client.post(PLANS, json=GOAL)
    assert response.status_code == 502 and response.json()["error"]["code"] == "PLAN_INVALID"
    with database.session() as db:
        assert db.scalar(select(Plan)) is None
    fake.callback = None
    assert client.post(PLANS, json=GOAL).status_code == 201


def test_no_other_model_or_silent_fallback():
    with pytest.raises(CoachError) as exc:
        plan_model(SimpleNamespace(models=("other-model",), text_ready=True))
    assert exc.value.status == 503


def test_conflicting_board_does_not_call_mimo_or_modify_existing_plan(client, fake):
    p = client.post(PLANS, json=GOAL).json()
    response = client.post(
        PLANS,
        json={"goals": "双板平行式", "previous_plan_id": p["plan_id"]},
        headers={"Idempotency-Key": "different"},
    )
    assert response.status_code == 422
    assert len(fake.calls) == 1
    assert client.get(PLANS + "/" + p["plan_id"]).json() == p


def test_trimmed_goal_is_required_and_legacy_time_is_not_an_instruction(client, fake):
    assert client.post(PLANS, json={"goals": "  "}).status_code == 422
    assert not fake.calls
    response = client.post(
        PLANS, json={"goals": "练习双板转弯", "sessions_per_week": 7, "minutes_per_session": 180}
    )
    assert response.status_code == 201
    assert len(response.json()["days"]) == 2
    context = fake.calls[-1]["context"]
    assert context["指定板型"] == "ski"
    assert "sessions_per_week" not in str(context) and "minutes_per_session" not in str(context)


def test_no_practice_in_park_for_ground_only_plans(client, fake):
    def unsafe(**call):
        data = json.loads(LocalReplies().invoke(**call))
        data["days"][1]["steps"][0] = "进入跳台开始练习"
        return json.dumps(data)

    fake.callback = unsafe
    assert client.post(PLANS, json={"goals": "想学单板公园"}).status_code == 502
    assert fake.calls[0]["context"]["仅限地面准备"]


def test_legacy_plan_still_readable_and_checkable(client, database):
    p = client.post(PLANS, json=GOAL).json()
    with database.write() as db:
        row = db.get(Plan, p["plan_id"])
        old = {k: v for k, v in row.document.items() if k not in ("days", "model")}
        old.update(
            skill_level="intermediate",
            sessions_per_week=2,
            minutes_per_session=30,
            sessions=["旧版安排"],
        )
        row.document = old
    url = PLANS + "/" + p["plan_id"]
    old = client.get(url).json()
    assert not old["days"] and "旧版安排" in plan_text(old)
    assert (
        client.post(
            url + "/check-ins",
            json={
                "drill_id": p["drill"]["drill_id"],
                "attempts": 2,
                "successes": 1,
            },
        ).status_code
        == 201
    )
