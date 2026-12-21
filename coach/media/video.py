"""Bounded decoding and PTS-based sampling. No decoded frames on disk."""

import math
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import av
import cv2
import numpy as np

from coach.domain.contracts import CoachError

MAX_PIXELS = 4_200_000_000
MAX_FRAMES = 4000
MAX_DURATION = 60_000


class Reshoot(Exception):
    """The media cannot support the requested coaching inference."""


@dataclass
class Frame:
    t_ms: int
    jpeg: bytes
    sharpness: float
    width: int
    height: int

    def image(self):
        return cv2.imdecode(np.frombuffer(self.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)


def invalid_video(reason="文件无法解码，请导出为 H.264 MP4 后重试"):
    return CoachError(422, "INVALID_VIDEO", reason)


def as_ms(pts, time_base):
    return round(pts * time_base * 1000)


def oriented_pixels(frame):
    """Return display-oriented pixels before any downsampling."""
    image = frame.to_ndarray(format="bgr24")
    rotation = int(frame.rotation) % 360
    if rotation not in (0, 90, 180, 270):
        raise invalid_video("视频旋转方向不受支持，请先转正")
    if rotation:
        image = np.ascontiguousarray(np.rot90(image, rotation // 90))
    return image


def prepare(image):
    """Limit detector input size without enlarging the measured subject."""
    h, w = image.shape[:2]
    scale = min(1, 720 / max(h, w))
    if scale < 1:
        image = cv2.resize(
            image, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA
        )
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_32F).var()) if gray.std() >= 8 else 0
    if gray.mean() < 14 or gray.mean() > 248:
        sharpness = 0
    return image, sharpness


def orient(frame):
    return prepare(oriented_pixels(frame))


def encode(frame, t_ms):
    image, sharpness = orient(frame)
    ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 84])
    if not ok:
        raise invalid_video()
    return Frame(t_ms, data.tobytes(), sharpness, image.shape[1], image.shape[0])


@dataclass
class VideoInfo:
    duration_ms: int = 0
    frames: int = 0
    expected_frames: int = 0
    fps: float = 0


def decode(path, info, check=lambda: None):
    """Stream validated frames in presentation order, keeping real variable-rate timestamps."""
    total, last_ms = 0, -1
    pts_zero, last_delta = None, 0
    try:
        fmt = "webm" if Path(path).suffix.lower() == ".webm" else "mov"
        with open(path, "rb") as raw, av.open(raw, format=fmt, options={"enable_drefs": "0"}) as source:
            if not source.streams.video:
                raise invalid_video("未找到视频轨道")
            stream = source.streams.video[0]
            if stream.codec_context.name not in {"h264", "hevc", "mpeg4", "av1", "mjpeg", "vp8", "vp9"}:
                raise invalid_video("不支持的视频编码，请导出为 H.264 MP4")
            if max(stream.width, stream.height) > 1920 or min(stream.width, stream.height) < 64:
                raise invalid_video("视频最长边不得超过 1920 像素，最短边至少 64 像素")
            if stream.duration and as_ms(stream.duration, stream.time_base) > MAX_DURATION + 100:
                raise invalid_video("请裁剪到 3 至 60 秒")
            stream.codec_context.thread_count = 2
            rate = stream.average_rate
            info.fps = round(float(rate or 0), 3)
            info.expected_frames = int(stream.frames or 0)
            cfr = rate and rate > 0 and rate == stream.base_rate == stream.guessed_rate
            decode_seconds = 0.0
            start = time.monotonic()
            for index, frame in enumerate(source.decode(stream)):
                decode_seconds += time.monotonic() - start
                start = time.monotonic()
                total += frame.width * frame.height
                if (
                    index >= MAX_FRAMES
                    or total > MAX_PIXELS
                    or max(frame.width, frame.height) > 1920
                    or decode_seconds > 100
                ):
                    raise invalid_video("视频解码超出资源限制，请缩短或压缩视频")
                if index % 40 == 0:
                    check()
                if frame.pts is not None and frame.time_base:
                    t = as_ms(frame.pts, frame.time_base)
                    if pts_zero is None:
                        pts_zero = t
                    t -= pts_zero
                elif cfr:
                    t = round(Fraction(index * 1000, 1) / rate)
                else:
                    raise invalid_video("无法获取可靠的画面时间，请重新导出视频")
                if t > MAX_DURATION:
                    raise invalid_video("视频超过 60 秒")
                if t <= last_ms:
                    continue
                if last_ms >= 0:
                    last_delta = t - last_ms
                last_ms = t
                info.frames = index + 1
                yield index, t, frame
                start = time.monotonic()
            duration = last_ms + max(1, last_delta)
            if last_ms <= 0 or duration < 3000 or duration > MAX_DURATION + 100:
                raise invalid_video("请选择时长 3 至 60 秒的视频")
            info.duration_ms = duration
    except (av.error.FFmpegError, cv2.error, OverflowError, ValueError, OSError, ZeroDivisionError):
        raise invalid_video() from None


def sample_video(path, windows=None, check=lambda: None):
    """Sample for the low-cost cloud review and calibration trials."""
    info, frames = VideoInfo(), []
    next_ms = total_bytes = 0
    interval = 1000 / (12 if windows else 5)
    for _, t, frame in decode(path, info, check):
        if t < next_ms or (windows and not any(left <= t <= right for left, right in windows)):
            continue
        item = encode(frame, t)
        total_bytes += len(item.jpeg)
        if total_bytes > 96 * 1024 * 1024:
            raise invalid_video("画面信息量过大，请裁剪视频")
        frames.append(item)
        next_ms = round((math.floor(t / interval) + 1) * interval)
    if not windows and sum(f.sharpness >= 12 for f in frames) < 4:
        raise Reshoot("画面太暗、过亮或缺少清晰细节。请在光线充足处拍摄完整的连续转弯。")
    return frames, info.duration_ms
