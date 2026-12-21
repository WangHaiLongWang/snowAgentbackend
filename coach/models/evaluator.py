import json
import re

from jsonschema import Draft202012Validator
from pydantic import Field

from coach.config import ROOT
from coach.domain.contracts import CoachError, Contract, Identifier
from coach.domain.drills import eligible, pick
from coach.domain.guidance import verify_guidance
from coach.media.video import Reshoot
from coach.models.gateway import parse_object
from coach.services.common import uid

SCHEMA = json.loads((ROOT / "docs" / "agent" / "report.schema.json").read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)
INSTRUCTION = """审阅按时间排列并已遮挡面部的滑雪证据帧。核实板型、是否在滑雪、动作阶段、能否判断学员目标。
如果画面不符、多人、静止、雪板不可辨或缺乏前后证据，只返回 {"reshoot": "具体原因和补拍方法"}。
否则仅输出一个 JSON 对象。最多三项观察，第一项是下一趟重点。每项只引用真实且按时间排序的至少两个帧编号。
观察只描述画面可见变化。可能原因可以为空。禁止写角度、精确数值、压力大小、伤病诊断或自行打分。
练习只能选择练习库里的 drill_id。输出格式为
{"limitations":["画面限制"],"findings":[{"frame_ids":["f01","f02"],"observation":"观察","possible_cause":null,
"cue":"短口令","drill_id":"从练习库选择"}],"next_skill":"达标后下一步","safety":"停止或退阶条件"}。
不要返回报告 ID、关节指标、时间、代码块或额外字段。"""


class Finding(Contract):
    frame_ids: list[Identifier] = Field(min_length=2, max_length=8)
    observation: str = Field(min_length=3, max_length=600)
    possible_cause: str | None = Field(default=None, min_length=1, max_length=600)
    cue: str = Field(min_length=1, max_length=200)
    drill_id: Identifier


class Evaluation(Contract):
    limitations: list[str] = Field(min_length=1, max_length=5)
    findings: list[Finding] = Field(min_length=1, max_length=3)
    next_skill: str = Field(min_length=1, max_length=600)
    safety: str = Field(min_length=1, max_length=600)


class MoreFootage(Contract):
    reshoot: str = Field(min_length=5, max_length=300)


def validate_report(doc, evidence, allowed):
    if not VALIDATOR.is_valid(doc):
        raise ValueError("schema")
    records = doc["evidence"]
    if (
        records != evidence.records
        or doc["mode"] != evidence.mode
        or doc["pose_coverage"] != evidence.coverage
    ):
        raise ValueError("untrusted measurements")
    times = {e["frame_id"]: e["t_ms"] for e in records}
    if (
        len(times) != len(records)
        or list(times.values()) != sorted(set(times.values()))
        or max(times.values()) >= doc["duration_ms"]
        or doc["duration_ms"] != evidence.duration
    ):
        raise ValueError("invalid times")
    if len({f["finding_id"] for f in doc["findings"]}) != len(doc["findings"]):
        raise ValueError("duplicate findings")
    for f in doc["findings"]:
        refs = f["frame_ids"]
        if not set(refs) <= times.keys() or refs != sorted(refs, key=times.get):
            raise ValueError("unknown or unordered evidence")
        if f["drill"] != pick(allowed, f["drill"]["drill_id"]):
            raise ValueError("exercise mismatch")
    text = json.dumps(
        [doc["findings"], doc["safety"], doc["next_skill"], doc["limitations"]], ensure_ascii=False
    )
    verify_guidance(text, doc)
    if re.search(
        r"\d\s*(°|度|km/h|m/s|公斤|牛顿|分[/／]|%|％)|确诊|骨折|韧带撕裂|直接上跳台|保证安全",
        text,
        re.IGNORECASE,
    ):
        raise ValueError("unsupported claim")


def evaluate(job, evidence, gateway, before_call, stage):
    allowed = eligible(job.ski_type, job.skill_level, job.focus)
    context = {
        "板型": job.ski_type,
        "自述水平": job.skill_level,
        "拍摄方向": job.camera_view,
        "站姿": job.stance,
        "目标": job.focus,
        "专项": job.discipline,
        "证据": evidence.records,
        "练习库": allowed,
        "模式": evidence.mode,
    }
    for attempt in range(2):
        stage("evaluate")
        before_call()
        raw = gateway.invoke(instruction=INSTRUCTION, context=context, frames=evidence.images)
        stage("validate")
        try:
            obj = parse_object(raw)
            if "reshoot" in obj:
                advice = MoreFootage.model_validate(obj).reshoot
                verify_guidance(advice)
                raise Reshoot(advice)
            result = Evaluation.model_validate(obj)
            limits = result.limitations.copy()
            if evidence.mode == "vision_only":
                limits.append("姿态关键点质量不足，本次仅作画面定性观察。")
            findings = [
                {
                    **item.model_dump(exclude={"drill_id"}),
                    "finding_id": f"obs_{i + 1}",
                    "drill": pick(allowed, item.drill_id),
                }
                for i, item in enumerate(result.findings)
            ]
            doc = {
                "schema_version": "1.0",
                "report_id": uid(),
                "analysis_id": job.id,
                "ski_type": job.ski_type,
                "skill_level": job.skill_level,
                "focus": job.focus,
                "mode": evidence.mode,
                "duration_ms": evidence.duration,
                "pose_coverage": evidence.coverage,
                "limitations": limits,
                "evidence": evidence.records,
                "findings": findings,
                "next_skill": result.next_skill,
                "safety": result.safety,
            }
            validate_report(doc, evidence, allowed)
            return doc
        except (ValueError, TypeError, CoachError):
            context["更正要求"] = (
                "上次输出未通过校验。仅使用已给帧编号和练习，按 JSON 结构重写，去除无依据的断言。"
            )
    raise CoachError(502, "REPORT_INVALID", "评价未通过证据核对，请稍后重试")


def compare(current_job, previous_job, doc, previous):
    matched = all(
        getattr(current_job, f) == getattr(previous_job, f)
        for f in ("ski_type", "discipline", "focus", "camera_view", "stance")
    )
    current, prior = doc["findings"][0], previous["findings"][0]
    comparable = (
        matched
        and current_job.camera_view != "unknown"
        and (current_job.ski_type == "ski" or current_job.stance != "unknown")
        and doc["mode"] == previous["mode"]
        and doc["mode"] in ("fused", "motion")
        and current["drill"]["drill_id"] == prior["drill"]["drill_id"]
    )
    return {
        "previous_analysis_id": previous_job.id,
        "comparable": comparable,
        "previous": prior["observation"],
        "current": current["observation"],
        "decision": (
            "按同一练习标准复核连续两组的控速与完成次数，达标后再尝试下一步。"
            if comparable
            else "动作目标、练习、机位、站姿或证据质量不一致。仅分别回看，请按相同条件复拍。"
        ),
    }
