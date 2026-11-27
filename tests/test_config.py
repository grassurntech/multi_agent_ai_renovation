from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from reno_agents.config import Settings
from reno_agents.domain.enums import Grade, grade_rank


def test_defaults_match_spec() -> None:
    s = Settings()
    assert s.currency == "USD"
    assert s.approval_threshold == Decimal("15000")
    assert s.preferred_grade is Grade.BETTER
    assert s.change_request_pct == Decimal("10")
    assert s.low_confidence_threshold == 0.5
    assert (s.blocked_alert_days, s.slip_alert_days) == (2, 7)
    assert s.overspend_alert_pct == s.qa_deviation_pct == Decimal("10")
    assert s.hours_per_day == Decimal("8")
    assert s.workdays == frozenset({0, 1, 2, 3, 4})
    assert s.holidays == frozenset()


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_APPROVAL_THRESHOLD", "20000")
    monkeypatch.setenv("RENO_WORKDAYS", "0,1,2,3,4,5")
    monkeypatch.setenv("RENO_HOLIDAYS", "2026-12-25,2027-01-01")
    s = Settings()
    assert s.approval_threshold == Decimal("20000")
    assert 5 in s.workdays
    assert date(2026, 12, 25) in s.holidays


def test_invalid_workday_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_WORKDAYS", "0,7")
    with pytest.raises(ValidationError):
        Settings()


def test_grade_rank_order() -> None:
    assert [grade_rank(g) for g in (Grade.GOOD, Grade.BETTER, Grade.BEST)] == [0, 1, 2]


def test_phase2_defaults() -> None:
    s = Settings()
    assert (s.max_photo_mb, s.max_video_mb, s.max_items_per_upload) == (50, 500, 100)
    assert (s.frame_interval_s, s.max_frames_per_video) == (3.0, 60)
    assert s.video_mode == "auto"
    assert s.native_video_max_mb == 20
    assert s.assessor_model
    assert s.qa_model
    assert s.daily_run_hour == 7


def test_model_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_ASSESSOR_MODEL", "openai/gpt-vision-example")
    assert Settings().assessor_model == "openai/gpt-vision-example"


def test_bad_video_mode_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_VIDEO_MODE", "sometimes")
    with pytest.raises(ValidationError):
        Settings()


def test_bad_daily_run_hour_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_DAILY_RUN_HOUR", "24")
    with pytest.raises(ValidationError):
        Settings()
