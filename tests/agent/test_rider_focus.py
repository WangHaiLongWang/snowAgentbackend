"""No user media required. Exercise real component selection and the native-pixel gate."""

import av
import numpy as np
import pytest

from coach.media.focus import Crop, RiderFocus
from coach.media.motion import _focused_frame
from coach.media.video import prepare


def snow(*centers, height=150):
    image = np.full((960, 540, 3), 190, dtype=np.uint8)
    for x in centers:
        image[480 - height // 2 : 480 + height // 2, x - 34 : x + 34] = 35
    return image


def pose(start, stop):
    pts = [{"x": 0.5, "y": start, "visibility": 0.95, "presence": 0.95} for _ in range(33)]
    for i in (0, 1):
        for j, fraction in ((11, 0.2), (23, 0.5), (25, 0.75), (27, 1), (29, 1), (31, 1)):
            pts[j + i].update(x=0.48 + 0.04 * i, y=start + (stop - start) * fraction)
    return [pts]


def test_crop_preserves_native_pixels_and_original_coordinates():
    frame = snow(270)
    tracker = RiderFocus()
    crop, error = tracker.locate(frame, 0)
    assert not error and 260 <= crop.size <= 330
    image = crop.extract(frame)
    detector_pixels, sharpness = prepare(image)
    assert sharpness >= 12 and image.shape == detector_pixels.shape
    assert np.shares_memory(detector_pixels, frame)
    points = {"23": [0.5, 0.25, 0.9]}
    Crop(100, 240, 300).restore(points, 540, 960)
    assert points["23"] == pytest.approx([250 / 540, 315 / 960, 0.9], abs=1e-5)


def test_no_lock_on_empty_tiny_ambiguous_or_clipped_subjects():
    for raw in (snow(), snow(270, height=56), snow(10), np.zeros_like(snow(270))):
        assert RiderFocus().locate(raw, 0) == (None, "missing")
    assert RiderFocus().locate(snow(190, 350), 0) == (None, "multiple")


def test_unsuccessful_refocus_explains_both_attempts_and_thresholds(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from coach.media import motion
    from coach.media.video import Reshoot, VideoInfo

    seen = []

    def sparse(*args, **kwargs):
        seen.append(kwargs)
        rows = [{"t_ms": i * 100, "status": "partial"} for i in range(40)]
        return rows, VideoInfo(duration_ms=4000, frames=40, fps=10), [], 35

    monkeypatch.setattr(motion, "_pass", sparse)
    with pytest.raises(Reshoot, match="全画面仅有 0 帧可测.*自动取景.*40 帧.*10 帧.*35%"):
        motion.process_motion(
            tmp_path / "ride.mp4",
            tmp_path / "out.mp4",
            SimpleNamespace(analysis_mode="motion"),
            None,
            lambda s: None,
            lambda: None,
            lambda p: None,
        )
    assert len(seen) == 2


def test_no_switch_after_a_jump_or_long_occlusion():
    tracker = RiderFocus()
    assert tracker.locate(snow(250), 0)[0]
    assert tracker.locate(snow(265), 33)[0]
    assert tracker.locate(snow(448), 66) == (None, "missing")
    assert tracker.locate(snow(), 200) == (None, "missing")
    assert tracker.locate(snow(265), 467) == (None, "missing")
    assert tracker.crop is None
    assert tracker.locate(snow(265), 500) == (None, "missing")


def test_no_upscaling_for_measurement_and_no_overriding_multiple():
    source = av.VideoFrame.from_ndarray(snow(270), format="bgr24")
    tracker = RiderFocus()
    seen = []

    def detect(image, t):
        seen.append((image.shape[0], t))
        return pose(0.4, 0.6) if not t else pose(0.25, 0.75)

    painted, row = _focused_frame(source, 0, 0, detect, tracker, set())
    assert seen[0][0] < 400 and painted.shape[:2] == (540, 540)
    assert row["status"] == "partial" and not row["angles"]
    _, row = _focused_frame(source, 1, 33, detect, tracker, {1})
    assert row["status"] == "multiple" and not row["points"] and len(seen) == 1
    _, row = _focused_frame(source, 2, 67, detect, tracker, set())
    assert row["status"] == "valid" and "left_knee" in row["angles"]
    assert row["points"]["27"][1] == pytest.approx(0.58, abs=0.025)
    assert row["frame_index"] == 2 and row["t_ms"] == 67
    assert all(int(k) >= 11 for k in row["points"])
