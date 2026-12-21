"""Motion segmentation using measured body inclination, never an alternating edge label."""

import itertools
import math
from statistics import mean, median

from coach.media.kinematics import JOINTS

MAX_GAP_MS = 400
DEADBAND = 8.0
HOLD_MS = 180


def stats(rows):
    result = {}
    for key in JOINTS:
        values = [r["angles"][key] for r in rows if key in r["angles"]]
        result[key] = {
            "count": len(values),
            "min": min(values, default=None),
            "max": max(values, default=None),
            "avg": round(mean(values), 1) if values else None,
        }
    return result


def runs(rows):
    """Missing feet do not form new turns. Never connect across an identity ambiguity."""
    run = []
    for r in rows:
        if run and (r["status"] == "multiple" or r["t_ms"] - run[-1]["t_ms"] > MAX_GAP_MS):
            yield run
            run = []
        if r["status"] == "valid" and r["inclination"] is not None and abs(r["inclination"]) < 82:
            run.append(r)
    if run:
        yield run


def smoothed(run):
    # A short time-based median tolerates single-frame spikes and variable frame rate.
    return [
        median(r["inclination"] for r in run[max(0, i - 6) : i + 7] if abs(r["t_ms"] - cur["t_ms"]) <= 110)
        for i, cur in enumerate(run)
    ]


def _edge(window, sign, board, camera):
    # In a side view, the heel-to-toe projection gives a testable direction.
    # Require consistent projected foot directions. Skeleton cannot see the actual edge.
    if board != "snowboard" or camera != "side":
        return "unknown"
    votes = []
    for row in window:
        axis = row["foot_axis"]
        if axis is None or row["inclination"] is None or row["inclination"] * sign < 12:
            continue
        dx = math.cos(math.radians(axis))
        if abs(dx) > 0.55:
            votes.append(int(dx * sign > 0))
    if len(votes) < max(6, len(window) * 0.4):
        return "unknown"
    if mean(votes) >= 0.85:
        return "toe_estimate"
    if mean(votes) <= 0.15:
        return "heel_estimate"
    return "unknown"


def boundaries(run, signal):
    """Confirm a side for HOLD_MS before placing the boundary near neutral."""
    stamps = [r["t_ms"] for r in run]
    side = pending = 0
    start = anchor = 0
    sides = []
    for i, value in enumerate(signal):
        direction = 1 if value >= DEADBAND else -1 if value <= -DEADBAND else 0
        if direction == side:
            pending = 0
            if side:
                anchor = i
            continue
        if not direction:
            pending = 0
            continue
        if direction != pending:
            start, pending = i, direction
        if i - start < 2 or stamps[i] - stamps[start] < HOLD_MS:
            continue
        boundary = min(range(anchor, start + 1), key=lambda k: abs(signal[k])) if side else 0
        if sides and stamps[boundary] - stamps[sides[-1][0]] < 320:
            continue
        sides.append((boundary, direction))
        side, pending, anchor = direction, 0, i
    return sides


def flexion_trace(rows):
    """Find flexion relative to this rider's own midpoint. No take-off or landing labels."""
    knees = []
    for r in rows:
        angles = [v for k, v in r["angles"].items() if k.endswith("_knee")]
        knees.append(mean(angles) if angles and r["status"] == "valid" else None)
    values = [v for v in knees if v is not None]
    if not values:
        return []
    center = median(values)
    return [
        {**r, "inclination": None if v is None else v - center} for r, v in zip(rows, knees, strict=True)
    ]


def detect(rows, board, camera, *, flexion=False):
    segments = []
    trace = flexion_trace(rows) if flexion else rows
    for run_id, run in enumerate(runs(trace), 1):
        if len(run) < 7:
            continue
        signal = smoothed(run)
        parts = boundaries(run, signal)
        if len(parts) < 2:
            continue
        for i, (lo, sign) in enumerate(parts):
            hi = parts[i + 1][0] if i + 1 < len(parts) else len(run) - 1
            start, end = run[lo]["t_ms"], run[hi]["t_ms"]
            window = run[lo : hi + 1]
            if end - start < 320 or len(window) < 5:
                continue
            peak = max(range(lo, hi + 1), key=lambda j: signal[j] * sign)
            strength = signal[peak] * sign
            if strength < DEADBAND:
                continue
            segments.append(
                {
                    "number": len(segments) + 1,
                    "run": run_id,
                    "start_ms": start,
                    "end_ms": end,
                    "peak_ms": run[peak]["t_ms"],
                    "start_frame": run[lo]["frame_index"],
                    "end_frame": run[hi]["frame_index"],
                    "direction": ("extend" if sign == 1 else "flex")
                    if flexion
                    else ("right" if sign == 1 else "left"),
                    "edge": "unknown" if flexion else _edge(window, sign, board, camera),
                    "complete": i > 0 and i + 1 < len(parts) and 450 <= end - start <= 10000,
                    "peak_inclination": round(strength, 1),
                    "samples": len(window),
                    "stats": stats(
                        [r for r in rows if start <= r["t_ms"] <= end and r["status"] == "valid"]
                    ),
                }
            )
    # A side estimate that contradicts the next visible transition is inconclusive.
    ambiguous = set()
    for a, b in itertools.pairwise(segments):
        if a["run"] == b["run"] and a["edge"] == b["edge"]:
            ambiguous.update((a["number"], b["number"]))
    for item in segments:
        if item["number"] in ambiguous:
            item["edge"] = "unknown"
    return segments
