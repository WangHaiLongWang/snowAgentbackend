from datetime import datetime, timezone
from typing import List, Optional

from app.server.extensions import db
from app.weather.catalog import SITES


def utc_now():
    """Preserve the existing naive UTC database representation."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Item(db.Model):
    """示例数据模型：用于 /api/data 接口."""

    __tablename__ = "items"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    description = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    def to_dict(self) -> dict:
        """转换为字典格式，兼容原来的返回结构."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class Resort(db.Model):
    """雪场信息模型"""

    __tablename__ = "resorts"

    id = db.Column(db.String(32), primary_key=True)  # beidahu, songhuahu, koktokay
    name = db.Column(db.String(64), nullable=False)  # 北大湖、松花湖、可可托海
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class Slope(db.Model):
    """雪道信息模型"""

    __tablename__ = "slopes"

    id = db.Column(db.Integer, primary_key=True)
    resort_id = db.Column(db.String(32), db.ForeignKey("resorts.id"), nullable=False)
    name = db.Column(db.String(128), nullable=False)
    status = db.Column(db.String(16), nullable=False)  # open, partial, closed
    difficulty = db.Column(db.String(16), nullable=False)  # 初级、中级、高级、专家
    length = db.Column(db.Integer, nullable=False)  # 长度（米）
    elevation = db.Column(db.Integer, nullable=False)  # 海拔（米）
    image_url = db.Column(db.String(256))  # 雪道图片URL
    notes = db.Column(db.String(256))  # 备注
    created_at = db.Column(db.DateTime, default=utc_now, nullable=False)

    resort = db.relationship("Resort", backref="slopes")

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "name": self.name,
            "status": self.status,
            "difficulty": self.difficulty,
            "length": self.length,
            "elevation": self.elevation,
            "image_url": self.image_url,
            "notes": self.notes,
        }


class Weather(db.Model):
    """雪场天气信息模型"""

    __tablename__ = "weather"
    __table_args__ = (db.Index("ux_weather_resort_date", "resort_id", "date", unique=True),)

    id = db.Column(db.Integer, primary_key=True)
    resort_id = db.Column(db.String(32), db.ForeignKey("resorts.id"), nullable=False)
    date = db.Column(db.Date, nullable=False)
    condition = db.Column(db.String(32), nullable=False)  # 天气状况
    temp_high = db.Column(db.Float)  # 最高温度（摄氏度）
    temp_low = db.Column(db.Float)  # 最低温度（摄氏度）
    snowfall_total = db.Column(db.Float)  # 总降雪量（厘米）
    snowfall_new = db.Column(db.Float)  # 新增降雪量（厘米）
    wind_speed = db.Column(db.Float)  # 风速（km/h）
    wind_direction = db.Column(db.String(16))  # 风向
    visibility = db.Column(db.Float)  # 能见度（km）
    humidity = db.Column(db.Integer)  # 湿度（%）
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    resort = db.relationship("Resort", backref="weather_records")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "resort_id": self.resort_id,
            "date": self.date.isoformat() if self.date else None,
            "condition": self.condition,
            "temp_high": self.temp_high,
            "temp_low": self.temp_low,
            "snowfall_total": self.snowfall_total,
            "snowfall_new": self.snowfall_new,
            "wind_speed": self.wind_speed,
            "wind_direction": self.wind_direction,
            "visibility": self.visibility,
            "humidity": self.humidity,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class CurrentWeather(db.Model):
    """雪场当前天气信息模型"""

    __tablename__ = "current_weather"
    __table_args__ = (db.Index("ux_current_weather_resort", "resort_id", unique=True),)

    id = db.Column(db.Integer, primary_key=True)
    resort_id = db.Column(db.String(32), db.ForeignKey("resorts.id"), nullable=False)
    temperature = db.Column(db.Float)  # 当前温度（摄氏度）
    condition = db.Column(db.String(32))  # 天气状况
    wind_speed = db.Column(db.Float)  # 风速（km/h）
    wind_direction = db.Column(db.String(16))  # 风向
    visibility = db.Column(db.Float)  # 能见度（km）
    humidity = db.Column(db.Integer)  # 湿度（%）
    snow_depth = db.Column(db.Float)  # 积雪深度（厘米）
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    resort = db.relationship("Resort", backref="current_weather")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "resort_id": self.resort_id,
            "temperature": self.temperature,
            "condition": self.condition,
            "wind_speed": self.wind_speed,
            "wind_direction": self.wind_direction,
            "visibility": self.visibility,
            "humidity": self.humidity,
            "snow_depth": self.snow_depth,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class WeatherSync(db.Model):
    """One durable poll clock per resort. All SQL datetimes are UTC."""

    __tablename__ = "weather_sync"

    resort_id = db.Column(db.String(32), db.ForeignKey("resorts.id"), primary_key=True)
    last_attempt_at = db.Column(db.DateTime)
    next_run_at = db.Column(db.DateTime)
    lease_until = db.Column(db.DateTime)
    lease_token = db.Column(db.String(32))
    status = db.Column(db.String(20), nullable=False, default="pending")
    error_code = db.Column(db.String(192))
    current_meta = db.Column(db.JSON)
    forecast_meta = db.Column(db.JSON)
    periods = db.Column(db.JSON)


