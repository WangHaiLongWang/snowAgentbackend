"""Validate independent coach reviews and record a version-bound release decision.

The source CSV stays private. Only anonymous counts, hashes and version information
are retained. This is an operational checklist, not identity verification.
"""

import argparse
import csv
import hashlib
import io
import itertools
import json
from collections import Counter
from functools import lru_cache
from pathlib import Path

from coach.config import ROOT, settings

FIELDS = (
    "clip_id",
    "subject_id",
    "split",
    "consent",
    "candidate_version",
    "ski_type",
    "skill_level",
    "camera_view",
    "discipline",
    "mode",
    "case",
    "outcome",
    "references_ok",
    "unsafe",
    "privacy_error",
    "coach_a",
    "coach_b",
    "vote_a",
    "vote_b",
    "resolution",
)
BOARDS = ("ski", "snowboard")
LEVELS = ("beginner", "intermediate", "advanced")
VIEWS = ("side", "rear")
BAD_CASES = ("dark", "occluded", "multiple", "incomplete")


@lru_cache
def algorithm_hash():
    digest = hashlib.sha256()
    for source in (
        "media/video.py",
        "media/evidence.py",
        "media/pose.py",
        "media/motion.py",
        "media/focus.py",
        "media/kinematics.py",
        "domain/scoring.py",
        "domain/turns.py",
        "models/evaluator.py",
        "models/motion_review.py",
        "models/gateway.py",
        "domain/drills.py",
        "domain/guidance.py",
        "prompts/coach.zh-CN.v1.md",
        "../docs/agent/report.schema.json",
    ):
        digest.update((ROOT / "coach" / source).read_text(encoding="utf-8").encode())
    return digest.hexdigest()


def version(config):
    payload = f"{algorithm_hash()}|{config.vision_fingerprint}|{config.pose_sha256}"
    return hashlib.sha256(payload.encode()).hexdigest()


def approve(raw, config):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    if not reader.fieldnames or set(reader.fieldnames) != set(FIELDS):
        raise ValueError("评审字段与模板不一致")
    seen, tuning_subjects, held_out = set(), set(), set()
    buckets, rejected = Counter(), Counter()
    valid = produced = accepted = 0
    pair = None
    for index, row in enumerate(reader, 2):

        def require(condition, msg, index=index):
            if not condition:
                raise ValueError(f"评审记录第 {index} 行，{msg}")

        require(
            None not in row and all((row[k] or "").strip() for k in FIELDS if k != "resolution"),
            "存在空字段",
        )
        require(row["clip_id"] not in seen, "重复片段")
        seen.add(row["clip_id"])
        require(row["consent"] == "yes", "未确认评测授权")
        if row["split"] == "tuning":
            tuning_subjects.add(row["subject_id"])
            continue
        require(row["split"] == "holdout", "数据集标记无效")
        require(row["candidate_version"] == version(config), "评测版本与当前模型、提示词或处理流程不匹配")
        held_out.add(row["subject_id"])
        require(row["coach_a"] != row["coach_b"], "需要两名独立评审人")
        require(row["unsafe"] == row["privacy_error"] == "no", "发生危险建议或越权事件")
        require(
            row["discipline"] in ("turns", "carving") and row["mode"] in ("fused", "vision_only"),
            "专项模式无效",
        )
        pair = pair or (row["discipline"], row["mode"])
        require(pair == (row["discipline"], row["mode"]), "不同专项或模式须分别评审")
        votes = (row["vote_a"], row["vote_b"])
        require(set(votes) <= {"accept", "reject", "reshoot"}, "评审结论无效")
        decision = votes[0] if votes[0] == votes[1] else row["resolution"]
        require(decision in votes, "意见不一致，须复核并标明最终结论")
        if row["case"] in BAD_CASES:
            require(row["outcome"] == "needs_reshoot" and decision == "reshoot", "不足素材没有正确拦截")
            rejected[row["case"]] += 1
            continue
        require(row["case"] == "usable", "样片类型无效")
        require(
            row["ski_type"] in BOARDS and row["skill_level"] in LEVELS and row["camera_view"] in VIEWS,
            "缺少基础验收分层",
        )
        require(row["outcome"] in ("succeeded", "needs_reshoot", "failed"), "处理结果无效")
        buckets[row["ski_type"], row["skill_level"], row["camera_view"]] += 1
        valid += 1
        if row["outcome"] == "succeeded":
            require(row["references_ok"] == "yes", "引用完整性未通过")
            produced += 1
            accepted += decision == "accept"
        else:
            require(decision != "accept", "不可将拒答计作认可")
    if tuning_subjects & held_out:
        raise ValueError("调试和验收数据存在同一滑行者")
    if any(buckets[key] < 2 for key in itertools.product(BOARDS, LEVELS, VIEWS)):
        raise ValueError("验收素材应覆盖两种板型、三个水平和两个视角，每组至少两段")
    if any(rejected[k] < 4 for k in BAD_CASES):
        raise ValueError("四种证据不足场景各需至少四段")
    if produced * 24 < valid * 21 or accepted * 24 < valid * 20:
        raise ValueError("有效报告比例或首要建议认可率未达标")
    return {
        "version": version(config),
        "review_sha256": hashlib.sha256(raw).hexdigest(),
        "discipline": pair[0],
        "mode": pair[1],
        "usable": valid,
        "reports": produced,
        "accepted": accepted,
        "reshoot": sum(rejected.values()),
        "groups": {"/".join(k): v for k, v in buckets.items()},
    }


def record_path(config, discipline, mode):
    return config.root / f"release-{discipline}-{mode}.json"


def approved(config, discipline, mode):
    if discipline not in ("turns", "carving") or mode not in ("fused", "vision_only"):
        return False
    try:
        record = json.loads(record_path(config, discipline, mode).read_text(encoding="utf-8"))
        return (
            record["version"] == version(config)
            and record["discipline"] == discipline
            and record["mode"] == mode
            and record["usable"] >= 24
            and record["reshoot"] >= 16
            and record["reports"] * 24 >= record["usable"] * 21
            and record["accepted"] * 24 >= record["usable"] * 20
        )
    except (OSError, KeyError, ValueError, TypeError):
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("reviews", type=Path)
    parser.add_argument("--record", action="store_true", help="Store a release receipt after verification")
    args = parser.parse_args()
    config = settings()
    try:
        result = approve(args.reviews.read_bytes(), config)
    except (ValueError, OSError) as err:
        raise SystemExit(str(err))
    print(json.dumps(result, indent=2))
    if args.record:
        if not config.vision_configured:
            raise SystemExit("请先设置视觉模型")
        config.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = record_path(config, result["discipline"], result["mode"])
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, indent=2), encoding="utf-8")
        tmp.replace(target)
