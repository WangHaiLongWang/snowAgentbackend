"""Standalone tasks. Importing this package must not start a scheduler."""

__all__ = ["WeatherUpdater"]


def __getattr__(name):
    if name == "WeatherUpdater":
        from .weather_updater import WeatherUpdater

        return WeatherUpdater
    raise AttributeError(name)
