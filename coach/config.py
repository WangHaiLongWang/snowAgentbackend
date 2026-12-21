"""Configuration shared by Flask, ASGI, migrations and the worker."""

import hashlib
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
POSE_SHA256 = "5134a3aad27a58b93da0088d431f366da362b44e3ccfbe3462b3827a839011b1"
POSE_URL = "https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_full/float16/1/pose_landmarker_full.task"
API = "/api/agent/v2"
COOKIE = "snow_coach"
MAX_UPLOAD = 50 * 1024 * 1024
REQUEST_LIMIT = MAX_UPLOAD + 256 * 1024
DAY = 86400
LEASE_SECONDS = 90
PROMPT_VERSION = "zh-1.0"
SKILLS = ("ski:turns", "snowboard:turns", "ski:carving", "snowboard:carving")


def flag(value):
    return str(value).lower() in ("true", "1", "yes", "on")


def split_list(value):
    return tuple(dict.fromkeys(x.strip() for x in value.split(",") if x.strip()))


def valid_endpoint(url):
    parsed = urlsplit(url)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    return bool(
        parsed.hostname
        and not parsed.username
        and not parsed.password
        and (parsed.scheme == "https" or (local and parsed.scheme == "http"))
        and not parsed.query
        and not parsed.fragment
    )


@lru_cache(maxsize=4)
def verified_file(path, size, mtime, sha256):
    return hashlib.sha256(path.read_bytes()).hexdigest() == sha256


@dataclass(frozen=True)
class Settings:
    root: Path
    database_url: str = field(repr=False)
    media: Path
    pose_file: Path
    production: bool = False
    origins: tuple = ()
    chat_key: str = field(default="", repr=False)
    chat_base: str = ""
    chat_model: str = "mimo-v2.6-pro"
    models: tuple = ()
    vision_key: str = field(default="", repr=False)
    vision_base: str = ""
    vision_model: str = ""
    video_enabled: bool = False
    local_motion_enabled: bool = False
    released_skills: tuple = ()
    qualitative_skills: tuple = ()
    session_days: int = 30
    retention_days: int = 30
    media_hours: int = 24
    max_daily_calls: int = 100
    pose_sha256: str = POSE_SHA256

    @property
    def pose_ready(self):
        try:
            st = self.pose_file.stat()
            return verified_file(self.pose_file, st.st_size, st.st_mtime_ns, self.pose_sha256)
        except OSError:
            return False

    @property
    def text_ready(self):
        return bool(self.chat_key and self.chat_model and valid_endpoint(self.chat_base))

    @property
    def vision_configured(self):
        return bool(self.vision_key and self.vision_model and valid_endpoint(self.vision_base))

    @property
    def vision_fingerprint(self):
        return hashlib.sha256(
            f"{self.vision_base}|{self.vision_model}|{PROMPT_VERSION}".encode()
        ).hexdigest()

    @property
    def vision_ready(self):
        if not self.video_enabled or not self.vision_configured or not self.released_skills:
            return False
        try:
            fingerprint = (self.root / "vision.verified").read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return False
        return fingerprint == self.vision_fingerprint

    def modes_for(self, skill):
        from coach.release import approved

        if not self.vision_ready or skill not in SKILLS or skill not in self.released_skills:
            return set()
        discipline = skill.split(":")[1]
        modes = set()
        if self.pose_ready and approved(self, discipline, "fused"):
            modes.add("fused")
        if skill in self.qualitative_skills and approved(self, discipline, "vision_only"):
            modes.add("vision_only")
        return modes

    def available_skills(self):
        return [s for s in self.released_skills if self.modes_for(s)]


def settings(env=None):
    # Read .env once per process startup. Do not mutate inherited API keys.
    if env is None:
        env = dict(os.environ)
        if env.get("AGENT_ENV", env.get("FLASK_ENV")) != "production":
            file = {k: v for k, v in dotenv_values(ROOT / ".env").items() if v is not None}
            env = {**file, **env}
            # Keep a local endpoint and its credentials together across Flask reloads.
            for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"):
                if key in file:
                    env[key] = file[key]
    get = env.get
    prod = get("AGENT_ENV", get("FLASK_ENV")) == "production"
    root = Path(get("AGENT_DATA_ROOT") or Path.home() / ".snowagent").expanduser().resolve()
    media = Path(get("AGENT_MEDIA_ROOT") or root / "media").expanduser().resolve()
    model = get("OPENAI_MODEL") or "mimo-v2.6-pro"
    models = split_list(
        get("AGENT_CHAT_MODELS") or (model + (",mimo-v2.6-flash" if model == "mimo-v2.6-pro" else ""))
    )
    origins = get("AGENT_ORIGINS") or (
        ""
        if prod
        else ",".join(
            f"http://{host}:{port}" for host in ("localhost", "127.0.0.1") for port in (5174, 5000, 8000)
        )
    )
    if prod and not origins:
        raise ValueError("AGENT_ORIGINS is required for production")
    db_url = get("AGENT_DATABASE_URL") or f"sqlite:///{(root / 'coach.sqlite3').as_posix()}"
    if db_url == get("DATABASE_URL") or "instance/app.db" in db_url.replace("\\", "/").lower():
        raise ValueError("Agent data requires a separate database")
    share_endpoint = flag(get("VISION_USE_CHAT_ENDPOINT"))
    return Settings(
        root=root,
        media=media,
        database_url=db_url,
        production=prod,
        origins=split_list(origins),
        pose_file=Path(get("POSE_MODEL_PATH") or ROOT.parent / ".venv" / "pose_landmarker_full.task")
        .expanduser()
        .resolve(),
        pose_sha256=get("POSE_MODEL_SHA256") or POSE_SHA256,
        chat_key=get("OPENAI_API_KEY", ""),
        chat_model=model,
        models=tuple(dict.fromkeys((model, *models))),
        chat_base=get("OPENAI_BASE_URL", "").rstrip("/"),
        vision_key=get("OPENAI_API_KEY" if share_endpoint else "VISION_API_KEY", ""),
        vision_model=get("VISION_MODEL") or (model if share_endpoint else ""),
        vision_base=get("OPENAI_BASE_URL" if share_endpoint else "VISION_BASE_URL", "").rstrip("/"),
        video_enabled=flag(get("VIDEO_ANALYSIS_ENABLED")),
        local_motion_enabled=flag(get("LOCAL_MOTION_ENABLED", "false" if prod else "true")),
        released_skills=split_list(get("VIDEO_REVIEWED_SKILLS", "")),
        qualitative_skills=split_list(get("VISION_ONLY_SKILLS", "")),
        max_daily_calls=int(get("AGENT_DAILY_CALLS", 100)),
    )
