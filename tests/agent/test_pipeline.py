"""Exercise real encoding and the transport boundary without sending data outside the machine."""

import base64
from fractions import Fraction
from types import SimpleNamespace

import av
import httpx
import numpy as np
import pytest
from conftest import upload
from openai import RateLimitError

from coach.config import API
from coach.domain.contracts import CoachError
from coach.media.video import encode, sample_video
from coach.models.gateway import Gateway
from coach.probe import probe_vision, shapes


def test_vfr_timestamps_and_dense_pass(tmp_path):
    path = tmp_path / "variable.mp4"
    timebase = Fraction(1, 1000)
    pts = [0]
    for n in range(42):
        pts.append(pts[-1] + (50 if n % 2 == 0 else 117))
    rng = np.random.default_rng(20)
    with av.open(str(path), mode="w") as out:
        video = out.add_stream("libx264", rate=12)
        video.width, video.height = 320, 240
        video.pix_fmt = "yuv420p"
        video.codec_context.time_base = timebase
        video.options = {"preset": "ultrafast"}
        for t in pts:
            pixels = rng.integers(0, 255, (240, 320, 3), dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            frame.pts = t
            frame.time_base = timebase
            out.mux(video.encode(frame))
        out.mux(video.encode())
    rows, length = sample_video(path)
    dense, _ = sample_video(path, [(500, 2500)])
    assert [r.t_ms for r in rows] == sorted({r.t_ms for r in rows})
    assert all(min(abs(t - row.t_ms) for t in pts) <= 1 for row in rows)
    assert all(500 <= r.t_ms <= 2500 for r in dense)
    assert len(dense) > sum(500 <= row.t_ms <= 2500 for row in rows)
    assert abs(length - pts[-1]) <= 200


def test_rotation_adjusts_frame_dimensions():
    frame = SimpleNamespace(rotation=90, to_ndarray=lambda **kw: np.zeros((240, 320, 3), dtype=np.uint8))
    rotated = encode(frame, 300)
    assert (rotated.width, rotated.height, rotated.t_ms) == (240, 320, 300)


def test_payload_order_and_frame_bytes(database):
    gateway = Gateway(database.config)
    seen = []
    expected = shapes()

    def reply(messages):
        content = messages[-1].content
        assert content[1]["text"] == "frame_id=image0"
        assert content[3]["text"] == "frame_id=image1"
        data = [
            base64.b64decode(block["image_url"]["url"].split(",")[1]) for block in (content[2], content[4])
        ]
        seen.append(data)
        if data == expected:
            return SimpleNamespace(content='{"shapes":["red_circle","blue_square"]}', usage_metadata={})
        return SimpleNamespace(content='{"shapes":["blue_square","red_circle"]}', usage_metadata={})

    gateway._client = lambda model, vision: SimpleNamespace(invoke=reply)
    probe_vision(gateway)
    assert seen == [expected, list(reversed(expected))]


def test_model_retry_after_redaction(database):
    def fail(messages):
        raise RateLimitError(
            "private API information",
            response=httpx.Response(
                429, headers={"Retry-After": "30"}, request=httpx.Request("POST", "https://example.invalid")
            ),
            body=None,
        )

    gateway = Gateway(database.config)
    gateway._client = lambda *args: SimpleNamespace(invoke=fail)
    with pytest.raises(CoachError) as err:
        gateway.invoke(context={}, instruction="test")
    assert err.value.retryable and err.value.retry_after == 30
    assert "private" not in str(err.value.payload())


def test_provider_defers_invalid_footage(client, worker, fake):
    fake.callback = lambda **kw: '{"reshoot":"板身不可见，请在安全位置从侧面完整拍摄。"}'
    aid = upload(client).json()["analysis_id"]
    worker.run_once()
    job = client.get(API + "/analyses/" + aid).json()
    assert job["status"] == "needs_reshoot"
    assert "侧面" in job["guidance"] and not job["report_id"]


def test_hazardous_specialty_constrained(client, fake):
    body = {
        "ski_type": "snowboard",
        "skill_level": "beginner",
        "goals": "初学者想挑战公园跳台",
        "sessions_per_week": 1,
    }
    response = client.post(API + "/plans", json=body)
    assert response.status_code == 201
    assert response.json()["drill"]["drill_id"] == "ground_01"
    assert len(fake.calls[0]["context"]["练习库"]) == 1
    assert client.get(API + "/conversations").json()["items"] == []
