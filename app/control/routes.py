from flask import current_app, jsonify
from sqlalchemy.exc import SQLAlchemyError

from app.control import bp
from app.server.extensions import db
from app.weather.store import read_weather


@bp.get("/debug/routes")
def debug_routes():
    """
    展示已注册的蓝图和路由（调试用）
    ---
    tags:
      - debug
    responses:
      200:
        description: blueprints and routes
    """
    if not (current_app.debug or current_app.testing):
        return jsonify({"error": "Not found"}), 404

    rules = []
    for rule in current_app.url_map.iter_rules():
        methods = sorted([m for m in rule.methods if m not in {"HEAD", "OPTIONS"}])
        rules.append(
            {
                "endpoint": rule.endpoint,
                "methods": methods,
                "rule": str(rule),
            }
        )

    blueprints = sorted(current_app.blueprints)
    return jsonify({"blueprints": blueprints, "routes": sorted(rules, key=lambda r: r["rule"])})


@bp.errorhandler(404)
def not_found(_error):
    return jsonify({"error": "Not found"}), 404


@bp.errorhandler(500)
def internal_error(_error):
    return jsonify({"error": "Internal server error"}), 500


# ==================== 雪场相关 API ====================


@bp.get("/api/resort/<resort_id>/weather")
def get_resort_weather(resort_id: str):
    """查询本地雪场天气快照，禁止请求上游或生成占位数据。"""
    try:
        data = read_weather(resort_id)
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.error("weather storage unavailable: %s", type(exc).__name__)
        return jsonify({"error": "天气数据暂时不可用"}), 503
    if data is None:
        return jsonify({"error": "雪场不存在"}), 404
    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/resort/<resort_id>/map")
def get_resort_map(resort_id: str):
    """获取雪场地图信息"""
    # 模拟地图数据，实际项目中应该存储真实的地图图片URL或使用地图服务
    map_data = {
        "imageUrl": f"https://via.placeholder.com/800x600?text={resort_id}雪场地图",
        "width": 800,
        "height": 600,
    }
    return jsonify(map_data)


@bp.get("/api/resort/<resort_id>/slopes")
def get_resort_slopes(resort_id: str):
    """获取雪场的雪道列表"""
    from app.db.models import get_slopes_by_resort

    slopes = get_slopes_by_resort(resort_id)
    return jsonify([slope.to_dict() for slope in slopes])
