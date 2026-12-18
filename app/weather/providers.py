"""Public forecast sources. No Flask, ORM, cookies or credentials in this module."""

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.weather.catalog import CHINA, DAYS, Site, local_time

METEO_URL = "https://api.open-meteo.com/v1/forecast"
CURRENT = (
    "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,"
    "wind_speed_10m,wind_direction_10m,visibility,snow_depth"
)
DAILY = (
    "weather_code,snowfall_sum,temperature_2m_min,temperature_2m_max,"
    "wind_speed_10m_max,wind_direction_10m_dominant,relative_humidity_2m_mean,visibility_mean"
)
DIRECTIONS = (
    "北",
    "北偏东",
    "东北",
    "东偏北",
    "东",
    "东偏南",
    "东南",
    "南偏东",
    "南",
    "南偏西",
    "西南",
    "西偏南",
    "西",
    "西偏北",
    "西北",
    "北偏西",
)
COMPASS = [
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
]
WMO = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "大毛毛雨",
    56: "冻毛毛雨",
    57: "冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷暴",
    96: "雷暴伴冰雹",
    99: "强雷暴伴冰雹",
}
PHRASES = {
    "clear": "晴",
    "sunny": "晴",
    "some clouds": "少云",
    "part cloudy": "多云",
    "partly cloudy": "多云",
    "cloudy": "多云",
    "overcast": "阴",
    "fog": "雾",
    "mist": "薄雾",
    "light snow": "小雪",
    "mod. snow": "中雪",
    "mod snow": "中雪",
    "moderate snow": "中雪",
    "heavy snow": "大雪",
    "snow shwrs": "阵雪",
    "snow showers": "阵雪",
    "snow": "雪",
    "light rain": "小雨",
    "mod. rain": "中雨",
    "mod rain": "中雨",
    "heavy rain": "大雨",
    "rain shwrs": "阵雨",
    "rain showers": "阵雨",
    "showers": "阵雨",
    "rain": "雨",
    "t-storm": "雷暴",
    "thunder": "雷暴",
    "risk thun.": "可能有雷暴",
    "sleet": "雨夹雪",
    "freezing rain": "冻雨",
    "drizzle": "毛毛雨",
}


class InvalidWeather(ValueError):
    """The response lacks trustworthy data for the requested location and dates."""


@dataclass
class Forecast:
    days: list[dict]
    meta: dict
    periods: dict[str, list[dict]] = field(default_factory=dict)


@dataclass
class Reading:
    values: dict
    meta: dict


@dataclass
class Batch:
    current: Reading | None = None
    forecast: Forecast | None = None
    errors: list[str] = field(default_factory=list)


def number(raw, lo, hi, *, optional=False):
    if optional and raw is None:
        return None
    if isinstance(raw, bool):
        raise InvalidWeather("invalid numeric field")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise InvalidWeather("invalid numeric field") from None
    if not math.isfinite(value) or not lo <= value <= hi:
        raise InvalidWeather("out of range")
    return value


