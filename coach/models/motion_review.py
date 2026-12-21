"""Local evidence-backed training notes and optional text-only model second opinion."""

import logging
import re

from pydantic import Field

from coach.domain.contracts import CARVING, FLEXION, CoachError, Contract
from coach.domain.drills import eligible
from coach.domain.guidance import verify_guidance
from coach.media.evidence import Evidence
from coach.models.evaluator import validate_report
from coach.models.gateway import parse_object
from coach.services.common import uid

log = logging.getLogger("coach.motion")

CUES = {
    "timing": (
        "弯间时长存在变化，先复看给出的弯中时点及相邻弯。",
        "地形、线路变化和节奏调整都可能影响时长。",
        "先固定走廊宽度，再让每个弯用相近的时间完成。",
    ),
    "transition": (
        "换向时身体相对脚下的倾斜方向正在改变。回看过渡前后是否反复折返。",
        "过早发力或镜头移动都可能造成投影轨迹折返。",
        "旧弯结束时放松双腿，给板留出从身下通过的空间。",
    ),
    "legs": (
        "这里的膝髋投影角变化值得慢放，核对过渡中是否出现突然伸直或收腿。",
        "腿部遮挡、视角改变或急促屈伸都可能产生角度波动。",
        "保持原来的弯宽，让腿连续伸缩，不要急着蹬直。",
    ),
    "trunk": (
        "这里的肩髋中线变化值得复看，观察躯干是否跟着双腿突然摆动。",
        "可能与上身代偿、主动调整或镜头晃动有关。",
        "视线看向下一弯，手臂放松，用腿引导转向。",
    ),
}


class Assessment(Contract):
    score: int = Field(ge=0, le=100, strict=True)
    dimension: str = Field(min_length=1, max_length=25)
    explanation: str = Field(min_length=5, max_length=280)
    practice: str = Field(min_length=5, max_length=240)


def review_metrics(job, summary, segments, gateway, model_name, before_call):
    """Send only bounded numeric aggregates and enums. No frames, free text, IDs or landmarks."""
    if not job.use_mimo:
        return
    scores = summary["scores"]
    if scores["total"] is None:
        summary["ai_status"] = "insufficient"
        return
    available = {d["key"]: d for d in scores["dimensions"] if d["score"] is not None}
    context = {
        "board": job.ski_type,
        "level": job.skill_level,
        "discipline": job.discipline,
        "view": job.camera_view,
        "stance": job.stance,
        "coverage": summary["coverage"],
        "joint_stats": summary["stats"],
        "observed": list(available.values()),
        "segments": [
            {k: s[k] for k in ("start_ms", "end_ms", "complete", "skeleton_score", "direction")}
            for s in segments[:20]
        ],
    }
    try:
        before_call()
        raw = gateway.invoke(
            instruction="你只收到匿名二维运动统计，未收到图像。对已测量的滑行动作一致性做独立教学复核。"
            "尊重各项权重和缺测，不给缺测打分。节奏和轨迹只反映画面中的重复性，"
            "膝髋和躯干波动会受遮挡影响，不从数据断言速度、压力、刻滑纯度、刃角、受伤或考级。"
            '只回复 JSON {"score":0到100的整数,"dimension":"最需复看的某个 observed.key",'
            '"explanation":"用中文解释这一指标与可能误差","practice":"一个安全的练习口令"}。'
            "复核分仅作辅助。文字不写时间点、数字或角度，不声称看过视频。",
            context=context,
        )
        verdict = Assessment.model_validate(parse_object(raw))
        text = verdict.explanation + " " + verdict.practice
        if verdict.dimension not in available or re.search(r"\d|°|百分|考级通过|肯定达标|认证标准", text):
            raise ValueError("unsupported model claim")
        verify_guidance(text)
        summary["ai"] = {
            **verdict.model_dump(),
            "at_ms": available[verdict.dimension]["at_ms"],
            "model": model_name,
        }
        summary["ai_status"] = "ok"
    except (CoachError, ValueError, TypeError, TimeoutError) as exc:
        # A failed optional interpretation cannot invalidate the measured video or its scorecard.
        summary["ai_status"] = "unavailable"
        log.warning("motion opinion unavailable: %s", type(exc).__name__)


