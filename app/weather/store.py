"""Database-only reads and short, fenced writes for resort weather."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from app.db.models import CurrentWeather, Resort, Weather, WeatherSync, utc_now
from app.server.extensions import db
from app.weather.catalog import DAYS, FRESHNESS, INTERVAL, iso, local_time

if TYPE_CHECKING:
    from app.weather.providers import Batch

LEASE = timedelta(minutes=6)


def ensure_site(site):
    """Create missing scheduler state once. A second scheduler may race the insert."""
    for model, values in (
        (Resort, {"id": site.id, "name": site.name}),
        (WeatherSync, {"resort_id": site.id}),
    ):
        if db.session.get(model, site.id) is None:
            db.session.add(model(**values))
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                if db.session.get(model, site.id) is None:
                    raise


def claim(site, now, force=False):
    ensure_site(site)
    token = uuid.uuid4().hex
    stmt = db.update(WeatherSync).where(
        WeatherSync.resort_id == site.id,
        or_(WeatherSync.lease_until.is_(None), WeatherSync.lease_until <= now),
    )
    if not force:
        stmt = stmt.where(or_(WeatherSync.next_run_at.is_(None), WeatherSync.next_run_at <= now))
    result = db.session.execute(
        stmt.values(
            last_attempt_at=now,
            lease_token=token,
            lease_until=now + LEASE,
        ).execution_options(synchronize_session=False)
    )
    db.session.commit()
    return token if result.rowcount == 1 else None


def save(resort_id, token, batch: Batch, now):
    """One transaction per resort. An expired lease cannot overwrite a newer poll."""
    success = bool(batch.current and batch.forecast)
    if success:
        state = "fallback" if batch.forecast.meta.get("fallback") else "ok"
    else:
        state = "partial" if batch.current or batch.forecast else "failed"
    changes = {
        "status": state,
        "error_code": ",".join(batch.errors)[:192] or None,
        "lease_token": None,
        "lease_until": None,
    }
    if batch.current:
        changes["current_meta"] = batch.current.meta
    if batch.forecast:
        changes.update(forecast_meta=batch.forecast.meta, periods=batch.forecast.periods)
    try:
        # Acquire the row for writing before accessing the current and daily rows.
        result = db.session.execute(
            db.update(WeatherSync)
            .where(
                WeatherSync.resort_id == resort_id,
                WeatherSync.lease_token == token,
                WeatherSync.lease_until > now,
            )
            .values(**changes)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            db.session.rollback()
            return "superseded"
        db.session.expire_all()
        sync = db.session.get(WeatherSync, resort_id)
        sync.next_run_at = sync.last_attempt_at + INTERVAL
        if batch.current:
            current = db.session.scalar(db.select(CurrentWeather).filter_by(resort_id=resort_id))
            if current is None:
                current = CurrentWeather(resort_id=resort_id)
                db.session.add(current)
            for name, value in batch.current.values.items():
                setattr(current, name, value)
            current.updated_at = now
        if batch.forecast:
            dates = [day["date"] for day in batch.forecast.days]
            if len(set(dates)) != DAYS or dates != [dates[0] + timedelta(days=i) for i in range(DAYS)]:
                raise ValueError("Expected six successive local dates")
            existing = {
                w.date: w
                for w in db.session.scalars(
                    db.select(Weather).where(Weather.resort_id == resort_id, Weather.date.in_(dates))
                )
            }
            for day in batch.forecast.days:
                row = existing.get(day["date"])
                if row is None:
                    row = Weather(resort_id=resort_id, date=day["date"])
                    db.session.add(row)
                for name, value in day.items():
                    setattr(row, name, value)
                # No provider supplies a measured season total. Never accumulate forecast revisions.
                row.snowfall_total = None
                row.updated_at = now
        db.session.commit()
        return state
    except Exception:
        db.session.rollback()
        raise


def sync_info(sync, now):
    if not sync:
        return {"status": "pending", "lastAttemptAt": None, "nextRunAt": None, "error": None}
    busy = sync.lease_until and sync.lease_until > now
    return {
        "status": "updating" if busy else sync.status,
        "lastAttemptAt": iso(sync.last_attempt_at),
        "nextRunAt": iso(sync.next_run_at),
        "error": sync.error_code,
    }


def read_weather(resort_id, now=None):
    """Read a coherent snapshot. Never resolve a provider or trigger a refresh here."""
    now = now or utc_now()
    today = local_time(now).date()
    # The outer joins keep conditions, source metadata and forecast rows in the
    # same statement snapshot even if a poll finishes during an HTTP request.
    found = db.session.execute(
        db.select(Resort, CurrentWeather, WeatherSync, Weather)
        .outerjoin(CurrentWeather, CurrentWeather.resort_id == Resort.id)
        .outerjoin(WeatherSync, WeatherSync.resort_id == Resort.id)
        .outerjoin(
            Weather,
            (Weather.resort_id == Resort.id)
            & (Weather.date >= today)
            & (Weather.date < today + timedelta(days=DAYS)),
        )
        .where(Resort.id == resort_id)
        .order_by(Weather.date)
    ).all()
    if not found:
        return None
    resort, current, sync, _ = found[0]
    current_meta = (sync.current_meta or {}) if sync else {}
    forecast_meta = (sync.forecast_meta or {}) if sync else {}
    periods = (sync.periods or {}) if sync else {}
    days = []
    source_time = None
    labels = ("今天", "明天", "后天", "周一", "周二", "周三", "周四", "周五", "周六", "周日")
    for _, _, _, row in found:
        if not row:
            continue
        offset = (row.date - today).days
        date_key = row.date.isoformat()
        periods_today = periods.get(date_key, [])
        days.append(
            {
                "date": labels[offset] if offset < 3 else labels[3 + row.date.weekday()],
                "actualDate": date_key,
                "condition": row.condition,
                "minTemp": row.temp_low,
                "maxTemp": row.temp_high,
                "windSpeed": row.wind_speed,
                "windDirection": row.wind_direction,
                "humidity": row.humidity,
                "visibility": row.visibility,
                "snowfallTotal": row.snowfall_total,
                "snowfallNew": row.snowfall_new,
                "periods": periods_today,
                "partialDay": 0 < len(periods_today) < 3,
            }
        )
        source_time = min(source_time, row.updated_at) if source_time else row.updated_at

    updated = current.updated_at if current else None
    return {
        "resortId": resort.id,
        "timezone": "Asia/Shanghai",
        "currentTemp": current.temperature if current else None,
        "condition": current.condition if current else None,
        "windSpeed": current.wind_speed if current else None,
        "windDirection": current.wind_direction if current else None,
        "visibility": current.visibility if current else None,
        "humidity": current.humidity if current else None,
        "snowDepth": current.snow_depth if current else None,
        "feelsLike": current_meta.get("feelsLike"),
        "updatedAt": iso(updated),
        "forecastUpdatedAt": iso(source_time),
        "currentSource": current_meta or None,
        "forecastSource": forecast_meta or None,
        "currentStale": bool(updated and (not current_meta or now - updated > FRESHNESS)),
        "forecastStale": bool(source_time and (not forecast_meta or now - source_time > FRESHNESS)),
        "forecast": days,
        "sync": sync_info(sync, now),
    }