def wind(value):
    if value is None:
        return None
    if isinstance(value, str):
        if value.upper() not in COMPASS:
            return None
        return DIRECTIONS[COMPASS.index(value.upper())] + "风"
    return DIRECTIONS[int((number(value, 0, 360) + 11.25) // 22.5) % 16] + "风"


def condition(code):
    if isinstance(code, bool) or code not in WMO:
        raise InvalidWeather("unknown weather code")
    return WMO[code]


def distance(raw, *, factor):
    if raw is None:
        return None
    return round(number(raw, 0, 1000000) * factor, 2)


def humidity(raw):
    return None if raw is None else round(number(raw, 0, 100))


def meteo_params(site: Site):
    params = {
        "latitude": site.latitude,
        "longitude": site.longitude,
        "timezone": "Asia/Shanghai",
        "forecast_days": DAYS,
        "current": CURRENT,
        "daily": DAILY,
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
    }
    if site.elevation is not None:
        params["elevation"] = site.elevation
    return params


def meteo_meta(data, site):
    if data["utc_offset_seconds"] != 28800:
        raise InvalidWeather("unexpected timezone")
    if (
        abs(number(data["latitude"], -90, 90) - site.latitude) > 0.4
        or abs(number(data["longitude"], -180, 180) - site.longitude) > 0.4
    ):
        raise InvalidWeather("wrong resort location")
    return {
        "provider": "Open-Meteo",
        "url": "https://open-meteo.com/",
        "elevation": number(data.get("elevation"), -500, 8900, optional=True),
        "latitude": site.latitude,
        "longitude": site.longitude,
    }


def check_units(data, section, units):
    actual = data[section + "_units"]
    if any(actual.get(field) != unit for field, unit in units.items()):
        raise InvalidWeather("unexpected weather units")


def parse_current(data, site, now):
    meta = meteo_meta(data, site)
    check_units(
        data,
        "current",
        {
            "temperature_2m": "°C",
            "wind_speed_10m": "km/h",
            "snow_depth": "m",
            "visibility": "m",
            "relative_humidity_2m": "%",
        },
    )
    row = data["current"]
    valid = datetime.fromisoformat(row["time"])
    valid = valid.replace(tzinfo=CHINA) if valid.tzinfo is None else valid.astimezone(CHINA)
    if not timedelta(minutes=-20) <= local_time(now) - valid <= timedelta(hours=3):
        raise InvalidWeather("stale current data")
    meta.update(
        validAt=valid.isoformat(timespec="seconds"),
        feelsLike=number(row.get("apparent_temperature"), -120, 70, optional=True),
    )
    return Reading(
        {
            "temperature": number(row["temperature_2m"], -100, 60),
            "condition": condition(row["weather_code"]),
            "wind_speed": number(row.get("wind_speed_10m"), 0, 450, optional=True),
            "wind_direction": wind(row.get("wind_direction_10m")),
            "humidity": humidity(row.get("relative_humidity_2m")),
            "visibility": distance(row.get("visibility"), factor=0.001),
            "snow_depth": distance(row.get("snow_depth"), factor=100),
        },
        meta,
    )


def parse_daily(data, site, now):
    meta = meteo_meta(data, site)
    check_units(
        data,
        "daily",
        {
            "temperature_2m_min": "°C",
            "temperature_2m_max": "°C",
            "snowfall_sum": "cm",
            "wind_speed_10m_max": "km/h",
            "visibility_mean": "m",
        },
    )
    d = data["daily"]
    today = local_time(now).date()
    days = []
    for i in range(DAYS):
        day = date.fromisoformat(d["time"][i])
        low = number(d["temperature_2m_min"][i], -100, 60)
        high = number(d["temperature_2m_max"][i], -100, 60)
        if day != today + timedelta(days=i) or low > high:
            raise InvalidWeather("invalid forecast dates or temperatures")
        days.append(
            {
                "date": day,
                "condition": condition(d["weather_code"][i]),
                "temp_low": low,
                "temp_high": high,
                "snowfall_new": number(d["snowfall_sum"][i], 0, 1000, optional=True),
                "wind_speed": number(d["wind_speed_10m_max"][i], 0, 450, optional=True),
                "wind_direction": wind(d["wind_direction_10m_dominant"][i]),
                "visibility": distance(d["visibility_mean"][i], factor=0.001),
                "humidity": humidity(d["relative_humidity_2m_mean"][i]),
            }
        )
    return Forecast(days, meta)


def parse_issue(soup):
    node = soup.select_one(".location-subheader-issued__value b")
    if not node:
        return None
    match = re.fullmatch(
        r"(\d{1,2})\s*(am|pm)\s+(\d{1,2})\s+(\w+)\s+(\d{4})", node.get_text(" ", strip=True), re.IGNORECASE
    )
    if not match:
        return None
    hour, am_pm, day, month, year = match.groups()
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    h = int(hour) % 12 + (12 if am_pm.lower() == "pm" else 0)
    return datetime(int(year), months.index(month[:3].lower()) + 1, int(day), h, tzinfo=CHINA)


def cell_number(cell, lo, hi, *, precipitation=False):
    element = cell.select_one("[data-value]")
    text = element["data-value"] if element else cell.get_text(strip=True).replace("−", "-")
    if precipitation and text in ("—", "–", "-"):
        return 0.0
    return number(text, lo, hi)


def snow_period(cells, i):
    def get(name):
        return cells[name][i]

    slot = get("time").get_text(strip=True).lower()
    if slot not in ("am", "pm", "night"):
        raise InvalidWeather("unknown forecast slot")
    raw = " ".join(get("phrases").stripped_strings).lower()
    if raw in ("", "—", "–", "-") or len(raw) > 32:
        raise InvalidWeather("missing weather description")
    low, high = cell_number(get("temperature-min"), -100, 60), cell_number(get("temperature-max"), -100, 60)
    if low > high:
        raise InvalidWeather("min higher than max")
    wind_icon = get("wind").select_one(".wind-icon[data-speed]")
    if wind_icon is None:
        raise InvalidWeather("missing wind unit")
    arrow = wind_icon.select_one(".wind-icon__tooltip")
    return {
        "slot": slot,
        "condition": PHRASES.get(raw, raw),
        "minTemp": low,
        "maxTemp": high,
        "snowfallNew": cell_number(get("snow"), 0, 1000, precipitation=True),
        "windSpeed": number(wind_icon["data-speed"], 0, 450),
        "windDirection": wind(arrow.get_text(strip=True)) if arrow else None,
        "humidity": humidity(cell_number(get("humidity"), 0, 100)),
        "freezingLevel": cell_number(get("freezing-level"), 0, 10000)
        if "freezing-level" in cells
        else None,
    }


def summarize(day, periods):
    peak = max(periods, key=lambda s: s["windSpeed"])
    # Surface the most consequential snowy or wet period in the compact daily summary.
    main = max(
        periods,
        key=lambda s: (
            s["snowfallNew"],
            any(w in s["condition"] for w in ("雪", "雷", "雨")),
            s["slot"] == "pm",
        ),
    )
    return {
        "date": day,
        "condition": main["condition"],
        "temp_low": min(p["minTemp"] for p in periods),
        "temp_high": max(p["maxTemp"] for p in periods),
        "snowfall_new": round(sum(p["snowfallNew"] for p in periods), 2),
        "wind_speed": peak["windSpeed"],
        "wind_direction": peak["windDirection"],
        "humidity": round(sum(p["humidity"] for p in periods) / len(periods)),
        "visibility": None,
    }


def parse_snow_forecast(html, site, now):
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("table.forecast-table__table")
    mid = table.select_one('[data-forecast-elevation="mid"]') if table else None
    if not mid or mid.get("href", "").rstrip("/") not in (
        f"/resorts/{site.snow_slug}/6day/mid",
        site.snow_url,
    ):
        raise InvalidWeather("resort or elevation mismatch")
    active = table.select_one(".forecast-table-elevation-switcher__link--active")
    if active and active.get("data-forecast-elevation") != "mid":
        raise InvalidWeather("not a mid-mountain forecast")
    if (
        not mid.select_one(".height")
        or not mid.select_one(".heightu")
        or mid.select_one(".heightu").get_text(strip=True) != "m"
    ):
        raise InvalidWeather("unknown elevation")
    height = number(mid.select_one(".height").get_text(strip=True), 0, 8900)
    for key, unit in (
        ("snow", "cm"),
        ("wind", "km/h"),
        ("temperature-min", "°C"),
        ("temperature-max", "°C"),
    ):
        label = table.select_one(f'tr[data-row="{key}"] th')
        if not label or unit not in label.get_text(strip=True):
            raise InvalidWeather("unexpected forecast unit")
    heads = table.select('tr[data-row="days"] td[data-date]')
    slots = sum(int(h.get("colspan", 1)) for h in heads)
    if len(heads) < DAYS or not 1 <= slots <= 24:
        raise InvalidWeather("incomplete date header")
    cells = {}
    for key in (
        "time",
        "phrases",
        "temperature-min",
        "temperature-max",
        "snow",
        "wind",
        "humidity",
        "freezing-level",
    ):
        row = table.select(f'tr[data-row="{key}"] td')
        if key == "freezing-level" and not row:
            continue
        if len(row) != slots:
            raise InvalidWeather("forecast columns are misaligned")
        cells[key] = row
    issued = parse_issue(soup)
    if issued and not timedelta(hours=-1) <= local_time(now) - issued <= timedelta(hours=24):
        raise InvalidWeather("expired source issue")
    meta = {
        "provider": "Snow-Forecast",
        "url": site.snow_url,
        "elevation": height,
        "issuedAt": issued.isoformat(timespec="seconds") if issued else None,
    }
    today, index = local_time(now).date(), 0
    forecast = Forecast([], meta)
    for head in heads:
        day, count = date.fromisoformat(head["data-date"]), int(head.get("colspan", 1))
        if not 1 <= count <= 3:
            raise InvalidWeather("invalid column count")
        periods = [snow_period(cells, i) for i in range(index, index + count)]
        index += count
        if day < today or day >= today + timedelta(days=DAYS):
            continue
        names = [period["slot"] for period in periods]
        if day != today + timedelta(days=len(forecast.days)) or names != ["am", "pm", "night"][-count:]:
            raise InvalidWeather("unexpected order")
        if day > today and count != 3:
            raise InvalidWeather("incomplete future day")
        forecast.days.append(summarize(day, periods))
        forecast.periods[day.isoformat()] = periods
    if len(forecast.days) != DAYS:
        raise InvalidWeather("not six local days")
    return forecast


def weather_session():
    session = requests.Session()
    session.headers.update(
        {"User-Agent": "SnowAgent/1.0 (resort weather preview)", "Accept-Language": "en"}
    )
    retry = Retry(
        total=1,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods={"GET"},
        backoff_factor=0.5,
        respect_retry_after_header=False,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def error_code(provider, exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        reason = f"http_{exc.response.status_code}"
    elif isinstance(exc, requests.RequestException):
        reason = "network"
    else:
        reason = "invalid_data"
    return f"{provider}:{reason}"


SOURCE_FAILURES = (
    requests.RequestException,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    AttributeError,
    OverflowError,
)


def collect(site, now, session):
    """Keep current conditions and daily forecast independently replaceable."""
    batch = Batch()
    if site.snow_url:
        try:
            response = session.get(site.snow_url, timeout=(6, 20), allow_redirects=False)
            response.raise_for_status()
            batch.forecast = parse_snow_forecast(response.content, site, now)
        except SOURCE_FAILURES as exc:
            batch.errors.append(error_code("snow-forecast", exc))
    try:
        response = session.get(METEO_URL, params=meteo_params(site), timeout=(6, 20), allow_redirects=False)
        response.raise_for_status()
        data = response.json()
    except SOURCE_FAILURES as exc:
        batch.errors.append(error_code("open-meteo", exc))
        return batch
    try:
        batch.current = parse_current(data, site, now)
    except SOURCE_FAILURES as exc:
        batch.errors.append(error_code("current", exc))
    if batch.forecast is None:
        try:
            batch.forecast = parse_daily(data, site, now)
            batch.forecast.meta["fallback"] = bool(site.snow_url)
        except SOURCE_FAILURES as exc:
            batch.errors.append(error_code("forecast", exc))
    return batch
