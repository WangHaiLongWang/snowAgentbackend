"""Per-job MediaPipe Tasks tracking and geometry in pixel coordinates."""

import math
from contextlib import contextmanager
from dataclasses import dataclass, field

import cv2

from coach.domain.contracts import CoachError
from coach.media.video import Frame, Reshoot

MIN_BODY_PIXELS = 90
MIN_BODY_FRACTION = 0.18

JOINTS = {
    "left_knee": (23, 25, 27),
    "right_knee": (24, 26, 28),
    "left_hip": (11, 23, 25),
    "right_hip": (12, 24, 26),
}


def angle_2d(points, indices, width, height):
    def xy(p):
        if not (p.get("visibility", 0) >= 0.6 and p.get("presence", 1) >= 0.6) or not all(
            math.isfinite(p[k]) and 0 <= p[k] <= 1 for k in ("x", "y")
        ):
            raise ValueError
        return p["x"] * width, p["y"] * height

    try:
        a, b, c = [xy(points[i]) for i in indices]
    except (KeyError, TypeError, IndexError, ValueError):
        return None
    u, v = (a[0] - b[0], a[1] - b[1]), (c[0] - b[0], c[1] - b[1])
    norm = math.hypot(*u) * math.hypot(*v)
    if not math.isfinite(norm) or norm < 1e-8:
        return None
    cosine = (u[0] * v[0] + u[1] * v[1]) / norm
    return round(math.degrees(math.acos(max(-1, min(1, cosine)))), 1)


def angles(points, width, height):
    return {
        name: val
        for name, ids in JOINTS.items()
        if (val := angle_2d(points, ids, width, height)) is not None
    }


@dataclass
class Observation:
    frame: Frame
    angles: dict = field(default_factory=dict)
    box: tuple | None = None
    head: tuple | None = None

    @property
    def usable(self):
        return bool(self.box and self.head and self.frame.sharpness >= 12)

    @property
    def measured(self):
        return self.usable and any(k.endswith("_knee") for k in self.angles)


def too_small(span, height):
    return span < MIN_BODY_FRACTION or span * height < MIN_BODY_PIXELS


def observation(frame, points):
    row = Observation(frame)
    if len(points) < 33:
        return row
    seen = [
        p
        for p in points
        if p["visibility"] >= 0.6 and p["presence"] >= 0.6 and 0 <= p["x"] <= 1 and 0 <= p["y"] <= 1
    ]
    head = [p for p in points[:11] if p in seen]
    if not head or not any(points[i] in seen for i in (27, 28, 29, 30, 31, 32)):
        return row
    xs, ys = [p["x"] for p in seen], [p["y"] for p in seen]
    height = max(ys) - min(ys)
    if too_small(height, frame.height):
        return row
    row.box = (min(xs), min(ys), max(xs), max(ys))
    row.head = (sum(p["x"] for p in head) / len(head), sum(p["y"] for p in head) / len(head))
    row.angles = angles(points, frame.width, frame.height)
    return row


@contextmanager
def pose_session(config, *, independent=False):
    if not config.pose_ready:
        raise CoachError(503, "POSE_UNAVAILABLE", "姿态模型资源不可用，请联系服务维护人员")
    try:
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision

        options = vision.PoseLandmarkerOptions(
            base_options=BaseOptions(model_asset_path=str(config.pose_file)),
            # A moving crop changes coordinate systems. Never propagate a previous
            # pose in the old crop into the current measurement.
            running_mode=vision.RunningMode.IMAGE if independent else vision.RunningMode.VIDEO,
            num_poses=3,
            min_pose_detection_confidence=0.5,
            min_tracking_confidence=0.5,
        )
        with vision.PoseLandmarker.create_from_options(options) as tracker:

            def detect(image, t_ms):
                rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
                frame = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                result = tracker.detect(frame) if independent else tracker.detect_for_video(frame, t_ms)
                return [
                    [
                        {"x": p.x, "y": p.y, "visibility": p.visibility or 0, "presence": p.presence or 0}
                        for p in pose
                    ]
                    for pose in result.pose_landmarks
                ]

            yield detect
    except (ImportError, RuntimeError) as exc:
        raise CoachError(503, "POSE_UNAVAILABLE", "姿态分析服务暂不可用") from exc


def track(frames, config, check=lambda: None):
    out = []
    with pose_session(config) as detect:
        for i, frame in enumerate(frames):
            if i % 20 == 0:
                check()
            poses = detect(frame.image(), frame.t_ms) if frame.sharpness >= 12 else []
            if len(poses) > 1:
                raise Reshoot("画面包含多位滑行者。请裁剪为单人片段，避免人物交叉。")
            out.append(observation(frame, poses[0] if poses else []))
    return out


def person_boxes(frames, check=lambda: None):
    """Conservative offline eligibility check for independently approved vision-only skills."""
    hog = cv2.HOGDescriptor()
    hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
    out = []
    for i, frame in enumerate(frames):
        if i % 10 == 0:
            check()
        row = Observation(frame)
        out.append(row)
        if frame.sharpness < 12 or frame.height < 128 or frame.width < 64:
            continue
        boxes, _ = hog.detectMultiScale(frame.image(), winStride=(8, 8), padding=(8, 8))
        if len(boxes) > 1:
            raise Reshoot("检测到多人，请重新裁剪为单人滑行片段。")
        if len(boxes) == 1:
            x, y, w, h = [int(i) for i in boxes[0]]
            row.box = (x / frame.width, y / frame.height, (x + w) / frame.width, (y + h) / frame.height)
            row.head = ((x + w / 2) / frame.width, (y + h / 8) / frame.height)
    return out
