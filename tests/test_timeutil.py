"""``local_now`` / ``local_today``: "today" is the company's local date, not the server's."""

from datetime import UTC, date, datetime, timedelta

import pytest

from reno_agents.config import Settings
from reno_agents.timeutil import local_now, local_today


def test_local_today_crosses_midnight() -> None:
    now = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)
    assert local_today(Settings(timezone="America/Los_Angeles"), now=now) == date(2026, 12, 1)
    assert local_today(Settings(timezone="UTC"), now=now) == date(2026, 12, 2)
    assert local_today(Settings(timezone="Asia/Tokyo"), now=now) == date(2026, 12, 2)


def test_local_now_is_aware_in_the_configured_zone() -> None:
    now = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    local = local_now(Settings(timezone="America/New_York"), now=now)
    assert local.tzinfo is not None
    assert (local.hour, local.utcoffset()) == (8, timedelta(hours=-4))  # EDT
    assert local == now


def test_local_now_defaults_to_the_current_time() -> None:
    before = datetime.now(UTC)
    got = local_now(Settings())
    assert before <= got <= datetime.now(UTC)


def test_naive_now_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        local_today(Settings(), now=datetime(2026, 12, 2, 3, 0))
