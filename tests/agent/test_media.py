import copy
import json
import re

import cv2
import numpy as np
import pytest
from conftest import upload

from coach.config import API, ROOT
from coach.domain.contracts import CoachError
from coach.media.evidence import Evidence, choose
from coach.media.pose import Observation, angle_2d, angles, track
from coach.media.video import Frame, Reshoot, sample_video
from coach.models.evaluator import VALIDATOR, validate_report
from coach.worker import Worker


def movie(path, noise=False):
    v = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (320, 240))
    assert v.isOpened()
    rng = np.random.default_rng(19)
    for _ in range(30):
        image = np.zeros((240, 320, 3), np.uint8)
        if noise:
            image = rng.integers(0, 255, image.shape, dtype=np.uint8)
        v.write(image)
    v.release()
    return path.read_bytes()


def test_black_video_no_cloud(client, database, fake, tmp_path):
    content = movie(tmp_path / "blank.mp4")
    job = upload(client, movie=content).json()
    worker = Worker(database, fake)
    worker.run_once()
    status = client.get(f"{API}/analyses/{job['analysis_id']}").json()
    assert status["status"] == "needs_reshoot" and status["guidance"]
    assert status["report_id"] is None and not fake.calls
    assert not list(tmp_path.rglob("*.jpg"))


def test_bad_video_no_cloud(client, database, fake):
    job = upload(client).json()
    Worker(database, fake).run_once()
    status = client.get(f"{API}/analyses/{job['analysis_id']}").json()
    assert status["status"] == "failed" and status["error"]["code"] == "INVALID_VIDEO"
    assert not fake.calls


def test_real_pose_no_subject(database, tmp_path):
    if not database.config.pose_ready:
        pytest.skip("Install official .task asset for the real inference test")
    path = tmp_path / "noise.mp4"
    movie(path, noise=True)
    frames, duration = sample_video(path)
    assert duration == 3000 and [f.t_ms for f in frames] == list(range(0, 3000, 200))
    results = track(frames, database.config)
    assert not any(r.usable or r.angles for r in results)


def test_geometry_no_defaults():
    def point(x, y):
        return {"x": x, "y": y, "visibility": 0.9}

    assert angles([], 320, 240) == {}
    points = [point(0.1, 0.1), point(0.5, 0.1), point(0.5, 0.8)]
    assert angle_2d(points, (0, 1, 2), 320, 240) == 90
    points[2] = point(0.9, 0.1)
    assert angle_2d(points, (0, 1, 2), 1920, 1080) == 180
    points[2] = point(0.7, 0.5)
    assert angle_2d(points, (0, 1, 2), 200, 100) == 135
    points[2]["visibility"] = 0.1
    assert angle_2d(points, (0, 1, 2), 200, 100) is None
    points[2] = points[1]
    assert angle_2d(points, (0, 1, 2), 200, 100) is None


def test_qualitative_requires_approval_and_redacts_face():
    jpg = cv2.imencode(".jpg", np.full((240, 320, 3), 200, dtype=np.uint8))[1].tobytes()
    rows = [
        Observation(Frame(t, jpg, 70, 320, 240), {}, (0.4, 0.1, 0.7, 0.95), (0.5, 0.15))
        for t in range(0, 2000, 100)
    ]
    with pytest.raises(Reshoot):
        choose(rows, [(0, 2000)], 4000, False, True)
    evidence = choose(rows, [(0, 2000)], 4000, True, True)
    assert evidence.mode == "vision_only" and all("angles_2d_deg" not in r for r in evidence.records)
    assert cv2.imdecode(np.frombuffer(evidence.images[0][1], np.uint8), 1).min() < 100


def test_schema_and_business_rules():
    doc = (ROOT / "docs/agent/coaching.md").read_text(encoding="utf-8")
    sample = json.loads(re.search(r"\x60{3}json\n(.*?)\n\x60{3}", doc, re.DOTALL).group(1))
    VALIDATOR.validate(sample)
    evidence = Evidence(
        sample["duration_ms"],
        sample["mode"],
        sample["pose_coverage"],
        copy.deepcopy(sample["evidence"]),
        [],
    )
    allowed = [sample["findings"][0]["drill"]]
    validate_report(sample, evidence, allowed)
    for modify in [
        lambda d: d["findings"][0]["frame_ids"].append("invented"),
        lambda d: d["findings"][0]["frame_ids"].reverse(),
        lambda d: d["findings"][0].update(observation="脚底压力为80%"),
        lambda d: d["findings"][0].update(frame_ids=["f01", "f01"]),
        lambda d: d["findings"][0]["drill"].update(stop_if=""),
        lambda d: d["evidence"][0].update(t_ms=123456),
        lambda d: d["evidence"][0]["angles_2d_deg"].update(left_knee=181),
        lambda d: d.update(mode="vision_only"),
    ]:
        bad = copy.deepcopy(sample)
        modify(bad)
        with pytest.raises((ValueError, CoachError)):
            validate_report(bad, evidence, allowed)
