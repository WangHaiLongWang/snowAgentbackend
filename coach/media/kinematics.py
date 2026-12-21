"""Image-plane measurements from MediaPipe. Never infer load, edge angle or COM."""

import math

import cv2

from coach.media.pose import angle_2d, observation
from coach.media.video import Frame

SIDES = ("left", "right")
JOINTS = tuple(f"{side}_{joint}" for joint in ("ankle", "knee", "hip") for side in SIDES)
BODY = (11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32)
LINKS = (
    (11, 12),
    (23, 24),
    (11, 23),
    (12, 24),
    (11, 13),
    (13, 15),
    (12, 14),
    (14, 16),
    (23, 25),
    (25, 27),
    (27, 29),
    (29, 31),
    (27, 31),
    (24, 26),
    (26, 28),
    (28, 30),
    (30, 32),
    (28, 32),
)
COLORS = ((55, 225, 255), (232, 202, 60))  # Left gold, right cyan, OpenCV BGR.


def usable(p):
    return (
        p.get("visibility", 0) >= 0.6
        and p.get("presence", 1) >= 0.6
        and 0 <= p["x"] <= 1
        and 0 <= p["y"] <= 1
    )


def distance(a, b, w, h):
    return math.hypot((a["x"] - b["x"]) * w, (a["y"] - b["y"]) * h)


def _mid(points, index, w, h):
    a, b = points[index : index + 2]
    if not (usable(a) and usable(b)):
        return None
    return ((a["x"] + b["x"]) * w / 2, (a["y"] + b["y"]) * h / 2)


def _tilt(top, bottom):
    if top is None or bottom is None or math.dist(top, bottom) < 10:
        return None
    return round(math.degrees(math.atan2(top[0] - bottom[0], bottom[1] - top[1])), 1)


def measure(index, frame: Frame, poses):
    """Keep every timestamp, including explicit holes for occlusion or ambiguity."""
    result = {
        "frame_index": index,
        "t_ms": frame.t_ms,
        "angles": {},
        "quality": 0.0,
        "lean": None,
        "inclination": None,
        "inclination_source": None,
        "foot_axis": None,
        "points": {},
        "status": "missing" if frame.sharpness >= 12 else "blurred",
    }
    candidates = [observation(frame, p) for p in poses]
    # A faraway, barely visible bystander must never be used as the tracked subject.
    visible = [(row, points) for row, points in zip(candidates, poses, strict=True) if row.usable]
    if len(poses) > 1:
        result["status"] = "multiple"
        return result, None
    if not visible:
        if poses:
            result["status"] = "partial"
        return result, None
    row, pts = visible[0]
    w, h = frame.width, frame.height
    result["points"] = {
        str(i): [
            round(pts[i]["x"], 5),
            round(pts[i]["y"], 5),
            round(min(pts[i]["visibility"], pts[i]["presence"]), 3),
        ]
        for i in BODY
        if usable(pts[i])
    }
    a = row.angles.copy()
    for i, side in enumerate(SIDES):
        # Ankle uses the ipsilateral forefoot. A midpoint between both toes biases a wide stance.
        if distance(pts[27 + i], pts[31 + i], w, h) >= 5:
            angle = angle_2d(pts, (25 + i, 27 + i, 31 + i), w, h)
            if angle is not None:
                a[side + "_ankle"] = angle
    shoulders, hips, feet = [_mid(pts, i, w, h) for i in (11, 23, 27)]
    if all(usable(pts[i]) for i in (29, 30, 31, 32)):
        heels, toes = _mid(pts, 29, w, h), _mid(pts, 31, w, h)
        if math.dist(heels, toes) >= 6:
            result["foot_axis"] = round(math.degrees(math.atan2(toes[1] - heels[1], toes[0] - heels[0])), 1)
    result["angles"] = a
    core = (11, 12, 23, 24, 25, 26, 27, 28)
    result["quality"] = round(
        sum(min(pts[i]["visibility"], pts[i]["presence"]) if usable(pts[i]) else 0 for i in core)
        / len(core),
        3,
    )
    result["status"] = "valid" if row.measured else "partial"
    result["lean"] = _tilt(shoulders, hips)
    if shoulders and hips and feet:
        # The body's inclination relative to its own feet is translation and scale invariant.
        center = ((hips[0] * 2 + shoulders[0]) / 3, (hips[1] * 2 + shoulders[1]) / 3)
        result["inclination"] = _tilt(center, feet)
        result["inclination_source"] = "bilateral"
    elif row.measured:
        # In profile one leg often occludes the other. Only use the visible chain
        # for locating candidate boundaries, never to populate the missing joints.
        for i, side in enumerate(SIDES):
            if side + "_knee" not in a or side + "_hip" not in a:
                continue
            s, p, f = [(pts[j + i]["x"] * w, pts[j + i]["y"] * h) for j in (11, 23, 27)]
            result["inclination"] = _tilt(((2 * p[0] + s[0]) / 3, (2 * p[1] + s[1]) / 3), f)
            result["inclination_source"] = side
            break
    return result, row


def render(image, row):
    h, w = image.shape[:2]
    points = {int(k): (round(x * w), round(y * h)) for k, (x, y, _) in row["points"].items()}
    for a, b in LINKS:
        if a in points and b in points:
            color = COLORS[(b + 1) % 2] if a % 2 == b % 2 else (225, 250, 235)
            cv2.line(image, points[a], points[b], (30, 38, 30), 5, cv2.LINE_AA)
            cv2.line(image, points[a], points[b], color, 2, cv2.LINE_AA)
    for i, p in points.items():
        cv2.circle(image, p, 4, (32, 38, 32), -1, cv2.LINE_AA)
        cv2.circle(image, p, 3, COLORS[(i + 1) % 2], -1, cv2.LINE_AA)
    return image
