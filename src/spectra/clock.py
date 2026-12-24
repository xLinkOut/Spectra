"""The time zone that decides which day is today."""

from __future__ import annotations

import os
import time
from functools import lru_cache
from zoneinfo import available_timezones

TIMEZONE_SETTING = "timezone"
_SERVER_TIMEZONE = os.environ.get("TZ")


@lru_cache(maxsize=1)
def timezones() -> tuple[str, ...]:
    """The zones that can be chosen; none where Python cannot change zone (Windows)."""
    if not hasattr(time, "tzset"):
        return ()
    places = (name for name in available_timezones() if "/" in name and not name.startswith("Etc/"))
    return ("UTC", *sorted(places))


def set_timezone(name: str | None) -> None:
    """Use a saved zone for the whole process; without one, keep the server's."""
    wanted = name if name and name in timezones() else _SERVER_TIMEZONE
    if os.environ.get("TZ") == wanted:
        return
    if wanted is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = wanted
    if hasattr(time, "tzset"):
        time.tzset()