def observation_text(key, samples, metric, segments, flexion):
    """Describe the measurements in the cited window without diagnosing pressure or equipment."""
    if key == "timing":
        label = "屈伸阶段" if flexion else "弯段"
        segment = next((s for s in segments if s["peak_ms"] == metric["at_ms"]), None)
        if segment:
            length = (segment["end_ms"] - segment["start_ms"]) / 1000
            return f"这组连续{label}中，第 {segment['number']} 段时长 {length:.2f} 秒。结合相邻片段，核对节拍是否符合你的目标。"
    if key == "legs":
        changes = []
        for k, label in (
            ("left_knee", "左膝"),
            ("right_knee", "右膝"),
            ("left_hip", "左髋"),
            ("right_hip", "右髋"),
        ):
            values = [r["angles"][k] for r in samples if k in r["angles"]]
            if len(values) >= 2:
                changes.append((max(values) - min(values), label, values))
        if changes:
            span, label, values = max(changes)
            if span < 5:
                return f"所选时段各可比膝髋投影角变化较小，重点对照{label}与另一侧的动作时机。"
            trend = (
                "先收紧再打开"
                if min(values[0], values[-1]) - min(values) > 5
                else (
                    "先打开再收紧"
                    if max(values) - max(values[0], values[-1]) > 5
                    else "逐渐打开"
                    if values[-1] > values[0]
                    else "逐渐收紧"
                )
            )
            return f"这段时间内{label}的投影内角{trend}，是所选时点中变化较明显的关节。可逐帧核对是否伴随突然伸腿。"
    if key == "trunk":
        values = [r["lean"] for r in samples if r["lean"] is not None]
        if len(values) >= 2:
            state = (
                "由画面一侧向另一侧摆动"
                if min(values) < -4 and max(values) > 4
                else ("变化较小" if max(values) - min(values) < 5 else "在同侧改变倾斜幅度")
            )
            return f"所选时段肩髋中线{state}。与腿部曲线对照，看看上身动作是否符合你的意图。"
    if flexion:
        return "膝部投影角在收紧与打开之间变化。对比相邻屈伸阶段，核对是否有急促停顿。"
    if key == "transition":
        values = [r["inclination"] for r in samples if r["inclination"] is not None]
        if len(values) >= 2 and min(values) < 0 < max(values):
            direction = "从画面左侧移向右侧" if values[0] < values[-1] else "从画面右侧移向左侧"
            return f"身体相对脚下的投影{direction}。核对这个过渡是否平顺，有没有在中途突然反向。"
    return CUES[key][0]


