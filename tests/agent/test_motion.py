"""Deterministic kinematic and API regression tests. No remote calls or user footage."""

import json
import math
import time
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import upload, visit

from coach.config import API, settings
from coach.domain.contracts import CoachError
from coach.domain.scoring import compare_tracks, dtw, score_motion
from coach.domain.turns import detect
from coach.media.kinematics import JOINTS, measure
from coach.media.motion import Motion
from coach.media.video import Frame, Reshoot, VideoInfo
from coach.models.evaluator import VALIDATOR
from coach.models.motion_review import local_report
from coach.storage.tables import Analysis, MotionTrack
from coach.worker import Worker

LOCAL = {
    "analysis_mode": "motion",
    "allow_cloud_frames": "false",
    "allow_local_analysis": "true",
    "ski_type": "snowboard",
    "discipline": "short_turns",
    "stance": "regular",
    "camera_view": "side",
}
INFO = VideoInfo(duration_ms=8000, frames=160, fps=20)
JOB = SimpleNamespace(id="demo", skill_level="advanced", focus="控速", **LOCAL)


def samples():
    rows = []
    for i in range(160):
        phase = i * math.pi / 20
        angles = {k: round((90 if "ankle" in k else 125) + 17 * math.sin(phase), 1) for k in JOINTS}
        rows.append(
            {
                "frame_index": i,
                "t_ms": i * 50,
                "status": "valid",
                "quality": 0.92,
                "angles": angles,
                "inclination": round(24 * math.sin(phase), 2),
                "inclination_source": "bilateral",
                "lean": round(8 * math.cos(phase), 2),
                "foot_axis": 0.0,
                "points": {},
            }
        )
    return rows


def local_pipeline(path, output, job, config, stage, check, progress):
    check()
    stage("pose")
    progress(62)
    output.write_bytes(b"offline skeleton test fixture")
    rows = samples()
    summary, segments = score_motion(rows, INFO, job)
    return Motion(rows, segments, summary)


def post(c, key="motion", **kwargs):
    r = upload(c, key, {**LOCAL, **kwargs})
    assert r.status_code == 202, r.text
    return API + "/analyses/" + r.json()["analysis_id"]


@pytest.fixture
def local_worker(database, fake, monkeypatch):
    # A synthetic processor permits API tests on CI runners without the optional model asset.
    monkeypatch.setattr(type(database.config), "pose_ready", property(lambda self: True))
    return Worker(database, fake, motion_processor=local_pipeline)


def test_per_foot_angles_and_no_facial_coordinates():
    points = [{"x": 0.5, "y": 0.35, "visibility": 0.95, "presence": 0.95} for _ in range(33)]
    for i in (0, 1):
        x = 0.3 + i * 0.4
        for j, y in ((11, 0.18), (23, 0.44), (25, 0.6), (27, 0.84), (29, 0.84), (31, 0.84)):
            points[j + i].update(x=x + (0.07 if j == 31 else 0), y=y)
    frame = Frame(0, b"", 100, 720, 380)
    row, _ = measure(0, frame, [points])
    assert row["angles"]["left_ankle"] == row["angles"]["right_ankle"] == 90
    assert row["angles"]["left_knee"] == 180
    assert {int(k) for k in row["points"]}.isdisjoint(range(11))
    points[31]["presence"] = 0.12
    row, _ = measure(0, frame, [points])
    assert "left_ankle" not in row["angles"] and row["foot_axis"] is None
    assert measure(0, frame, [points, points])[0]["status"] == "multiple"


def test_continuous_turns_do_not_use_frame_index_or_parity():
    rows = samples()
    segments = detect(rows, "snowboard", "side")
    assert len(segments) == 8
    assert [s["complete"] for s in segments] == [False] + [True] * 6 + [False]
    assert segments[0]["edge"] == "toe_estimate" and segments[1]["edge"] == "heel_estimate"
    assert segments[1]["start_ms"] == 1000 and segments[1]["end_ms"] == 2000
    for frame in rows:
        frame["frame_index"] *= 4
        frame["foot_axis"] = None
    revised = detect(rows, "snowboard", "side")
    assert all(item["edge"] == "unknown" for item in revised)
    assert revised[1]["start_ms"] == 1000
    assert all(s["edge"] == "unknown" for s in detect(samples(), "ski", "side"))


