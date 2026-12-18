"""Private assessment of one authorized clip before the public release gate.

Default processing is local only. A separately authorized cloud trial never inserts
a report into a user's history, creates a release receipt or changes a capability.
"""

import argparse
import json
import time
from pathlib import Path
from types import SimpleNamespace

from coach.config import MAX_UPLOAD, settings
from coach.domain.contracts import CoachError, UploadInput
from coach.media.evidence import collect
from coach.media.video import Reshoot
from coach.models.evaluator import evaluate
from coach.models.gateway import Gateway
from coach.release import version
from coach.services.common import uid


def run(config, args):
    source = args.video
    if (
        not source.is_file()
        or source.suffix.lower() not in (".mov", ".mp4")
        or source.stat().st_size > MAX_UPLOAD
    ):
        raise SystemExit("Requires a local MP4 or MOV up to 50 MiB")
    if args.output.exists():
        raise SystemExit("Choose a new output filename")
    if args.authorize_cloud:
        marker = config.root / "vision.verified"
        if (
            not config.vision_configured
            or not marker.is_file()
            or marker.read_text(encoding="ascii").strip() != config.vision_fingerprint
        ):
            raise SystemExit("Run python -m coach.probe --vision first")
    if args.mode == "fused" and not config.pose_ready:
        raise SystemExit("Pose model unavailable")
    body = UploadInput(
        ski_type=args.board,
        skill_level=args.level,
        focus=args.focus,
        discipline=args.skill,
        camera_view=args.view,
        stance=args.stance,
        allow_cloud_frames=args.authorize_cloud,
    )
    job = SimpleNamespace(id=uid(), **body.model_dump())
    start = time.monotonic()
    stages = {}
    result = {"analysis_id": job.id, "version": version(config)}

    def stage(name):
        stages[name] = round(time.monotonic() - start, 3)

    try:
        evidence = collect(
            source, config, f"{body.ski_type}:{body.discipline}", stage, lambda: None, trial_mode=args.mode
        )
        if not args.authorize_cloud:
            result.update(status="local_only", evidence=evidence.records, pose_coverage=evidence.coverage)
        else:
            doc = evaluate(job, evidence, Gateway(config), lambda: None, stage)
            result.update(status="succeeded", report=doc)
    except Reshoot as reason:
        result.update(status="needs_reshoot", guidance=str(reason))
    except CoachError as err:
        result.update(status="failed", error=err.payload())
    result.update(stage_started_seconds=stages, elapsed_seconds=round(time.monotonic() - start, 3))
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(result["status"])
    if result["status"] == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--board", choices=("ski", "snowboard"), required=True)
    parser.add_argument("--level", choices=("beginner", "intermediate", "advanced"), required=True)
    parser.add_argument("--skill", choices=("turns", "carving"), required=True)
    parser.add_argument("--focus", required=True)
    parser.add_argument("--view", choices=("side", "rear", "front", "unknown"), required=True)
    parser.add_argument("--stance", choices=("regular", "goofy", "unknown"), default="unknown")
    parser.add_argument("--mode", choices=("fused", "vision_only"), default="fused")
    parser.add_argument(
        "--authorize-cloud",
        action="store_true",
        help="Confirm permission to send necessary masked key frames to the verified provider",
    )
    run(settings(), parser.parse_args())
