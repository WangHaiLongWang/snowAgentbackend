"""Explainable kinematic consistency, v1. Not an exam grade or a pressure estimate."""

import itertools
import math
from collections import Counter
from statistics import mean, median, pstdev

import numpy as np

from coach.domain.contracts import CARVING, FLEXION
from coach.domain.turns import MAX_GAP_MS, detect, flexion_trace, smoothed, stats
from coach.media.kinematics import JOINTS
from coach.media.video import Reshoot

VERSION = "motion-1.0"
MIN_COVERAGE = 0.35
MIN_VALID = 10
# Timing and projected direction changes are emphasised for short turns.
WEIGHTS = {
    "turns": (25, 25, 30, 20),
    "short_turns": (30, 25, 25, 20),
    "carving": (15, 30, 30, 25),
    "flexion": (15, 20, 40, 25),
}
FEATURES = ("left_knee", "right_knee", "left_hip", "right_hip", "lean", "inclination")
DTW_WEIGHTS = np.array([0.18, 0.18, 0.15, 0.15, 0.16, 0.18])


def bounded(value):
    return min(100, max(0, round(value)))


def get_value(row, key):
    return row[key] if key in ("lean", "inclination") else row["angles"].get(key)


def profile(rows, seg, steps=20):
    """Resample a turn by phase. No interpolation over occlusions or long gaps."""
    a, b = seg["start_ms"], seg["end_ms"]
    group = [r for r in rows if a <= r["t_ms"] <= b and r["status"] == "valid"]
    grid = np.linspace(a, b, steps)
    out = np.full((steps, len(FEATURES)), np.nan)
    for j, k in enumerate(FEATURES):
        data = [(r["t_ms"], get_value(r, k)) for r in group if get_value(r, k) is not None]
        if len(data) < 5:
            continue
        t, v = map(np.array, zip(*data, strict=True))
        y = np.interp(grid, t, v, left=np.nan, right=np.nan)
        gaps = np.where(np.diff(t) > MAX_GAP_MS)[0]
        for gap in gaps:
            y[(grid > t[gap]) & (grid < t[gap + 1])] = np.nan
        out[:, j] = y
    return out


def dtw(left, right, band=4):
    """Band-limited weighted DTW on equivalent projected joints, in degrees."""
    n, m = len(left), len(right)
    if not n or not m or abs(n - m) > band:
        return None
    distances = np.abs(left[:, None, :] - right[None, :, :])
    available = np.isfinite(distances)
    weights = (available * DTW_WEIGHTS).sum(axis=2)
    cost = (np.nan_to_num(distances) * DTW_WEIGHTS).sum(axis=2) / np.maximum(weights, 0.001)
    # Keep the path connected through a small amount of missing data. Missing
    # comparisons never contribute a favourable zero to the reported distance.
    cost[weights < 0.45] = 40
    total = np.full((n + 1, m + 1), np.inf)
    total[0, 0] = 0
    path = {}
    for i in range(1, n + 1):
        for j in range(max(1, i - band), min(m, i + band) + 1):
            prev = min(((i - 1, j - 1), (i, j - 1), (i - 1, j)), key=lambda p: total[p])
            path[i, j] = prev
            total[i, j] = total[prev] + cost[i - 1, j - 1]
    i, j = n, m
    pairs = []
    while i and j:
        pairs.append((i - 1, j - 1))
        i, j = path[i, j]
    valid = [p for p in pairs if weights[p] >= 0.45]
    if len(valid) < 0.7 * len(pairs):
        return None
    error = mean(float(cost[p]) for p in valid)
    diffs = {}
    for k, key in enumerate(FEATURES):
        values = [float(distances[i, j, k]) for i, j in valid if available[i, j, k]]
        if len(values) >= 0.5 * len(valid):
            diffs[key] = round(mean(values), 1)
    return {
        "similarity": round(100 * math.exp(-error / 30)),
        "mean_difference": round(error, 1),
        "joint_differences": diffs,
    }


def compare_tracks(rows, segments, previous, previous_segments):
    """Match same-side complete segments by ordinal. Never optimise against unrelated turns."""
    matches = []
    for side in ("left", "right", "flex", "extend"):

        def select(items, side=side):
            return [s for s in items if s["complete"] and s["direction"] == side]

        for cur, prior in zip(select(segments), select(previous_segments), strict=False):
            result = dtw(profile(rows, cur), profile(previous, prior))
            if result:
                matches.append({**result, "turn": cur["number"], "reference_turn": prior["number"]})
    if not matches:
        return None
    return {
        "similarity": round(mean(r["similarity"] for r in matches)),
        "matches": sorted(matches, key=lambda r: r["turn"]),
    }