def list_items() -> List[Item]:
    """获取所有 Item 记录."""
    return Item.query.order_by(Item.id.asc()).all()


def get_by_id(item_id: int) -> Optional[Item]:
    """根据 ID 获取单条记录."""
    return db.session.get(Item, item_id)


def create_item(name: str, description: str) -> Item:
    """创建新 Item 记录并返回模型实例."""
    item = Item(name=name, description=description)
    db.session.add(item)
    db.session.commit()
    return item


def get_resort_by_id(resort_id: str) -> Optional[Resort]:
    """根据 ID 获取雪场."""
    return db.session.get(Resort, resort_id)


def get_slopes_by_resort(resort_id: str) -> List[Slope]:
    """获取指定雪场的所有雪道."""
    return Slope.query.filter_by(resort_id=resort_id).all()


def seed_items_if_empty() -> None:
    """在应用启动时，如果表为空则写入一些初始数据."""
    if Item.query.first() is not None:
        return

    samples = [
        Item(name="Item 1", description="First item"),
        Item(name="Item 2", description="Second item"),
        Item(name="Item 3", description="Third item"),
    ]
    db.session.add_all(samples)
    db.session.commit()


def seed_resorts_if_empty() -> None:
    """补齐首页雪场，保留已有的自定义名称。"""
    existing = set(db.session.scalars(db.select(Resort.id)))
    missing = [Resort(id=s.id, name=s.name) for s in SITES.values() if s.id not in existing]
    if missing:
        db.session.add_all(missing)
        db.session.commit()


def seed_slopes_if_empty() -> None:
    """初始化雪道数据（示例数据）."""
    if Slope.query.first() is not None:
        return

    # 雪道图片URL
    SLOPE_IMAGE_URL = "http://115.159.78.59:8888/down/ZR1Ew6sSwhCI.jpg"
    
    # 北大湖雪道
    beidahu_slopes = [
        Slope(
            resort_id="beidahu",
            name="初级雪道1",
            status="open",
            difficulty="初级",
            length=800,
            elevation=1200,
            image_url=SLOPE_IMAGE_URL,
            notes="适合初学者",
        ),
        Slope(
            resort_id="beidahu",
            name="中级雪道1",
            status="open",
            difficulty="中级",
            length=1200,
            elevation=1400,
            image_url=SLOPE_IMAGE_URL,
        ),
        Slope(
            resort_id="beidahu",
            name="高级雪道1",
            status="partial",
            difficulty="高级",
            length=1500,
            elevation=1600,
            image_url=SLOPE_IMAGE_URL,
            notes="部分区域维护中",
        ),
    ]

    # 松花湖雪道
    songhuahu_slopes = [
        Slope(
            resort_id="songhuahu",
            name="初级雪道1",
            status="open",
            difficulty="初级",
            length=600,
            elevation=1100,
            image_url=SLOPE_IMAGE_URL,
        ),
        Slope(
            resort_id="songhuahu",
            name="中级雪道1",
            status="open",
            difficulty="中级",
            length=1000,
            elevation=1300,
            image_url=SLOPE_IMAGE_URL,
        ),
    ]

    # 可可托海雪道
    koktokay_slopes = [
        Slope(
            resort_id="koktokay",
            name="专家雪道1",
            status="open",
            difficulty="专家",
            length=2000,
            elevation=2000,
            image_url=SLOPE_IMAGE_URL,
            notes="高难度雪道",
        ),
    ]

    db.session.add_all(beidahu_slopes + songhuahu_slopes + koktokay_slopes)
    db.session.commit()
