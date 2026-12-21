from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

SkiType = Literal["ski", "snowboard"]
Level = Literal["beginner", "intermediate", "advanced", "expert"]
Discipline = Literal[
    "turns",
    "short_turns",
    "carving",
    "basic_riding",
    "duck_carving",
    "alpine_carving",
    "park_basics",
    "freestyle_flat",
    "freestyle_all",
    "alpine_descend",
]
BOARD_ONLY = {"duck_carving", "alpine_carving", "park_basics", "freestyle_flat", "freestyle_all"}
FLEXION = {"park_basics", "freestyle_flat", "freestyle_all", "basic_riding"}
CARVING = {"carving", "duck_carving", "alpine_carving"}
Identifier = Annotated[str, StringConstraints(pattern="^[a-zA-Z0-9_-]{1,80}$")]
SKIS = {"双板": "ski", "单板": "snowboard"}
LEVELS = {
    "初级": "beginner",
    "中级": "intermediate",
    "高级": "advanced",
    "专家": "expert",
    "顶级": "expert",
}
LABELS = {
    "ski": "双板",
    "snowboard": "单板",
    "beginner": "初级",
    "intermediate": "中级",
    "advanced": "高级",
    "expert": "专家",
}


class CoachError(Exception):
    def __init__(self, status, code, message, retryable=False, retry_after=0):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after

    def payload(self):
        return {"code": self.code, "message": self.message, "retryable": self.retryable}


def missing():
    return CoachError(404, "NOT_FOUND", "记录不存在或已删除")


def conflict(msg="该请求正在处理，请稍后重试"):
    return CoachError(409, "CONFLICT", msg)


def invalid(msg="请检查输入参数"):
    return CoachError(422, "INVALID_INPUT", msg)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class NewConversation(Contract):
    analysis_id: Identifier | None = None


class ChatInput(NewConversation):
    message: str = Field(min_length=1, max_length=2400)
    finding_id: Identifier | None = None
    model: str | None = Field(default=None, max_length=100)


class Skill(Contract):
    ski_type: SkiType
    skill_level: Level


class UploadInput(Skill):
    focus: str = Field(min_length=1, max_length=180)
    discipline: Discipline = "turns"
    camera_view: Literal["side", "rear", "front", "unknown"]
    stance: Literal["regular", "goofy", "unknown"] = "unknown"
    allow_cloud_frames: bool = False
    analysis_mode: Literal["motion", "coach"] = "coach"
    allow_local_analysis: bool = False
    use_mimo: bool = False
    previous_analysis_id: Identifier | None = None

    @model_validator(mode="after")
    def check_stance(self):
        if self.ski_type == "ski" and self.stance != "unknown":
            raise ValueError("双板不需要设置前脚")
        if self.ski_type == "ski" and self.discipline in BOARD_ONLY:
            raise ValueError("请选择与板型一致的专项")
        if self.analysis_mode == "motion" and self.allow_cloud_frames:
            raise ValueError("本地分析不接受云端画面授权")
        if self.analysis_mode == "coach" and (self.use_mimo or self.allow_local_analysis):
            raise ValueError("本地授权与云端模式不能混用")
        return self


class RetryMotionInput(Contract):
    allow_local_analysis: bool = Field(strict=True)


class TemplateInput(Contract):
    name: str | None = Field(min_length=1, max_length=80)


class PlanInput(Contract):
    goals: str = Field(min_length=1, max_length=400)
    ski_type: SkiType | None = None
    # Accepted for clients predating training days. Never infer ability from a default.
    skill_level: Level | None = None
    sessions_per_week: int | None = Field(default=None, ge=1, le=7, strict=True)
    minutes_per_session: int | None = Field(default=None, ge=15, le=180, strict=True)
    analysis_id: Identifier | None = None
    previous_plan_id: Identifier | None = None


class DayLesson(Contract):
    title: str = Field(min_length=2, max_length=60)
    prerequisite: str = Field(min_length=3, max_length=180)
    readiness_test: str = Field(min_length=5, max_length=220)
    warning: str = Field(min_length=5, max_length=180)
    terrain: str = Field(min_length=2, max_length=100)
    steps: list[Annotated[str, StringConstraints(min_length=4, max_length=180)]] = Field(
        min_length=2, max_length=4
    )
    success_criterion: str = Field(min_length=6, max_length=240)
    regress: str = Field(min_length=4, max_length=200)
    stop_if: str = Field(min_length=4, max_length=160)


class TrainingDay(DayLesson):
    day: int
    drill_id: Identifier


class CheckInput(Contract):
    drill_id: Identifier
    attempts: int = Field(strict=True, ge=1, le=100)
    successes: int = Field(strict=True, ge=0, le=100)
    notes: str = Field(default="", max_length=600)
    analysis_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_counts(self):
        if self.successes > self.attempts:
            raise ValueError("成功次数不得大于练习次数")
        return self
