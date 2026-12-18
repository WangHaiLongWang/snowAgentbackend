"""Provision the versioned MediaPipe asset. Existing unknown files are never overwritten."""

import hashlib
import os
import tempfile
from pathlib import Path
from urllib.request import urlopen

from coach.config import POSE_SHA256, POSE_URL, settings


def ensure(config):
    if config.pose_ready:
        return config.pose_file
    path = config.pose_file
    if path.exists() or config.pose_sha256 != POSE_SHA256:
        raise SystemExit("Pose model hash mismatch. Check POSE_MODEL_PATH and POSE_MODEL_SHA256.")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".pose-", dir=path.parent)
    try:
        digest = hashlib.sha256()
        with os.fdopen(handle, "wb") as output, urlopen(POSE_URL, timeout=60) as source:
            while part := source.read(256 * 1024):
                output.write(part)
                digest.update(part)
        if digest.hexdigest() != POSE_SHA256:
            raise SystemExit("Unexpected pose model content")
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


if __name__ == "__main__":
    ensure(settings())
    print("Pose Landmarker asset ready")
