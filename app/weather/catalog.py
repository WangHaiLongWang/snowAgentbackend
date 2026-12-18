"""Location data for forecast queries, independent of the 3D camera position."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

CHINA = timezone(timedelta(hours=8))
INTERVAL = timedelta(hours=2)
FRESHNESS = INTERVAL + timedelta(minutes=15)
DAYS = 6


@dataclass(frozen=True)
class Site:
    id: str
    name: str
    latitude: float
    longitude: float
    snow_slug: str | None = None
    elevation: int | None = None

    @property
    def snow_url(self):
        if self.snow_slug:
            return f"https://www.snow-forecast.com/resorts/{self.snow_slug}/6day/mid"
        return None


SITES = {
    s.id: s
    for s in (
        Site("beidahu", "北大湖", 43.40787, 126.62308, "Beidahu", 980),
        Site("songhuahu", "松花湖", 43.69481, 126.63361, "Lake-Songhua-Resort", 600),
        Site("koktokay", "可可托海", 47.17687, 90.06643),
        Site("hemu", "禾木", 48.549235, 87.547051),
    )
}


def local_time(utc: datetime) -> datetime:
    return utc.replace(tzinfo=UTC).astimezone(CHINA)


def iso(utc: datetime | None):
    return local_time(utc).isoformat(timespec="seconds") if utc else None