def fluctuations(rows, keys):
    """Residual to the line between two measured neighbours ~100ms away.

    This penalises abrupt discontinuity, not the absolute amount of flexion or lean.
    """
    values = []
    for i in range(1, len(rows) - 1):
        cur = rows[i]
        if cur["status"] != "valid":
            continue
        left = min(rows[max(0, i - 6) : i], key=lambda r: abs(cur["t_ms"] - r["t_ms"] - 100))
        right = min(rows[i + 1 : i + 7], key=lambda r: abs(r["t_ms"] - cur["t_ms"] - 100))
        a, b, c = left["t_ms"], cur["t_ms"], right["t_ms"]
        if not (50 <= b - a <= 160 and 50 <= c - b <= 160):
            continue
        if left["status"] != "valid" or right["status"] != "valid":
            continue
        if any(r["status"] != "valid" for r in rows[max(0, i - 6) : i + 7] if a < r["t_ms"] < c):
            continue
        group = []
        for k in keys:
            x, y, z = (get_value(r, k) for r in (left, cur, right))
            if None not in (x, y, z):
                group.append(abs(y - (x + (z - x) * (b - a) / (c - a))))
        if group:
            values.append((b, median(group)))
    return values


def residual_metric(data, tolerance):
    if len(data) < 12:
        return None
    # A high percentile captures recurring disturbances without grading a single bad point.
    size = float(np.percentile([v for _, v in data], 85))
    target = min(data, key=lambda pair: abs(pair[1] - size))[0]
    return bounded(100 * math.exp(-size / tolerance)), round(size, 1), target, len(data)


def transitions(rows, segments):
    points = []
    for prev, cur in itertools.pairwise(segments):
        if cur["run"] != prev["run"] or cur["start_ms"] != prev["end_ms"]:
            continue
        t = cur["start_ms"]
        group = [
            r
            for r in rows
            if abs(r["t_ms"] - t) <= 400
            and r["status"] == "valid"
            and r["inclination"] is not None
            and abs(r["inclination"]) < 82
        ]
        if len(group) < 6 or group[-1]["t_ms"] - group[0]["t_ms"] < 450:
            continue
        if max(np.diff([r["t_ms"] for r in group])) > 200:
            continue
        v = smoothed(group)
        if min(v) > -5 or max(v) < 5 or abs(v[-1] - v[0]) < 10:
            continue
        distance = sum(abs(v[i + 1] - v[i]) for i in range(len(v) - 1))
        points.append((t, 100 * abs(v[-1] - v[0]) / max(0.1, distance)))
    if len(points) < 2:
        return None
    consistency = mean(v for _, v in points)
    return bounded(consistency), round(consistency, 1), min(points, key=lambda p: p[1])[0], len(points)


def timing(segments):
    # Estimate rhythm only from complete consecutive arcs in the same continuous run.
    groups = []
    for item in segments:
        if not item["complete"]:
            continue
        if (
            not groups
            or groups[-1][-1]["run"] != item["run"]
            or groups[-1][-1]["end_ms"] != item["start_ms"]
        ):
            groups.append([])
        groups[-1].append(item)
    complete = max(groups, key=len, default=[])
    if len(complete) < 3:
        return None
    durations = [s["end_ms"] - s["start_ms"] for s in complete]
    cv = pstdev(durations) / mean(durations)
    worst = max(range(len(durations)), key=lambda i: abs(durations[i] - median(durations)))
    return bounded(100 * (1 - cv)), round(cv * 100, 1), complete[worst]["peak_ms"], len(complete)


def weighted(dims):
    valid = [d for d in dims if d["score"] is not None]
    if not valid:
        return None
    return round(sum(d["score"] * d["weight"] for d in valid) / sum(d["weight"] for d in valid))


def pose_coverage(rows, info):
    if info.duration_ms <= 0:
        return 0.0
    intervals = [
        min(150, (rows[i + 1]["t_ms"] if i + 1 < len(rows) else info.duration_ms) - r["t_ms"])
        for i, r in enumerate(rows)
    ]
    return round(
        sum(dt for dt, r in zip(intervals, rows, strict=True) if r["status"] == "valid") / info.duration_ms,
        3,
    )


def check_coverage(rows, info):
    counts = Counter(r["status"] for r in rows)
    if counts["multiple"] > max(3, len(rows) * 0.05):
        raise Reshoot(
            f"采样 {len(rows)} 帧，其中 {counts['multiple']} 帧检测到多位滑行者或重叠目标，无法稳定区分。"
            "请在其他滑手进入前截取单人连续转弯，再上传。"
        )
    coverage = pose_coverage(rows, info)
    return counts, coverage


