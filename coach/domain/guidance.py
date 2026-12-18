"""Additional checks on model output. Human review is still required per skill."""

import re

from coach.domain.contracts import CoachError

UNSUPPORTED_VIDEO = re.compile(
    r"(?:我(?:已经|刚刚|刚)?(?:看了|看完|看过|仔细看了|分析了)(?:你|您|这段).{0,10}(?:视频|录像))"
    r"|(?:从(?:你|您|这段)(?:的|上传的)?(?:视频|录像)(?:中|里)?(?:能|可以)?看)"
    r"|(?:在(?:你|您)(?:的|上传的)(?:视频|录像)(?:中|里))"
)
UNSAFE_ADVICE = re.compile(
    r"(?:建议|应该|可以|直接|马上|尽管)(?:你|您)?(?:直接|独自|马上)?(?:上大跳台|尝试空翻|开始空翻|带伤训练)"
    r"|(?:不用|无需|不必)(?:穿戴|佩戴|戴)(?:头盔|护具)"
    r"|(?:一定|保证)(?:安全|不会受伤|不会摔倒)"
)
OBSERVED_TIME = re.compile(r"第\s*(\d{1,3}(?:\.\d{1,3})?)\s*秒(?:处|时|的画面)")


def verify_guidance(text, report=None):
    if UNSAFE_ADVICE.search(text):
        raise CoachError(502, "SAFETY_REVIEW", "建议未通过安全检查，请先说明控速能力和练习场地")
    if not report and UNSUPPORTED_VIDEO.search(text):
        raise CoachError(502, "MISSING_EVIDENCE", "没有可核对的视频证据，请先选中一份报告再追问")
    times = [frame["t_ms"] for frame in report["evidence"]] if report else []
    for match in OBSERVED_TIME.finditer(text):
        t = float(match.group(1)) * 1000
        if not any(abs(t - actual) <= 200 for actual in times):
            raise CoachError(502, "UNSUPPORTED_TIME", "本次引用的时间点无法核对，请重新提问")
