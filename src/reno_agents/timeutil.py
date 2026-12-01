"""Local time for the company: "today" is the date in ``settings.timezone``, not the server's.

The app and the worker run in UTC containers; a daily run or a due date must still follow the
company's calendar. Pass ``now`` (timezone-aware) to pin the clock in tests.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from reno_agents.config import Settings


def local_now(settings: Settings, *, now: datetime | None = None) -> datetime:
    """The current (or given) instant, expressed in ``settings.timezone``."""
    instant = datetime.now(UTC) if now is None else now
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("local_now needs a timezone-aware datetime, got a naive one")
    return instant.astimezone(ZoneInfo(settings.timezone))


def local_today(settings: Settings, *, now: datetime | None = None) -> date:
    """The local calendar date in ``settings.timezone``."""
    return local_now(settings, now=now).date()
