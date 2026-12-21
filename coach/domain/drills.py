"""Versioned drill catalogue. The model may select only an eligible identifier."""

from coach.domain.contracts import invalid

DRILL_VERSION = "snow-2"
LEVELS = ("beginner", "intermediate", "advanced", "expert")


def drill(key, name, terrain, dose, criterion, stop="出现疼痛、下方有人或不能按计划停住时立即中止"):
    return {
        "drill_id": key,
        "name": name,
        "terrain": terrain,
        "dose": dose,
        "success_criterion": criterion,
        "stop_if": stop,
    }


EASY = "空旷平整、能随时安全停下的初级缓坡"
FLAT = "封闭或划定的平坦练习区，现场教练陪同"
CATALOG = {
    "ski": [
        (
            0,
            drill(
                "ski_stop_01",
                "左右转弯至停",
                EASY,
                "两个方向各做 3 次，每次停稳后再开始",
                "左右均可在指定区域停稳，不抢速度",
            ),
        ),
        (
            1,
            drill(
                "ski_turn_01",
                "固定走廊节奏弯",
                EASY,
                "每组 4 个圆弯，做 2 组",
                "两组均能保持近似弯宽和可控速度，随时能出弯停下",
            ),
        ),
        (
            1,
            drill(
                "ski_transition_01",
                "缓坡连续圆弯",
                EASY,
                "每组 4 次过渡，共 2 组，组间复看",
                "每组至少 3 次过渡平顺，维持原有弯宽和控速",
            ),
        ),
        (
            2,
            drill(
                "ski_arc_01",
                "不同弧度的刻滑衔接",
                EASY,
                "交替做 3 个大弧和 3 个中弧，做 2 组",
                "能主动调整走线，两侧均能控制出弯点并停住",
            ),
        ),
    ],
    "snowboard": [
        (
            0,
            drill(
                "board_stop_01",
                "脚跟刃与脚尖刃侧滑至停",
                EASY,
                "两刃各做 3 次，组间休息",
                "两刃均能在指定区域独立控速并停稳",
            ),
        ),
        (
            1,
            drill(
                "board_turn_01",
                "连续换刃圆弯",
                EASY,
                "每组做 4 个左右交替弯，共 2 组",
                "两侧均能完成弧线，在可控走廊内随时能减速停车",
            ),
        ),
        (
            1,
            drill(
                "board_carve_01",
                "单刃浅弧与退出",
                EASY,
                "脚尖刃、脚跟刃各做 3 个浅弧",
                "两刃均能按计划平顺结束弧线，不依赖突然横甩",
            ),
        ),
        (
            2,
            drill(
                "board_flat_01",
                "正反脚低速平衡与回正",
                FLAT,
                "教练确认先修能力后，两侧各 3 次",
                "两侧均能平稳恢复基础站姿并停住",
            ),
        ),
    ],
}
CATALOG["ski"].append(
    (
        1,
        drill(
            "ski_short_01",
            "双板窄走廊节奏弯",
            EASY,
            "每组连续六弯，做两组，组间看回放",
            "两组都能用双腿连续引导转向，弯宽接近，并能按计划结束滑行",
        ),
    )
)
CATALOG["snowboard"].append(
    (
        1,
        drill(
            "board_short_01",
            "单板控速搓雪小回转",
            EASY,
            "先做六个中弯，再保持控速做六个短弯",
            "脚尖刃和脚跟刃均能平顺收尾，换弯不靠突然横甩，随时可以停住",
        ),
    )
)

GROUND = drill(
    "ground_01",
    "地面平衡与退出路线复核",
    FLAT,
    "不进入跳台或道具区域，先与现场教练核对 1 次场地和先修能力",
    "教练确认控速、随时退出和安全停住的能力。该练习不构成上道具许可",
    "没有现场指导、落地区不明、疼痛或疲劳时停止",
)


def eligible(ski_type, level, goal=""):
    if any(x in goal.lower() for x in ("公园", "跳台", "道具", "空翻", "park", "跳跃", "疼痛", "受伤")):
        return [GROUND]
    return [d for minimum, d in CATALOG[ski_type] if LEVELS.index(level) >= minimum]


def pick(options, key):
    item = next((d for d in options if d["drill_id"] == key), None)
    if not item:
        raise invalid("当前专项或水平没有符合条件的练习")
    return item
