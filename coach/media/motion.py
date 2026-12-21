"""PTS-aligned motion analysis with a bounded local retry for distant riders."""

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import av
import cv2

from coach.domain.contracts import CoachError
from coach.domain.scoring import MIN_COVERAGE, MIN_VALID, check_coverage, score_motion
from coach.media.evidence import Evidence, choose, select_windows
from coach.media.focus import RiderFocus
from coach.media.kinematics import measure, render
from coach.media.pose import pose_session, too_small
from coach.media.video import (
    Frame,
    Reshoot,
    VideoInfo,
    decode,
    orient,
    oriented_pixels,
    prepare,
)

MAX_TRACK_HZ = 30
MAX_RENDER_BYTES = 96 * 1024 * 1024


@dataclass
class Motion:
    frames: list
    segments: list
    summary: dict
    evidence: Evidence | None = None


def _stream(output, width, height, rate):
    stream = output.add_stream("libx264", rate=max(1, min(MAX_TRACK_HZ, round(rate or MAX_TRACK_HZ))))
    stream.width, stream.height = width, height
    stream.pix_fmt = "yuv420p"
    stream.codec_context.time_base = Fraction(1, 1000)
    stream.codec_context.thread_count = 2
    stream.options = {"crf": "22", "preset": "veryfast", "bf": "0"}
    return stream


def _focused_frame(source, index, t, detect, tracker, multiple):
    raw = oriented_pixels(source)
    height, width = raw.shape[:2]
    crop, blocked = tracker.locate(raw, t)
    if index in multiple:
        blocked = "multiple"
    # Show the last crop during a brief occlusion, without copying any keypoints.
    view = tracker.crop
    if view:
        image, sharpness = prepare(view.extract(raw))
    else:
        size = min(width, height)
        x, y = (width - size) // 2, (height - size) // 2
        image, sharpness = prepare(raw[y : y + size, x : x + size])
    h, w = image.shape[:2]
    frame = Frame(t, b"", sharpness, w, h)
    poses = detect(image, t) if not blocked and sharpness >= 12 else []
    row, observation = measure(index, frame, poses)
    if blocked:
        row["status"] = blocked
    elif observation and not tracker.matches(observation):
        row, _ = measure(index, frame, [])
    # Scaling is for playback only. The 90-pixel / 18% size checks ran before it.
    painted = render(cv2.resize(image, (540, 540)), row)
    if crop:
        crop.restore(row["points"], width, height)
    return painted, row


def _pass(path, output_path, config, check, progress, *, cloud=False, multiple=None):
    info = VideoInfo()
    frames, samples = [], []
    tracker = RiderFocus() if multiple is not None else None
    distant = 0
    stream = None
    cache_size = 0
    next_index = 0
    last_progress = 0
    try:
        with (
            pose_session(config, independent=tracker is not None) as detect,
            av.open(str(output_path), "w", format="mp4", options={"movflags": "+faststart"}) as output,
        ):
            for index, t, source in decode(path, info, check):
                # Use original display times even when a high-FPS source needs sampling.
                bucket = round(t * MAX_TRACK_HZ / 1000)
                if bucket < next_index:
                    continue
                next_index = bucket + 1
                if len(frames) % 12 == 0:
                    check()
                    fraction = (
                        min(1, index / info.expected_frames) if info.expected_frames else t / 60000
                    )
                    pct = 72 + int(14 * fraction) if tracker else 5 + int(66 * fraction)
                    if pct >= last_progress + 2:
                        progress(pct)
                        last_progress = pct
                if tracker:
                    image, row = _focused_frame(source, index, t, detect, tracker, multiple)
                else:
                    image, sharpness = orient(source)
                    h, w = image.shape[:2]
                    frame = Frame(t, b"", sharpness, w, h)
                    poses = detect(image, t) if sharpness >= 12 else []
                    row, observation = measure(index, frame, poses)
                    if (
                        len(poses) == 1
                        and row["status"] == "partial"
                        and max(source.width, source.height) > 720
                    ):
                        ys = [p["y"] for p in poses[0]]
                        span = max(ys) - min(ys) if ys else 0
                        if span > 0 and too_small(span, h):
                            distant += 1
                h, w = image.shape[:2]
                if stream is None:
                    stream = _stream(output, w - w % 2, h - h % 2, info.fps)
                if (h - h % 2, w - w % 2) != (stream.height, stream.width):
                    raise Reshoot("画面中途改变方向或尺寸，请导出为单一视角的连续片段。")
                frames.append(row)
                if cloud and not tracker:
                    if row["status"] == "multiple":
                        raise Reshoot("有其他滑行者进入画面，请先剪成单人片段。")
                    if observation and (not samples or t - samples[-1].frame.t_ms >= 120):
                        ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 82])
                        if not ok:
                            raise CoachError(500, "FRAME_ENCODING", "无法准备关键帧")
                        frame.jpeg = buf.tobytes()
                        cache_size += len(frame.jpeg)
                        if cache_size > MAX_RENDER_BYTES:
                            raise Reshoot("画面细节过多，请截取较短的连续转弯。")
                        samples.append(observation)
                if not tracker:
                    render(image, row)
                painted = image[: stream.height, : stream.width]
                video_frame = av.VideoFrame.from_ndarray(painted, format="bgr24")
                video_frame.pts = t
                video_frame.time_base = Fraction(1, 1000)
                output.mux(stream.encode(video_frame))
                if (
                    index % 60 == 0
                    and output_path.exists()
                    and output_path.stat().st_size > MAX_RENDER_BYTES
                ):
                    raise CoachError(422, "RENDER_TOO_LARGE", "骨架回放过大，请缩短视频。")
            if stream:
                output.mux(stream.encode())
    except (av.error.FFmpegError, cv2.error, OSError) as exc:
        raise CoachError(500, "SKELETON_ENCODING", "骨架回放生成失败") from exc
    if not output_path.is_file() or not 0 < output_path.stat().st_size <= MAX_RENDER_BYTES:
        raise CoachError(500, "SKELETON_ENCODING", "骨架回放生成失败")
    check()
    return frames, info, samples, distant


def process_motion(
    path: Path, output_path: Path, job, config, stage, check, progress, *, trial_mode=None
) -> Motion:
    cloud = job.analysis_mode == "coach"
    stage("pose")
    frames, info, samples, distant = _pass(path, output_path, config, check, progress, cloud=cloud)
    full_frame_valid = None
    if not cloud and distant >= max(3, len(frames) * 0.025):
        counts, coverage = check_coverage(frames, info)
        if counts["valid"] < MIN_VALID or coverage < MIN_COVERAGE:
            stage("refocus")
            full_frame_valid = counts["valid"]
            multiple = {row["frame_index"] for row in frames if row["status"] == "multiple"}
            frames, info, _, _ = _pass(path, output_path, config, check, progress, multiple=multiple)
    stage("scoring")
    try:
        summary, segments = score_motion(frames, info, job)
    except Reshoot as exc:
        if full_frame_valid is None:
            raise
        raise Reshoot(f"全画面仅有 {full_frame_valid} 帧可测，已尝试远景自动取景。{exc}") from exc
    if full_frame_valid is not None:
        summary["full_frame_valid"] = full_frame_valid
    evidence = None
    if cloud:
        skill = f"{job.ski_type}:{job.discipline}"
        allow_qualitative = (
            trial_mode == "vision_only" if trial_mode else "vision_only" in config.modes_for(skill)
        )
        evidence = choose(samples, select_windows(samples), info.duration_ms, allow_qualitative, True)
    return Motion(frames, segments, summary, evidence)
