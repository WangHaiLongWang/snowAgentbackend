"""Private assessment of one authorized clip before the public release gate.

Default processing is local only. A separately authorized cloud trial never inserts
a report into a user's history, creates a release receipt or changes a capability.
"""

import argparse
import json
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

from coach.config import MAX_UPLOAD, settings
from coach.domain.contracts import CoachError, Discipline, UploadInput
from coach.media.evidence import collect
from coach.media.motion import process_motion
from coach.media.video import Reshoot
from coach.models.evaluator import evaluate
from coach.models.gateway import Gateway
from coach.models.motion_review import local_report, review_metrics
from coach.release import version
from coach.services.common import uid


def run(config, args):
    source = args.video
    if (
        not source.is_file()
        or source.suffix.lower() not in (".mov", ".mp4", ".webm")
        or source.stat().st_size > MAX_UPLOAD
    ):
        raise SystemExit("Requires a local MP4, WebM or MOV up to 50 MiB")
    if args.output.exists():
        raise SystemExit("Choose a new output filename")
    if args.mode == "motion" and args.authorize_cloud:
        raise SystemExit(
            "Local motion never sends images. Use --review-metrics for optional text-only review."
        )
    if args.mode != "motion" and (args.skeleton or args.review_metrics):
        raise SystemExit("--skeleton and --review-metrics require --mode motion")
    if args.mode != "motion" and args.skill not in {"turns", "carving"}:
        raise SystemExit("Select --mode motion for this discipline")
    if args.skeleton and (
        args.skeleton.exists() or args.skeleton.suffix.lower() != ".mp4" or args.skeleton == args.output
    ):
        raise SystemExit("Choose a new MP4 filename for the skeleton")
    if args.authorize_cloud:
        marker = config.root / "vision.verified"
        if (
            not config.vision_configured
            or not marker.is_file()
            or marker.read_text(encoding="ascii").strip() != config.vision_fingerprint
        ):
            raise SystemExit("Run python -m coach.probe --vision first")
    if args.mode in ("fused", "motion") and not config.pose_ready:
        raise SystemExit("Pose model unavailable")
    body = UploadInput(
        ski_type=args.board,
        skill_level=args.level,
        focus=args.focus,
        discipline=args.skill,
        camera_view=args.view,
        stance=args.stance,
        allow_cloud_frames=args.authorize_cloud,
        analysis_mode="motion" if args.mode == "motion" else "coach",
        allow_local_analysis=args.mode == "motion",
        use_mimo=args.review_metrics,
    )
    job = SimpleNamespace(id=uid(), **body.model_dump())
    start = time.monotonic()
    stages = {}
    result = {"analysis_id": job.id, "version": version(config)}

    def stage(name):
        stages[name] = round(time.monotonic() - start, 3)

    try:
        motion = None
        if args.mode in ("motion", "fused"):
            with tempfile.TemporaryDirectory(prefix="snow-motion-") as folder:
                rendered = Path(folder) / "overlay.mp4"
                motion = process_motion(
                    source, rendered, job, config, stage, lambda: None, lambda p: None, trial_mode=args.mode
                )
                evidence = motion.evidence
                if args.mode == "motion":
                    doc = local_report(job, motion)
                    if args.review_metrics:
                        review_metrics(
                            job,
                            motion.summary,
                            motion.segments,
                            Gateway(config),
                            config.chat_model,
                            lambda: None,
                        )
                    result.update(
                        status="succeeded",
                        report=doc,
                        summary=motion.summary,
                        segments=motion.segments,
                        frames=motion.frames,
                    )
                    if args.skeleton:
                        with args.skeleton.open("xb") as dest, rendered.open("rb") as src:
                            shutil.copyfileobj(src, dest)
        else:
            evidence = collect(
                source,
                config,
                f"{body.ski_type}:{body.discipline}",
                stage,
                lambda: None,
                trial_mode=args.mode,
            )
        if args.mode != "motion":
            if not args.authorize_cloud:
                result.update(
                    status="local_only", evidence=evidence.records, pose_coverage=evidence.coverage
                )
            else:
                doc = evaluate(job, evidence, Gateway(config), lambda: None, stage)
                if motion and evidence.mode == "fused":
                    doc["scorecard"] = motion.summary["scores"]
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
    parser.add_argument(
        "--level", choices=("beginner", "intermediate", "advanced", "expert"), required=True
    )
    parser.add_argument("--skill", choices=get_args(Discipline), required=True)
    parser.add_argument("--focus", required=True)
    parser.add_argument("--view", choices=("side", "rear", "front", "unknown"), required=True)
    parser.add_argument("--stance", choices=("regular", "goofy", "unknown"), default="unknown")
    parser.add_argument("--mode", choices=("motion", "fused", "vision_only"), default="fused")
    parser.add_argument("--skeleton", type=Path, help="Also save the local H.264 skeleton overlay")
    parser.add_argument("--review-metrics", action="store_true", help="Allow text-only aggregate review")
    parser.add_argument(
        "--authorize-cloud",
        action="store_true",
        help="Confirm permission to send necessary masked key frames to the verified provider",
    )
    run(settings(), parser.parse_args())
