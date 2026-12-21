"""One PTS-aligned local pass for playback, per-frame metrics and optional image evidence."""

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import av
import cv2

from coach.domain.contracts import CoachError
from coach.domain.scoring import score_motion
from coach.media.evidence import Evidence, choose, select_windows
from coach.media.kinematics import measure, render
from coach.media.pose import pose_session
from coach.media.video import Frame, Reshoot, VideoInfo, decode, orient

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


def process_motion(
    path: Path, output_path: Path, job, config, stage, check, progress, *, trial_mode=None
) -> Motion:
    info = VideoInfo()
    frames, samples = [], []
    cloud = job.analysis_mode == "coach"
    stream = None
    cache_size = 0
    next_index = 0
    last_progress = 0
    stage("pose")
    try:
        with (
            pose_session(config) as detect,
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
                    pct = (
                        min(86, 5 + int(81 * index / max(info.expected_frames, index + 1)))
                        if info.expected_frames
                        else 5 + int(t / 750)
                    )
                    if pct >= last_progress + 2:
                        progress(pct)
                        last_progress = pct
                image, sharpness = orient(source)
                h, w = image.shape[:2]
                if stream is None:
                    stream = _stream(output, w - w % 2, h - h % 2, info.fps)
                if (h - h % 2, w - w % 2) != (stream.height, stream.width):
                    raise Reshoot("画面中途改变方向或尺寸，请导出为单一视角的连续片段。")
                frame = Frame(t, b"", sharpness, w, h)
                poses = detect(image, t) if sharpness >= 12 else []
                row, observation = measure(index, frame, poses)
                frames.append(row)
                if cloud:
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
                painted = render(image, row)[: stream.height, : stream.width]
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
    stage("scoring")
    summary, segments = score_motion(frames, info, job)
    evidence = None
    if cloud:
        skill = f"{job.ski_type}:{job.discipline}"
        allow_qualitative = (
            trial_mode == "vision_only" if trial_mode else "vision_only" in config.modes_for(skill)
        )
        evidence = choose(samples, select_windows(samples), info.duration_ms, allow_qualitative, True)
    return Motion(frames, segments, summary, evidence)
