"""Select temporal evidence, mask the face and discard unused decoded material."""

import itertools
from dataclasses import dataclass

import cv2
import numpy as np

from coach.domain.contracts import CoachError
from coach.media.pose import person_boxes, track
from coach.media.video import Reshoot, sample_video


@dataclass
class Evidence:
    duration: int
    mode: str
    coverage: float | None
    records: list
    images: list


def anonymize(row):
    img = row.frame.image()
    height, width = img.shape[:2]
    x0, y0, x1, y1 = row.box
    body_height = (y1 - y0) * height
    head_x, head_y = int(row.head[0] * width), int(row.head[1] * height)
    radius = max(14, round(body_height * 0.16))
    cv2.rectangle(
        img, (head_x - radius, head_y - radius), (head_x + radius, head_y + radius), (65, 72, 80), -1
    )
    margin = round(body_height * 0.43)
    crop = img[
        max(0, int(y0 * height) - margin) : int(y1 * height) + margin,
        max(0, int(x0 * width) - margin) : int(x1 * width) + margin,
    ]
    ok, data = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 83])
    if not ok:
        raise CoachError(500, "FRAME_ENCODING", "画面处理失败")
    return data.tobytes()


def select_windows(rows):
    good = [r for r in rows if r.usable]
    if len(good) < 4 or good[-1].frame.t_ms - good[0].frame.t_ms < 1000:
        raise Reshoot("没有连续清晰的单人全身画面。请让头部、双脚和雪板入镜，连续拍摄 3 至 5 个弯。")

    def thumb(row):
        return cv2.resize(row.frame.image(), (96, 64), interpolation=cv2.INTER_AREA)

    initial = thumb(good[0])
    if not any(float(np.mean(cv2.absdiff(initial, thumb(row)))) > 1.5 for row in good[1:]):
        raise Reshoot("画面近乎静止，请提供一段有连续动作的滑行视频。")
    candidates = []
    for a, b in itertools.pairwise(good):
        dt = b.frame.t_ms - a.frame.t_ms
        if dt > 450:
            continue
        x = (b.box[0] + b.box[2] - a.box[0] - a.box[2]) / 2
        if abs(x) > 0.5:
            raise Reshoot("人物位置突变，请裁剪出同一位滑行者的连续片段。")
        changes = [abs(b.angles[k] - a.angles[k]) for k in b.angles.keys() & a.angles.keys()]
        motion = min(35, max(changes, default=0)) + min(20, abs(x) * 150)
        candidates.append((motion, b.frame.t_ms))
    centers = []
    for _, t in sorted(candidates, reverse=True):
        if all(abs(other - t) >= 2300 for other in centers):
            centers.append(t)
        if len(centers) == 2:
            break
    if not centers:
        raise Reshoot("动作间断过多，请提供同一镜头下完整的转弯过程。")
    if max(motion for motion, _ in candidates) < 1:
        raise Reshoot("画面未显示连续滑行动作，请拍摄包含换弯前后阶段的动态片段。")
    return [(max(0, t - 1000), t + 1000) for t in sorted(centers)]


def choose(rows, windows, duration, allow_qualitative, pose_active, allow_fused=True):
    within = [r for r in rows if any(l <= r.frame.t_ms <= h for l, h in windows)]
    measured = [r for r in within if r.measured]
    # Count missed frames in the denominator. Discount long gaps instead of
    # interpolating a pose for unobserved portions of the motion.
    expected = sum(max(0, min(h, duration) - l) for l, h in windows) / 1000
    weights = []
    for l, h in windows:
        segment = [r for r in within if l <= r.frame.t_ms <= h]
        for index, row in enumerate(segment):
            t = row.frame.t_ms
            end = segment[index + 1].frame.t_ms if index + 1 < len(segment) else min(h, duration)
            if row.measured:
                weights.append(min(200, end - t) / 1000)
    coverage = round(min(1, sum(weights) / max(0.001, expected)), 3) if pose_active else None
    fused = bool(allow_fused and coverage and coverage >= 0.60 and len(measured) >= 4)
    if not fused and (not allow_qualitative or not any(r.usable for r in within)):
        raise Reshoot("腿部关键点被遮挡或人物过小。请保持全身和板身清晰，避免逆光与遮挡。")
    pool = measured if fused else [r for r in within if r.usable]
    selected = []
    for start, end in windows:
        end = min(end, duration)
        for i in range(4):
            group = [
                r
                for r in pool
                if start + i * (end - start) / 4 <= r.frame.t_ms < start + (i + 1) * (end - start) / 4
            ]
            if group:
                selected.append(max(group, key=lambda r: r.frame.sharpness))
    if len(selected) < 4 or selected[-1].frame.t_ms - selected[0].frame.t_ms < 700:
        raise Reshoot("无法辨认动作的前后阶段。请在安全位置拍下完整弧线和换弯过程。")
    evidence, images = [], []
    for n, row in enumerate(selected):
        frame_id = f"f{n + 1:02d}"
        record = {"frame_id": frame_id, "t_ms": row.frame.t_ms}
        if fused:
            record["angles_2d_deg"] = row.angles
        evidence.append(record)
        images.append((frame_id, anonymize(row)))
    return Evidence(duration, "fused" if fused else "vision_only", coverage, evidence, images)


def collect(path, config, skill, stage, check, *, trial_mode=None):
    stage("sample")
    frames, duration = sample_video(path, check=check)
    stage("pose")
    modes = {trial_mode} if trial_mode else config.modes_for(skill)
    allow_qualitative = "vision_only" in modes
    pose_active = config.pose_ready
    if not pose_active and not allow_qualitative:
        raise CoachError(503, "POSE_UNAVAILABLE", "姿态模型未就绪")
    try:
        coarse = track(frames, config, check) if pose_active else person_boxes(frames, check)
    except CoachError as e:
        if e.code != "POSE_UNAVAILABLE" or not allow_qualitative:
            raise
        pose_active = False
        coarse = person_boxes(frames, check)
    windows = select_windows(coarse)
    del coarse, frames
    dense, _ = sample_video(path, windows=windows, check=check)
    rows = track(dense, config, check) if pose_active else person_boxes(dense, check)
    return choose(rows, windows, duration, allow_qualitative, pose_active, "fused" in modes)
