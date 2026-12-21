"""Conservative second pass for a small central rider against snow.

Foreground guides a square crop only. It never creates landmarks or overrides a
multi-person frame. All measurement is on native pixels or a downsample thereof.
"""

import math
from dataclasses import dataclass

import cv2
import numpy as np

from coach.media.pose import MIN_BODY_PIXELS

LOST_AFTER_MS = 400


@dataclass(frozen=True)
class Subject:
    x: float
    y: float
    height: float
    width: float

    def distance(self, other):
        return math.hypot(self.x - other.x, self.y - other.y)


@dataclass(frozen=True)
class Crop:
    x: int
    y: int
    size: int

    def extract(self, image):
        return image[self.y : self.y + self.size, self.x : self.x + self.size]

    def restore(self, points, width, height):
        """Express exported landmarks in the same oriented full-frame space as before."""
        for p in points.values():
            p[0] = round((self.x + p[0] * self.size) / width, 5)
            p[1] = round((self.y + p[1] * self.size) / height, 5)


def candidates(image):
    """Look for isolated, compact foreground. Reject borders, fences and flat scenes."""
    h, w = image.shape[:2]
    scale = 3
    small = cv2.resize(image, (w // scale, h // scale), interpolation=cv2.INTER_AREA)
    gray = cv2.medianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), 3)
    snow = float(np.percentile(gray, 60))
    if snow < 100:
        return []
    mask = cv2.inRange(gray, 0, min(119, int(snow * 0.64)))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((4, 4), np.uint8))
    boxes = []
    for x, y, bw, bh, area in cv2.connectedComponentsWithStats(mask)[2][1:].tolist():
        if not (72 <= bh * scale <= 0.45 * min(h, w) and 0.15 <= bw / bh < 1.7):
            continue
        if x <= 0 or y <= 0 or x + bw >= small.shape[1] or y + bh >= small.shape[0]:
            continue
        if area < 0.14 * bw * bh:
            continue
        boxes.append(Subject((x + bw / 2) * scale, (y + bh / 2) * scale, bh * scale, bw * scale))
    return boxes


class RiderFocus:
    """Lock onto one unambiguous subject. Do not reacquire across a long gap."""

    def __init__(self):
        self.subject = None
        self.last_ms = None
        self.crop = None

    def locate(self, image, t):
        h, w = image.shape[:2]
        prior = self.subject
        if prior and t - self.last_ms > LOST_AFTER_MS:
            self.crop = None
            return None, "missing"
        boxes = candidates(image)
        if prior:
            near = [
                box
                for box in boxes
                if 0.55 <= box.height / prior.height <= 1.65
                and box.distance(prior) <= prior.height * 0.65
            ]
        else:
            near = [
                box
                for box in boxes
                if MIN_BODY_PIXELS <= box.height <= 0.24 * max(h, w)
                and abs(box.x - w / 2) <= 0.24 * w
                and abs(box.y - h / 2) <= 0.24 * h
            ]
        if not near:
            return None, "missing"
        if len(near) > 1:
            return None, "multiple"
        box = near[0]
        # A dark object on the horizon is not a competing rider inside this crop.
        radius = max(110, box.height, box.width * 0.85)
        if any(
            other is not box
            and other.height >= 0.7 * box.height
            and abs(other.x - box.x) <= radius
            and abs(other.y - box.y) <= radius
            for other in boxes
        ):
            return None, "multiple"
        # Smooth only the framing. A missing joint stays missing.
        if prior:
            box = Subject(
                0.6 * box.x + 0.4 * prior.x,
                0.6 * box.y + 0.4 * prior.y,
                0.3 * box.height + 0.7 * prior.height,
                0.3 * box.width + 0.7 * prior.width,
            )
        size = min(min(w, h), round(max(220, box.height * 2, box.width * 1.7)))
        self.crop = Crop(
            max(0, min(w - size, round(box.x - size / 2))),
            max(0, min(h - size, round(box.y - size / 2))),
            size,
        )
        self.subject = box
        self.last_ms = t
        return self.crop, None

    def matches(self, observation):
        """Reject a pose on a bystander outside the proposed silhouette."""
        left, top, right, bottom = observation.box
        size = self.crop.size
        target = self.subject
        x = self.crop.x + (left + right) * size / 2
        y = self.crop.y + (top + bottom) * size / 2
        return (
            math.hypot(x - target.x, y - target.y) < 0.35 * target.height
            and 0.55 <= (bottom - top) * size / target.height <= 1.5
        )