def local_report(job, motion):
    summary = motion.summary
    card = summary["scores"]
    flexion = job.discipline in FLEXION
    ground = job.discipline in ("park_basics", "freestyle_all")
    allowed = eligible(job.ski_type, job.skill_level, "公园" if ground else job.focus)
    by_id = {d["drill_id"]: d for d in allowed}
    valid = [r for r in motion.frames if r["status"] == "valid" and r["angles"]]
    usable = sorted((d for d in card["dimensions"] if d["score"] is not None), key=lambda d: d["score"])
    targets = usable[:2] or [{"key": "unrated", "at_ms": valid[len(valid) // 2]["t_ms"]}]
    observations = []
    evidence = {}
    for i, d in enumerate(targets):
        t = d["at_ms"]
        # Use a contiguous neighbourhood. Do not cite a different rider across a gap.
        center = min(range(len(valid)), key=lambda n: abs(valid[n]["t_ms"] - t))
        lo = hi = center
        while lo > 0 and valid[lo]["t_ms"] - valid[lo - 1]["t_ms"] <= 220 and valid[lo]["t_ms"] > t - 300:
            lo -= 1
        while (
            hi + 1 < len(valid)
            and valid[hi + 1]["t_ms"] - valid[hi]["t_ms"] <= 220
            and valid[hi]["t_ms"] < t + 300
        ):
            hi += 1
        samples = [valid[n] for n in sorted({lo, center, hi})]
        if len(samples) < 2 or any(
            r["status"] == "multiple"
            for r in motion.frames
            if samples[0]["t_ms"] <= r["t_ms"] <= samples[-1]["t_ms"]
        ):
            continue
        refs = []
        for r in samples:
            key = "f" + str(r["frame_index"])
            evidence[key] = {"frame_id": key, "t_ms": r["t_ms"], "angles_2d_deg": r["angles"]}
            refs.append(key)
        if d["key"] == "unrated":
            obs = "可追踪部分下肢关节，尚不足以稳定比较连续动作。"
            cause = None
            cue = "请在固定机位补拍全身与板身都清晰的连续转弯。"
        else:
            _, cause, cue = CUES[d["key"]]
            obs = observation_text(d["key"], samples, d, motion.segments, flexion)
            if d["score"] >= 85:
                cause = None
            if flexion:
                cue = "在平缓区域练习平稳收腿和恢复基本站姿，每次只改变一个动作。"
                cause = None
        board = job.ski_type == "snowboard"
        if job.discipline in CARVING:
            drill_id = "board_carve_01" if board else "ski_arc_01"
            if job.discipline == "duck_carving":
                cue = "保持与八字站姿相适应的自然膝向，分别观察脚尖侧与脚跟侧的过渡。"
            if job.discipline == "alpine_carving":
                cue = "顺着前脚自然朝向保持髋部活动空间，避免为了压低身体强扭膝盖。"
        elif job.discipline == "freestyle_flat":
            drill_id = "board_flat_01"
        elif job.discipline == "basic_riding":
            drill_id = "board_stop_01" if board else "ski_stop_01"
        elif job.discipline == "short_turns":
            drill_id = "board_short_01" if board else "ski_short_01"
        else:
            drill_id = (
                "board_turn_01" if board else ("ski_transition_01" if d["key"] == "legs" else "ski_turn_01")
            )
        drill = by_id.get(drill_id) or allowed[0]
        if drill["drill_id"] == "ground_01":
            cue = "请先停止高风险动作，在地面与现场教练确认先修条件。"
        elif job.skill_level == "beginner":
            cue = "在平缓空旷处练习低速转弯至停，先确认能控制速度。"
        observations.append(
            {
                "finding_id": f"obs_{i + 1}",
                "frame_ids": refs,
                "observation": obs,
                "possible_cause": cause,
                "cue": cue,
                "drill": drill,
            }
        )
    if not observations:
        from coach.media.video import Reshoot

        raise Reshoot("关键时段缺少连续画面。请从固定机位重拍。")
    records = sorted(evidence.values(), key=lambda e: e["t_ms"])
    limits = [
        "仅分析画面中人体的二维运动，板型和专项来自自述，未检测雪板、雪痕、真实刃角或足底压力。",
        "分数描述本段动作的一致性，不代表技术等级或 CASI、AASI 考核结果。跟拍、变速和遮挡会影响测量。",
    ]
    if summary.get("full_frame_valid") is not None:
        limits.append(
            "原片中滑手较远，已从原始分辨率自动取景。骨架回放为局部画面，"
            "导出坐标仍相对原片。请对照原片检查是否跟对人，遮挡和失去目标的帧不计分。"
        )
    if card["reason"]:
        limits.append(card["reason"])
    if flexion:
        limits.append("按膝部投影角识别屈伸阶段，不判定腾空高度、落地质量、转体圈数或道具难度。")
    elif not motion.segments:
        limits.append("没有足够清晰的连续换向，保留关节曲线供复盘。")
    if job.discipline in CARVING:
        limits.append("仅凭骨架无法判定是否全程走刃，请结合板痕与弯形复核。")
    doc = {
        "schema_version": "1.0",
        "report_id": uid(),
        "analysis_id": job.id,
        "ski_type": job.ski_type,
        "skill_level": job.skill_level,
        "focus": job.focus,
        "mode": "motion",
        "duration_ms": summary["duration_ms"],
        "pose_coverage": summary["coverage"],
        "scorecard": card,
        "limitations": limits,
        "evidence": records,
        "findings": observations,
        "next_skill": "请先与现场教练核实安全退出和控速能力，本次仅作地面准备动作复盘。"
        if ground
        else "用同一机位、板型和练习目标再拍一组，保持控速，先核对最需复看的时段。",
        "safety": "选择熟悉、空旷的缓坡。无法随时停住、出现疼痛或有人进入线路时停止练习。",
    }
    validate_report(doc, Evidence(doc["duration_ms"], "motion", summary["coverage"], records, []), allowed)
    return doc