def score_motion(rows, info, job):
    counts, coverage = check_coverage(rows, info)
    valid = [r for r in rows if r["status"] == "valid"]
    if len(valid) < MIN_VALID or coverage < MIN_COVERAGE:
        reason = (
            "画面模糊或过暗，请选光线充足、对焦清晰的片段。"
            if counts["blurred"] > len(rows) / 2
            else "请裁剪到单人近景，确保头部、膝、脚和雪板持续入镜，人物高度尽量占画面三分之一以上。"
        )
        raise Reshoot(
            f"采样 {len(rows)} 帧，仅 {len(valid)} 帧能测量下肢，覆盖时长 {coverage:.1%}。"
            f"至少需要 {MIN_VALID} 帧且覆盖 {MIN_COVERAGE:.0%} 的时长。{reason}"
        )
    flexion = job.discipline in FLEXION
    segments = detect(rows, job.ski_type, job.camera_view, flexion=flexion)
    legs = fluctuations(rows, FEATURES[:4])
    trunk = fluctuations(rows, ("lean",))
    # Near-rigid or mostly occluded legs do not prove excellent flexion control.
    # Require sufficient excursion in at least one observed ipsilateral knee/hip chain.
    excursion = {}
    for key in JOINTS:
        data = [r["angles"][key] for r in valid if key in r["angles"]]
        excursion[key] = (
            round(float(np.percentile(data, 90) - np.percentile(data, 10)), 1) if len(data) >= 12 else None
        )
    leg_support = any(
        (excursion[side + "_knee"] or 0) >= 8
        and sum(1 for r in valid if side + "_knee" in r["angles"] and side + "_hip" in r["angles"])
        >= max(12, len(rows) * 0.35)
        for side in ("left", "right")
    )
    dynamic = any(
        len(seq) >= 8 and np.percentile(seq, 95) - np.percentile(seq, 5) >= 12
        for k in FEATURES
        if (seq := [get_value(r, k) for r in valid if get_value(r, k) is not None])
    )
    if not dynamic:
        raise Reshoot("未检测到足够的姿态变化。请录制连续转弯，静止画面不能用于评分。")
    for s in segments:
        joint = residual_metric([(t, v) for t, v in legs if s["start_ms"] <= t < s["end_ms"]], 18)
        upper = residual_metric([(t, v) for t, v in trunk if s["start_ms"] <= t < s["end_ms"]], 12)
        s["skeleton_score"] = (
            round(0.6 * joint[0] + 0.4 * upper[0])
            if joint and upper and coverage >= 0.6 and leg_support
            else None
        )
    entries = [
        ("timing", "弯间节奏", "弯时变异系数", "%", timing(segments), "需同一段中至少三个连续完整弯"),
        (
            "transition",
            "换向连贯性",
            "倾斜轨迹效率",
            "%",
            transitions(rows, segments),
            "需两次能辨认的连续换向",
        ),
        ("legs", "膝髋屈伸连贯性", "膝髋角波动 P85", "°", residual_metric(legs, 18), "膝髋连续测量不足"),
        ("trunk", "躯干稳定性", "躯干倾斜波动 P85", "°", residual_metric(trunk, 12), "肩髋连续测量不足"),
    ]
    profile_name = (
        "flexion"
        if flexion
        else "carving"
        if job.discipline in CARVING
        else "short_turns"
        if job.discipline == "short_turns"
        else "turns"
    )
    if flexion:
        entries[0] = (
            "timing",
            "屈伸节奏",
            "阶段时长变异系数",
            "%",
            timing(segments),
            "需连续三个完整屈伸阶段",
        )
        entries[1] = (
            "transition",
            "屈伸衔接",
            "屈伸轨迹效率",
            "%",
            transitions(flexion_trace(rows), segments),
            "需两次清晰的屈伸衔接",
        )
    dimensions = []
    for (key, label, metric, unit, item, missing), weight in zip(
        entries, WEIGHTS[profile_name], strict=True
    ):
        reason = "有效时长不足 60%" if coverage < 0.60 else missing if item is None else None
        if not reason and key == "legs" and not leg_support:
            reason = "同侧膝髋连续可见度或屈伸幅度不足"
        dimensions.append(
            {
                "key": key,
                "label": label,
                "weight": weight,
                "metric": metric,
                "unit": unit,
                "score": item[0] if item and not reason else None,
                "value": item[1] if item else None,
                "at_ms": item[2] if item else None,
                "samples": item[3] if item else 0,
                "reason": reason,
            }
        )
    active_weight = sum(d["weight"] for d in dimensions if d["score"] is not None)
    skeleton = weighted(dimensions[2:]) if all(d["score"] is not None for d in dimensions[2:]) else None
    action = weighted(dimensions[:2]) if dimensions[1]["score"] is not None else None
    score = (
        weighted(dimensions)
        if action is not None and skeleton is not None and active_weight >= 70
        else None
    )
    card = {
        "version": VERSION,
        "total": score,
        "skeleton": skeleton,
        "action": action,
        "active_weight": active_weight,
        "dimensions": dimensions,
        "reason": None if score is not None else "当前证据不足以同时评价动作衔接和上下身控制，暂不合成总分",
    }
    summary = {
        "fps": info.fps,
        "duration_ms": info.duration_ms,
        "source_frames": info.frames,
        "sampled_frames": len(rows),
        "valid_frames": len(valid),
        "coverage": coverage,
        "mean_quality": round(mean(r["quality"] for r in valid), 3),
        "frame_counts": dict(counts),
        "stats": stats(valid),
        "excursion": excursion,
        "scores": card,
        "comparison": None,
        "ai": None,
        "ai_status": "not_requested",
    }
    return summary, segments
