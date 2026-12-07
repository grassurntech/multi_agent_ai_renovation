from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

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


# --- Phase 3 settings ----------------------------------------------------------------------------


def test_phase3_defaults() -> None:
    s = Settings()
    assert s.app_env == "dev"
    assert s.secret_key == SecretStr("changeme")  # a failure prints it masked
    assert s.public_url == "http://localhost:8000"
    assert s.timezone == "UTC"
    assert (s.session_max_age_s, s.login_max_failures, s.login_lockout_s) == (43200, 5, 900)
    assert (s.smtp_host, s.smtp_port, s.smtp_user, s.smtp_password) == (None, 587, None, None)
    assert s.smtp_from == "reno@example.com" and s.smtp_starttls is True
    assert s.cron_token is None
    assert (s.media_backend, s.gcs_bucket) == ("local", None)
    assert s.base_dir == Path(".")
    assert (s.job_heartbeat_s, s.outbox_max_attempts) == (60, 5)


@pytest.mark.parametrize(
    "key", ["changeme", "short-but-not-default", "x" * 31, " " * 40, "changeme" * 4, "ab" * 20]
)
def test_prod_refuses_default_secret(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", key)
    with pytest.raises(ValidationError, match="secret_key"):
        Settings()


GOOD_SECRET = "Zq8vN2kLw5pR7tYb3mXc9dHf4jGs6aUe"  # 32 characters, test-only


def test_prod_accepts_long_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", GOOD_SECRET)
    assert Settings().app_env == "prod"


def test_prod_cron_token_must_be_strong(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", GOOD_SECRET)
    monkeypatch.setenv("RENO_CRON_TOKEN", "short")
    with pytest.raises(ValidationError, match="cron_token"):
        Settings()
    monkeypatch.setenv("RENO_CRON_TOKEN", GOOD_SECRET[::-1])
    assert Settings().cron_token is not None


@pytest.mark.parametrize("name", ["CRON_TOKEN", "SMTP_HOST", "SMTP_PASSWORD", "GCS_BUCKET"])
def test_empty_env_value_counts_as_unset(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(f"RENO_{name}", "")
    assert getattr(Settings(), name.lower()) is None


@pytest.mark.parametrize("field", ["smtp_from", "smtp_host", "public_url"])
def test_header_like_settings_refuse_line_breaks(field: str) -> None:
    with pytest.raises(ValidationError, match="single line"):
        Settings(**{field: "reno@example.com\r\nBcc: x@example.com"})


def test_blank_gcs_bucket_refused() -> None:
    with pytest.raises(ValidationError, match="gcs_bucket"):
        Settings(media_backend="gcs", gcs_bucket="   ")


def test_effective_database_url_joins_relative_sqlite_onto_base_dir(tmp_path: Path) -> None:
    s = Settings(base_dir=tmp_path, database_url="sqlite:///./data/local/reno.sqlite3")
    assert s.effective_database_url == f"sqlite:///{tmp_path}/data/local/reno.sqlite3"
    for url in (
        f"sqlite:///{tmp_path}/abs.db",
        "sqlite://",
        "sqlite:///:memory:",
        "postgresql+psycopg://reno@example.com:5432/reno",
    ):
        assert Settings(base_dir=tmp_path, database_url=url).effective_database_url == url


def test_dev_allows_default_secret() -> None:
    assert Settings(app_env="dev").secret_key == SecretStr("changeme")


@pytest.mark.parametrize("tz", ["Mars/Olympus", "../../etc/passwd", "utc", "america/new_york"])
def test_timezone_must_exist(monkeypatch: pytest.MonkeyPatch, tz: str) -> None:
    monkeypatch.setenv("RENO_TIMEZONE", tz)
    with pytest.raises(ValidationError):
        Settings()


def test_timezone_accepts_iana_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_TIMEZONE", "America/New_York")
    assert Settings().timezone == "America/New_York"


def test_gcs_backend_needs_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENO_MEDIA_BACKEND", "gcs")
    with pytest.raises(ValidationError, match="gcs_bucket"):
        Settings()
    monkeypatch.setenv("RENO_GCS_BUCKET", "example-bucket")
    assert Settings().gcs_bucket == "example-bucket"


def test_relative_paths_resolve_against_base_dir(tmp_path: Path) -> None:
    s = Settings(base_dir=tmp_path)
    assert s.resolve(Path("data/sample/inventory.csv")) == tmp_path / "data/sample/inventory.csv"
    absolute = tmp_path / "elsewhere" / "x.csv"
    assert s.resolve(absolute) == absolute
    assert Settings().resolve(Path("config/tier_rules.toml")) == Path("config/tier_rules.toml")


def test_reference_loads_from_base_dir_outside_repo_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from reno_agents.reference import load_reference

    repo = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)  # the default relative paths don't exist here
    ref = load_reference(Settings(base_dir=repo))
    assert ref.labor and ref.tier_rules.rules


@pytest.mark.parametrize(
    "value", ["1767225600", "2026-01-01T00:00", "2026-01-01 00:00:00", "20260101", "2026-1-1"]
)
def test_holidays_refuse_epoch_and_datetime(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("RENO_HOLIDAYS", value)
    with pytest.raises(ValidationError, match="YYYY-MM-DD"):
        Settings()


def test_holidays_refuse_non_date_values_in_code() -> None:
    with pytest.raises(ValidationError):
        Settings(holidays=frozenset({1767225600}))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(holidays=frozenset({datetime(2026, 1, 1)}))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(holidays=(x for x in [1767225600]))  # type: ignore[arg-type]
    assert Settings(holidays=frozenset({date(2026, 1, 1)})).holidays == {date(2026, 1, 1)}


@pytest.mark.parametrize("field", ["smtp_port", "session_max_age_s", "outbox_max_attempts"])
def test_phase3_numbers_refuse_non_ascii_digits(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setenv(f"RENO_{field.upper()}", "６０")
    with pytest.raises(ValidationError, match="ASCII digits"):
        Settings()


# --- start-up errors never print a value (M9) ---------------------------------------------------


def test_get_settings_error_names_variables_and_never_a_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.config import SettingsError, get_settings

    secret = "smtp-secret-value-never-print-me"
    monkeypatch.setenv("RENO_APP_ENV", "prod")
    monkeypatch.setenv("RENO_SECRET_KEY", "too-short")
    monkeypatch.setenv("RENO_SMTP_PASSWORD", secret)
    monkeypatch.setenv("RENO_DATABASE_URL", "postgresql://user:db-secret-value@host/db")
    get_settings.cache_clear()
    try:
        with pytest.raises(SettingsError) as excinfo:
            get_settings()
        monkeypatch.setenv("RENO_SMTP_PORT", "not-a-number")  # a field error shows up on its own
        get_settings.cache_clear()
        with pytest.raises(SettingsError) as port_error:
            get_settings()
    finally:
        get_settings.cache_clear()
    assert "RENO_SECRET_KEY" in str(excinfo.value)
    assert "RENO_SMTP_PORT" in str(port_error.value)
    for text in (str(excinfo.value), str(port_error.value)):
        for hidden in (secret, "db-secret-value", "too-short", "not-a-number"):
            assert hidden not in text
    assert excinfo.value.__cause__ is None and excinfo.value.__suppress_context__


def test_a_bad_database_url_is_reported_without_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from reno_agents.config import SettingsError

    monkeypatch.setenv("RENO_DATABASE_URL", "postgresql://user:db-secret-value@host:notaport/db")
    with pytest.raises(SettingsError) as excinfo:
        _ = Settings().effective_database_url
    assert "RENO_DATABASE_URL" in str(excinfo.value)
    assert "db-secret-value" not in str(excinfo.value) and "notaport" not in str(excinfo.value)


def test_settings_messages_do_not_echo_the_offending_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from reno_agents.config import SettingsError, get_settings

    monkeypatch.setenv("RENO_TIMEZONE", "Mars/Olympus-secretish")
    get_settings.cache_clear()
    try:
        with pytest.raises(SettingsError) as excinfo:
            get_settings()
    finally:
        get_settings.cache_clear()
    assert "secretish" not in str(excinfo.value) and "RENO_TIMEZONE" in str(excinfo.value)


def test_prod_refuses_the_placeholder_in_any_case() -> None:
    with pytest.raises(ValueError):
        Settings(app_env="prod", secret_key="ChangeMe-q7Zk3VbN9xLp2WmT5yHs8DfG1aRc4EuJ")  # type: ignore[arg-type]