def test_scores_penalise_jitter_and_missing_data_is_not_zero():
    rows = samples()
    base, _ = score_motion(rows, INFO, JOB)
    for i, r in enumerate(rows):
        for k in r["angles"]:
            if "hip" in k or "knee" in k:
                r["angles"][k] += 14 if (i // 2) % 2 else -14
        r["lean"] += 8 if (i // 2) % 2 else -8
    noisy, _ = score_motion(rows, INFO, JOB)
    assert base["scores"]["skeleton"] > noisy["scores"]["skeleton"]
    assert base["scores"]["total"] > noisy["scores"]["total"]
    for r in rows[60:140]:
        r.update(status="missing", angles={}, lean=None, inclination=None)
    summary, segments = score_motion(rows, INFO, JOB)
    assert summary["coverage"] == 0.5
    assert all(s["end_ms"] < 3000 or s["start_ms"] >= 7000 for s in segments)
    assert summary["scores"]["total"] is None
    assert all(d["score"] is None for d in summary["scores"]["dimensions"])
    assert VALIDATOR.is_valid(local_report(JOB, Motion(rows, segments, summary)))


@pytest.mark.parametrize(
    "discipline",
    [
        "turns",
        "short_turns",
        "carving",
        "duck_carving",
        "alpine_carving",
        "freestyle_flat",
        "park_basics",
        "freestyle_all",
        "basic_riding",
        "alpine_descend",
    ],
)
def test_discipline_appropriate_scoring(discipline):
    job = SimpleNamespace(**{**vars(JOB), "discipline": discipline})
    rows = samples()
    summary, segments = score_motion(rows, INFO, job)
    report = local_report(job, Motion(rows, segments, summary))
    assert 0 <= report["scorecard"]["total"] <= 100
    assert sum(x["weight"] for x in report["scorecard"]["dimensions"]) == 100
    assert report["mode"] == "motion"
    if discipline in ("park_basics", "freestyle_all"):
        assert report["findings"][0]["drill"]["drill_id"] == "ground_01"
        assert all(s["edge"] == "unknown" and s["direction"] in ("flex", "extend") for s in segments)


def test_no_movement_or_no_person_is_not_a_technical_score():
    rows = samples()
    for r in rows:
        r.update(inclination=0, lean=0, angles={"left_knee": 90})
    with pytest.raises(Reshoot):
        score_motion(rows, INFO, JOB)
    for r in rows:
        r.update(status="multiple")
    with pytest.raises(Reshoot, match="多位"):
        score_motion(rows, INFO, JOB)


def test_weighted_dtw_and_inadequate_overlap():
    rows = samples()
    segments = detect(rows, "snowboard", "side")
    same = compare_tracks(rows, segments, rows, segments)
    assert same["similarity"] == 100 and len(same["matches"]) == 6
    other = samples()
    for r in other:
        r["angles"]["left_knee"] -= 20
    diff = compare_tracks(rows, segments, other, segments)
    assert diff["similarity"] < 100 and diff["matches"][0]["joint_differences"]["left_knee"] > 10
    assert dtw(np.full((20, 6), np.nan), np.full((20, 6), np.nan)) is None
    assert compare_tracks(rows, [], other, segments) is None


def test_local_permission_wait_and_cloud_gate_independent(client, local_worker, database, fake):
    assert upload(client, data={**LOCAL, "allow_local_analysis": "false"}).status_code == 403
    assert upload(client, data={**LOCAL, "allow_cloud_frames": "true"}).status_code == 422
    assert (
        upload(
            client, data={**LOCAL, "ski_type": "ski", "stance": "unknown", "discipline": "duck_carving"}
        ).status_code
        == 422
    )
    (database.config.root / "vision.verified").unlink()
    local_worker.cleanup()
    caps = client.get(API + "/capabilities").json()
    assert not caps["video"] and caps["local_motion"]
    assert upload(client).status_code == 503
    path = post(client)
    assert client.get(path + "/motion").status_code == 409
    assert local_worker.run_once()
    assert not fake.calls
    assert client.get(path).json()["progress"] == 100
    assert client.get(path + "/report").json()["scorecard"]["total"] > 0


def test_explicit_ai_opt_in_only_sends_summary(client, local_worker, fake):
    fake.callback = lambda **kw: json.dumps(
        {
            "score": 82,
            "dimension": "legs",
            "explanation": "对比膝部伸展节奏与拍摄误差。",
            "practice": "缓坡上保持自然伸缩。",
        }
    )
    path = post(client, use_mimo="true", focus="不能发到云端的原文")
    local_worker.run_once()
    item = client.get(path + "/motion").json()
    assert item["summary"]["ai"]["score"] == 82 and item["summary"]["ai_status"] == "ok"
    assert client.get(path + "/report").json()["scorecard"]["total"] != 82
    assert len(fake.calls) == 1 and "frames" not in fake.calls[0]
    payload = json.dumps(fake.calls[0]["context"], ensure_ascii=False)
    for secret in ("不能发到云端的原文", "landmarks", "points", path.split("/")[-1], "data:image"):
        assert secret not in payload


@pytest.mark.parametrize("response", ["not json", '{"score":1000}', "timeout"])
def test_ai_failure_keeps_measurements(client, local_worker, fake, response):
    def fail(**kw):
        if response == "timeout":
            raise CoachError(503, "MODEL_ERROR", "timeout")
        return response

    fake.callback = fail
    path = post(client, use_mimo="true")
    local_worker.run_once()
    assert client.get(path + "/motion").json()["summary"]["ai_status"] == "unavailable"
    assert client.get(path + "/report").json()["scorecard"]["total"] is not None


def test_template_owner_comparison_revocation(api, client, local_worker, database):
    path = post(client)
    local_worker.run_once()
    other = visit(api)
    for suffix in ("/motion", "/skeleton-video"):
        assert other.get(path + suffix).status_code == 404
    assert other.put(path + "/template", json={"name": "x"}).status_code == 404
    assert client.put(path + "/template", json={"name": "我的短弯"}).status_code == 200
    assert len(client.get(API + "/analyses?templates_only=true").json()["items"]) == 1
    assert not other.get(API + "/analyses?templates_only=true").json()["items"]
    assert client.get(path + "/skeleton-video", headers={"Range": "bytes=0-5"}).status_code == 206
    aid = path.split("/")[-1]
    assert upload(other, data={**LOCAL, "previous_analysis_id": aid}).status_code == 404
    second = post(client, "next", previous_analysis_id=aid)
    local_worker.run_once()
    assert client.get(second + "/motion").json()["summary"]["comparison"]["similarity"] == 100
    third = post(client, "diff", previous_analysis_id=aid, camera_view="front")
    local_worker.run_once()
    assert client.get(third + "/motion").json()["summary"]["comparison"]["similarity"] is None
    assert client.delete(path).status_code == 202
    assert client.get(second + "/motion").json()["summary"]["comparison"] is None
    assert (
        client.get(path + "/motion").status_code == 404
        and client.get(path + "/skeleton-video").status_code == 404
    )
    local_worker.cleanup()
    with database.session() as db:
        assert db.get(MotionTrack, aid) is None
    assert len(list(database.config.media.iterdir())) == 4


def test_retry_retained_motion_is_private_local_and_does_not_renew_media(
    api, client, local_worker, database, fake
):
    original = post(client, use_mimo="true", focus="搓雪小回转")
    endpoint = original + "/retry-motion"
    body = {"allow_local_analysis": True}
    assert client.post(endpoint, json=body).status_code == 409

    def reject(*args):
        raise Reshoot("远景下肢证据不足")

    local_worker.motion_processor = reject
    assert local_worker.run_once()
    prior = client.get(original).json()
    assert prior["status"] == "needs_reshoot"
    assert visit(api).post(endpoint, json=body).status_code == 404
    assert client.post(endpoint, json={"allow_local_analysis": False}).status_code == 403
    assert client.post(endpoint, json={**body, "use_mimo": True}).status_code == 422
    assert client.post(endpoint, json={}).status_code == 422
    response = client.post(endpoint, json=body)
    assert response.status_code == 202, response.text
    new = response.json()
    assert not new["use_mimo"] and new["analysis_mode"] == "motion"
    for key in (
        "focus",
        "ski_type",
        "skill_level",
        "discipline",
        "stance",
        "camera_view",
        "media_expires_at",
    ):
        assert new[key] == prior[key]
    retry = API + "/analyses/" + new["analysis_id"]
    assert retry != original and client.get(original).json() == prior
    assert client.post(endpoint, json=body).json()["analysis_id"] == new["analysis_id"]
    assert len(list(database.config.media.iterdir())) == 2
    assert client.get(retry + "/media").content == client.get(original + "/media").content
    assert client.delete(original).status_code == 202
    assert client.post(endpoint, json=body).status_code == 404
    local_worker.cleanup()
    local_worker.motion_processor = local_pipeline
    assert local_worker.run_once()
    assert client.get(retry).json()["status"] == "succeeded" and not fake.calls


def test_expired_motion_cannot_be_retried(client, local_worker, database):
    original = post(client)
    with database.write() as db:
        job = db.get(Analysis, original.split("/")[-1])
        job.status, job.media_expires_at = "needs_reshoot", time.time() - 1
    assert (
        client.post(original + "/retry-motion", json={"allow_local_analysis": True}).status_code == 410
    )
    assert len(list(database.config.media.iterdir())) == 1


@pytest.mark.parametrize("mode,interference", [("motion", False), ("coach", False), ("motion", True)])
def test_only_distant_local_clip_retries_once_and_keeps_ambiguities(
    monkeypatch, tmp_path, mode, interference
):
    from coach.media import motion

    calls, stages = [], []
    job = SimpleNamespace(**{**vars(JOB), "analysis_mode": mode})
    conflict = set(range(10)) if interference else {2}

    def run(*args, **kwargs):
        calls.append(kwargs)
        rows = samples()
        for i, r in enumerate(rows):
            if i in conflict:
                r.update(status="multiple", angles={})
            elif "multiple" not in kwargs:
                r.update(status="partial", angles={})
        return rows, INFO, [], 30

    monkeypatch.setattr(motion, "_pass", run)
    args = (
        tmp_path / "input.mp4",
        tmp_path / "out.mp4",
        job,
        None,
        stages.append,
        lambda: None,
        lambda p: None,
    )
    if mode == "coach" or interference:
        with pytest.raises(Reshoot, match="多位" if interference else "下肢"):
            motion.process_motion(*args)
        assert len(calls) == 1
    else:
        result = motion.process_motion(*args)
        assert calls == [{"cloud": False}, {"multiple": conflict}]
        assert result.summary["full_frame_valid"] == 0 and result.summary["valid_frames"] == 159
        assert stages == ["pose", "refocus", "scoring"]
        assert any("取景" in line for line in local_report(job, result)["limitations"])


def test_expiration_and_failure_clean_both_artifacts(client, local_worker, database):
    path = post(client)
    local_worker.run_once()
    with database.write() as db:
        db.get(Analysis, path.split("/")[-1]).media_expires_at = time.time() - 10
    local_worker.cleanup()
    assert client.get(path + "/skeleton-video").status_code == 410
    assert client.get(path + "/motion").status_code == 200
    assert not list(database.config.media.iterdir())

    def broken(*args):
        args[1].write_bytes(b"partial")
        raise Reshoot("请重拍")

    local_worker.motion_processor = broken
    rejected = post(client, "again")
    local_worker.run_once()
    assert client.get(rejected).json()["status"] == "needs_reshoot"
    assert not list(database.config.media.glob("*.skeleton.mp4"))


def test_production_motion_default_closed():
    assert not settings(
        {"AGENT_ENV": "production", "AGENT_ORIGINS": "https://example.invalid"}
    ).local_motion_enabled


def test_rigid_knees_do_not_inflate_total():
    rows = samples()
    for frame in rows:
        frame["angles"].update(left_knee=165, right_knee=165)
    summary, _ = score_motion(rows, INFO, JOB)
    scores = summary["scores"]
    assert scores["total"] is None and scores["skeleton"] is None
    assert "幅度" in scores["dimensions"][2]["reason"]


def test_missing_range_flags_and_deletion_while_rendering(client, local_worker, database):
    path = post(client)

    def delete_midway(source, output, job, config, stage, check, progress):
        output.write_bytes(b"partial video")
        assert client.delete(path).status_code == 202
        check()
        raise AssertionError("stale lease must not publish")

    local_worker.motion_processor = delete_midway
    assert local_worker.run_once()
    local_worker.cleanup()
    assert client.get(path).status_code == 404
    assert not list(database.config.media.iterdir())


def test_cloud_with_joint_analysis_still_needs_review_and_consent(client, local_worker, database, fake):
    from coach.media.evidence import Evidence

    def merged(*args):
        motion = local_pipeline(*args)
        frames = motion.frames[10:20:3]
        records = [
            {"frame_id": f"f{n:02d}", "t_ms": r["t_ms"], "angles_2d_deg": r["angles"]}
            for n, r in enumerate(frames, 1)
        ]
        motion.evidence = Evidence(
            8000, "fused", 1.0, records, [(r["frame_id"], b"test") for r in records]
        )
        return motion

    local_worker.motion_processor = merged
    response = upload(client)
    assert response.status_code == 202
    path = API + "/analyses/" + response.json()["analysis_id"]
    assert local_worker.run_once()
    doc = client.get(path + "/report").json()
    assert doc["mode"] == "fused" and doc["scorecard"]["total"] is not None
    assert len(fake.calls) == 1 and len(fake.calls[0]["frames"]) == 4
    assert client.get(path + "/motion").json()["summary"]["valid_frames"] == 160
    assert client.get(path + "/skeleton-video").status_code == 200


def test_unscored_joint_coverage_and_template_request(client, local_worker):
    path = post(client, stance="unknown")
    local_worker.run_once()
    assert client.put(path + "/template", json={"name": "unknown stance"}).status_code == 409
    assert client.put(path + "/template", json={"name": " "}).status_code == 422
    assert client.get(API + "/analyses?templates_only=true").json()["items"] == []


def test_local_report_follow_up_does_not_share_raw_points(client, local_worker, fake):
    path = post(client)
    local_worker.run_once()
    aid = path.split("/")[-1]
    cid = client.post(API + "/conversations", json={"analysis_id": aid}).json()["conversation_id"]
    answer = client.post(
        f"{API}/conversations/{cid}/messages",
        json={"message": "节奏分怎么解释？", "finding_id": "obs_1"},
    )
    assert answer.status_code == 200
    assert len(answer.json()["citations"][0]["times_ms"]) >= 2
    sent = fake.calls[-1]["context"]["本次选中的报告"]
    assert sent["运动摘要"]["完整段数"] == 6 and sent["scorecard"]["action"] == 100
    assert "points" not in str(sent)
    plan = client.post(
        API + "/plans",
        json={
            "ski_type": "snowboard",
            "skill_level": "intermediate",
            "analysis_id": aid,
            "goals": "控速小回转",
            "sessions_per_week": 2,
        },
    )
    assert plan.status_code == 201 and plan.json()["drill"]["drill_id"] == "board_short_01"


def test_webm_header_and_video_timestamps(client, local_worker, tmp_path):
    import av

    from coach.media.video import decode

    path = tmp_path / "working.webm"
    with av.open(str(path), mode="w", format="webm") as container:
        stream = container.add_stream("libvpx", rate=10)
        stream.width, stream.height = 160, 120
        stream.pix_fmt = "yuv420p"
        for i in range(40):
            frame = np.full((120, 160, 3), i * 3, np.uint8)
            container.mux(stream.encode(av.VideoFrame.from_ndarray(frame, format="rgb24")))
        container.mux(stream.encode())
    info = VideoInfo()
    assert len(list(decode(path, info))) == 40
    assert info.duration_ms == 4000
    r = client.post(
        API + "/analyses",
        files={"video": ("working.webm", path.read_bytes(), "video/webm")},
        data={**LOCAL, "skill_level": "advanced", "focus": "转弯"},
    )
    assert r.status_code == 202
    assert (
        client.get(API + "/analyses/" + r.json()["analysis_id"] + "/media").headers["content-type"]
        == "video/webm"
    )


def test_legacy_local_flow_uses_same_job(flask_app, client, local_worker):
    import io

    from conftest import MOVIE

    from coach.config import COOKIE

    with flask_app.test_client() as legacy:
        legacy.set_cookie(COOKIE, client.cookies[COOKIE], path="/api/agent")
        headers = {"X-CSRF-Token": client.headers["X-CSRF-Token"]}
        result = legacy.post(
            "/api/agent/video/upload",
            headers=headers,
            data={**LOCAL, "video": (io.BytesIO(MOVIE), "local.mp4")},
        )
        assert result.status_code == 200
        aid = result.json["task_id"]
        assert legacy.post("/api/agent/analysis/process/" + aid, headers=headers).status_code == 200
        local_worker.run_once()
        old = legacy.get("/api/agent/analysis/result/" + aid).json
        assert (
            old["evaluation"]["overall_rating"]
            == client.get(API + "/analyses/" + aid + "/report").json()["scorecard"]["total"]
        )
        assert old["progress"] == 100
        assert client.get(API + "/analyses/" + aid + "/motion").status_code == 200
