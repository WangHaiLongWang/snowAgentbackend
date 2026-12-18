"""Provider fixtures are synthetic. No scheduled job test needs a live service."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from sqlalchemy.exc import SQLAlchemyError

from app import create_app
from app.db.models import CurrentWeather, Resort, Weather, WeatherSync
from app.server.extensions import db
from app.task.weather_updater import WeatherUpdater
from app.weather.catalog import INTERVAL, SITES, local_time
from app.weather.providers import (
    Batch,
    InvalidWeather,
    collect,
    parse_current,
    parse_daily,
    parse_snow_forecast,
)
from app.weather.store import LEASE, claim, read_weather, save

NOW = datetime(2026, 12, 31, 6)  # 14:00 China time
DAY = date(2026, 12, 31)
SITE = SITES["beidahu"]


def snow_page(now=NOW, slug="Beidahu", first=2):
    """A partial first day and five full days including a year boundary."""
    today = local_time(now).date()
    heads = ""
    cells = {
        k: ""
        for k in [
            "time",
            "temperature-min",
            "temperature-max",
            "snow",
            "wind",
            "humidity",
            "phrases",
            "freezing-level",
        ]
    }
    for i in range(6):
        count = first if i == 0 else 3
        heads += f'<td data-date="{today + timedelta(days=i)}" colspan="{count}">date</td>'
        for hour in range(3 - count, 3):
            fields = {
                "time": ["AM", "PM", "night"][hour],
                "temperature-min": f'<div data-value="{-10 + i + hour}">unused</div>',
                "temperature-max": f'<div data-value="{-4 + i + hour}">unused</div>',
                "snow": ['<div data-value="1.5">2</div>', "—", '<div data-value="2.0">2</div>'][hour],
                "wind": f'<div class="wind-icon" data-speed="{hour * 7.5}"><span class="wind-icon__tooltip">NW</span></div>',
                "humidity": str(40 + hour * 20),
                "phrases": ["clear", "cloudy", "light snow"][hour],
                "freezing-level": '<div data-value="0">0</div>',
            }
            for k, v in fields.items():
                cells[k] += f"<td>{v}</td>"
    units = {"temperature-min": "min °C", "temperature-max": "max °C", "snow": "cm", "wind": "km/h"}
    rows = "".join(
        f'<tr data-row="{row}"><th>{units.get(row, "")}</th>{values}</tr>' for row, values in cells.items()
    )
    return f"""<html><meta charset="utf-8"><span class="location-subheader-issued__value">
    <b>1&thinsp;pm 31 Dec 2026</b></span>
    <table class="forecast-table__table"><tr data-row="days">
    <th><a data-forecast-elevation="mid" href="/resorts/{slug}/6day/mid"><span class="height">980</span>
    <span class="heightu">m</span></a></th>{heads}</tr>{rows}</table></html>""".encode()


def meteo(site=SITE, now=NOW):
    today = local_time(now).date()
    return {
        "utc_offset_seconds": 28800,
        "latitude": site.latitude,
        "longitude": site.longitude,
        "elevation": site.elevation,
        "current_units": {
            "temperature_2m": "°C",
            "visibility": "m",
            "snow_depth": "m",
            "relative_humidity_2m": "%",
            "wind_speed_10m": "km/h",
        },
        "current": {
            "time": local_time(now).isoformat(),
            "temperature_2m": 0,
            "apparent_temperature": -5.3,
            "visibility": 350,
            "snow_depth": 0.15,
            "relative_humidity_2m": 0,
            "wind_direction_10m": 0,
            "wind_speed_10m": 0,
            "weather_code": 0,
        },
        "daily_units": {
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "wind_speed_10m_max": "km/h",
            "snowfall_sum": "cm",
            "visibility_mean": "m",
        },
        "daily": {
            "time": [str(today + timedelta(days=i)) for i in range(6)],
            "temperature_2m_min": [-3.4] * 6,
            "temperature_2m_max": [2.1] * 6,
            "wind_speed_10m_max": [0] * 6,
            "wind_direction_10m_dominant": [270] * 6,
            "snowfall_sum": [0, 0.05, 0.1, 0.4, 2, None],
            "relative_humidity_2m_mean": [80.1] * 6,
            "visibility_mean": [15000] * 6,
            "weather_code": [0, 1, 2, 3, 71, 73],
        },
    }


class Feed:
    def __init__(self):
        self.calls = []
        self.now = NOW
        self.snow_error = self.meteo_error = False

    def get(self, url, **kwargs):
        self.calls.append(url)
        if "snow-forecast" in url:
            if self.snow_error:
                raise requests.Timeout()
            slug = url.split("/resorts/")[1].split("/")[0]
            return SimpleNamespace(raise_for_status=lambda: None, content=snow_page(self.now, slug))
        if self.meteo_error:
            raise requests.ConnectionError("example")
        params = kwargs["params"]
        assert params["forecast_days"] == 6 and params["timezone"] == "Asia/Shanghai"
        site = next(s for s in SITES.values() if s.latitude == params["latitude"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: meteo(site, self.now))


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("Unexpected network"))
    instance = create_app("testing")
    yield instance
    with instance.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.mark.parametrize("first", [1, 2, 3])
def test_forecast_uses_date_and_colspan(first):
    forecast = parse_snow_forecast(snow_page(first=first), SITE, NOW)
    assert forecast.meta["issuedAt"] == "2026-12-31T13:00:00+08:00"
    assert forecast.meta["elevation"] == 980
    assert len(forecast.days) == 6
    assert forecast.days[0]["temp_low"] == -10 + 3 - first
    assert forecast.days[0]["temp_high"] == -2
    assert forecast.days[0]["snowfall_new"] == (3.5 if first == 3 else 2)
    assert forecast.days[1]["date"] == date(2027, 1, 1)
    assert len(forecast.periods["2026-12-31"]) == first
    assert forecast.periods["2027-01-01"][0]["slot"] == "am"
    assert forecast.periods["2027-01-01"][1]["snowfallNew"] == 0
    assert forecast.days[1]["wind_speed"] == 15 and forecast.days[1]["wind_direction"] == "西北风"
    assert forecast.days[1]["condition"] == "小雪" and forecast.days[1]["humidity"] == 60


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Beidahu", "Other"),
        ('data-row="snow"', 'data-row="other"'),
        ("km/h", "mph"),
        ("2027-01-01", "2027-02-01"),
        ('data-value="-9"', 'data-value="nan"'),
        ("<td>night</td>", ""),
        ("1&thinsp;pm 31 Dec 2026", "7 pm 29 Dec 2026"),
    ],
)
def test_reject_invalid_forecast(before, after):
    data = snow_page().replace(before.encode(), after.encode(), 1)
    with pytest.raises(InvalidWeather):
        parse_snow_forecast(data, SITE, NOW)


def test_conversions_and_midnight():
    now = datetime(2026, 12, 31, 16, 5)
    raw = meteo(now=now)
    current = parse_current(raw, SITE, now)
    assert current.values["temperature"] == 0
    assert current.values["visibility"] == 0.35 and current.values["snow_depth"] == 15
    assert current.values["wind_direction"] == "北风" and current.values["wind_speed"] == 0
    assert current.meta["feelsLike"] == -5.3
    fc = parse_daily(raw, SITE, now)
    assert fc.days[0]["date"] == date(2027, 1, 1)
    assert fc.days[-1]["snowfall_new"] is None and fc.days[1]["snowfall_new"] == 0.05
    raw["current"]["snow_depth"] = None
    assert parse_current(raw, SITE, now).values["snow_depth"] is None
    raw["current_units"]["temperature_2m"] = "°F"
    with pytest.raises(InvalidWeather):
        parse_current(raw, SITE, now)


def test_preferred_sources_and_fallback():
    feed = Feed()
    for site in SITES.values():
        batch = collect(site, NOW, feed)
        assert batch.current.meta["provider"] == "Open-Meteo"
        assert batch.forecast.meta["provider"] == ("Snow-Forecast" if site.snow_url else "Open-Meteo")
    assert len(feed.calls) == 6
    feed.snow_error = True
    batch = collect(SITE, NOW, feed)
    assert batch.forecast.meta["fallback"] and not batch.forecast.periods
    assert len(batch.errors) == 1


def test_scheduler_persists_due_time_and_does_not_duplicate(app):
    feed = Feed()
    updater = WeatherUpdater(app, client=feed, clock=lambda: feed.now)
    updater.run_due()
    assert len(feed.calls) == 6
    assert updater.status()["beidahu"]["nextRunAt"] == "2026-12-31T16:00:00+08:00"
    feed.now += INTERVAL - timedelta(seconds=1)
    restarted = WeatherUpdater(app, client=feed, clock=lambda: feed.now)
    assert restarted.run_due() == 1
    assert len(feed.calls) == 6
    feed.now += timedelta(seconds=1)
    restarted.run_due()
    assert len(feed.calls) == 12
    with app.app_context():
        assert Resort.query.count() == 4
        assert CurrentWeather.query.count() == 4
        assert Weather.query.count() == 24
        assert WeatherSync.query.count() == 4
        assert read_weather("songhuahu", feed.now)["currentTemp"] == 0
    feed.now += timedelta(days=3)
    restarted.run_due()
    assert len(feed.calls) == 18
    with app.app_context():
        assert len(read_weather(SITE.id, feed.now)["forecast"]) == 6


def test_failure_retains_success_and_does_not_change_updated_time(app):
    feed = Feed()
    updater = WeatherUpdater(app, client=feed, clock=lambda: feed.now)
    assert updater.refresh(SITE) == "ok"
    with app.app_context():
        previous = read_weather(SITE.id, feed.now)
    feed.now += timedelta(hours=3)
    feed.snow_error = feed.meteo_error = True
    assert updater.refresh(SITE) == "failed"
    with app.app_context():
        stored = read_weather(SITE.id, feed.now)
        assert stored["currentTemp"] == 0 and stored["forecast"] == previous["forecast"]
        assert stored["updatedAt"] == previous["updatedAt"]
        assert stored["forecastUpdatedAt"] == previous["forecastUpdatedAt"]
        assert stored["currentStale"] and stored["forecastStale"]
        assert stored["sync"]["status"] == "failed"
    feed.snow_error = False
    assert updater.refresh(SITE, force=True) == "partial"
    with app.app_context():
        stored = read_weather(SITE.id, feed.now)
        assert stored["forecastUpdatedAt"] != previous["forecastUpdatedAt"]
        assert stored["updatedAt"] == previous["updatedAt"]
    feed.snow_error = True
    feed.meteo_error = False
    assert updater.refresh(SITE, force=True) == "fallback"
    with app.app_context():
        stored = read_weather(SITE.id, feed.now)
        assert stored["forecastSource"]["fallback"] and not stored["forecast"][0]["periods"]


def test_fence_old_worker_and_atomic_failure(app):
    with app.app_context():
        token = claim(SITE, NOW)
        assert token
        assert claim(SITE, NOW, force=True) is None
        later = NOW + LEASE
        new = claim(SITE, later)
        assert new and token != new
        assert save(SITE.id, token, Batch(), later) == "superseded"
        batch = collect(SITE, NOW, Feed())
        batch.forecast.days.pop()
        with pytest.raises(ValueError):
            save(SITE.id, new, batch, later)
        assert CurrentWeather.query.count() == 0 and Weather.query.count() == 0
        assert db.session.get(WeatherSync, SITE.id).lease_token == new


def test_read_only_api_and_real_zero(app, monkeypatch):
    from app.control import routes

    c = app.test_client()
    url = "/api/resort/beidahu/weather"
    assert c.get("/api/resort/unknown/weather").status_code == 404
    empty = c.get(url).json
    assert empty["forecast"] == [] and empty["currentTemp"] is None
    monkeypatch.setattr("app.weather.store.utc_now", lambda: NOW)
    WeatherUpdater(app, client=Feed(), clock=lambda: NOW).refresh(SITE)
    for _ in range(3):
        r = c.get(url)
        assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
        assert r.json["currentTemp"] == 0 and r.json["humidity"] == 0
        assert r.json["forecast"][0]["partialDay"] and len(r.json["forecast"][0]["periods"]) == 2

    def unavailable(_):
        raise SQLAlchemyError("storage error")

    monkeypatch.setattr(routes, "read_weather", unavailable)
    assert c.get(url).status_code == 503
    assert "currentTemp" not in c.get(url).json


def test_two_instances_compete_for_one_resort(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.server.config import TestingConfig

    url = "sqlite:///" + (tmp_path / "poll.db").as_posix()
    monkeypatch.setattr(TestingConfig, "SQLALCHEMY_DATABASE_URI", url)
    first, second = create_app("testing"), create_app("testing")
    feed = Feed()
    barrier = Barrier(2)

    def refresh(application):
        updater = WeatherUpdater(application, client=feed, clock=lambda: NOW)
        barrier.wait(timeout=8)
        return updater.refresh(SITE)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(refresh, [first, second])) == ["ok", "skipped"]
        assert len(feed.calls) == 2
        with second.app_context():
            assert Weather.query.count() == 6
            assert CurrentWeather.query.count() == 1
            assert read_weather("beidahu", NOW)["sync"]["status"] == "ok"
    finally:
        for instance in (first, second):
            with instance.app_context():
                db.session.remove()
                db.engine.dispose()


def test_midnight_keeps_only_future_dates(app):
    feed = Feed()
    updater = WeatherUpdater(app, client=feed, clock=lambda: NOW)
    assert updater.refresh(SITE) == "ok"
    with app.app_context():
        at_midnight = read_weather(SITE.id, datetime(2026, 12, 31, 16, 0))
        assert len(at_midnight["forecast"]) == 5
        assert at_midnight["forecast"][0]["actualDate"] == "2027-01-01"
        assert at_midnight["forecast"][0]["date"] == "今天"
        assert at_midnight["forecast"][0]["periods"][0]["slot"] == "am"


def test_one_location_failing_does_not_block_the_rest(app):
    class PartialFeed(Feed):
        def get(self, url, **kwargs):
            if kwargs.get("params", {}).get("latitude") == SITES["koktokay"].latitude:
                raise requests.Timeout()
            return super().get(url, **kwargs)

    updater = WeatherUpdater(app, client=PartialFeed(), clock=lambda: NOW)
    outcomes = updater.update_all_resorts()
    assert outcomes == {"beidahu": "ok", "songhuahu": "ok", "koktokay": "failed", "hemu": "ok"}
    with app.app_context():
        assert not read_weather("koktokay", NOW)["forecast"]
        assert len(read_weather("hemu", NOW)["forecast"]) == 6
        assert Weather.query.count() == 18
        assert CurrentWeather.query.count() == 3
