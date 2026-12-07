"""Runtime settings, read from ``RENO_*`` environment variables."""

import re
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from zoneinfo import available_timezones

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

from reno_agents.domain.enums import Grade

DEFAULT_SECRET_KEY = "changeme"
MIN_PROD_SECRET_CHARS = 32
MIN_PROD_SECRET_DISTINCT = 8
MIN_PROD_CRON_TOKEN_CHARS = 32
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _split_comma_list(value: Any) -> Any:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


@lru_cache
def _known_timezones() -> frozenset[str]:
    # From the bundled ``tzdata`` package where the OS has none, so every platform agrees.
    return frozenset(available_timezones())


def _strong_secret(value: str, min_chars: int) -> bool:
    stripped = value.strip()
    return len(stripped) >= min_chars and len(set(stripped)) >= MIN_PROD_SECRET_DISTINCT


def _strict_date(value: Any) -> Any:
    """Accept only ``YYYY-MM-DD`` text or a ``date``: never an epoch number or a datetime."""
    if isinstance(value, datetime) or not isinstance(value, (str, date)):
        raise ValueError("holidays must be dates written YYYY-MM-DD")
    if isinstance(value, str) and not _ISO_DATE.fullmatch(value):
        raise ValueError("holidays must be dates written YYYY-MM-DD")
    return value


class Settings(BaseSettings):
    """Every default comes from the design doc."""

    # A validation error names the field and reason, not the input, which may be a secret.
    model_config = SettingsConfigDict(env_prefix="RENO_", env_file=None, hide_input_in_errors=True)

    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    approval_threshold: Decimal = Field(default=Decimal("15000"), ge=0, allow_inf_nan=False)
    preferred_grade: Grade = Grade.BETTER
    change_request_pct: Decimal = Field(default=Decimal("10"), ge=0, allow_inf_nan=False)
    low_confidence_threshold: float = Field(default=0.5, ge=0, le=1, allow_inf_nan=False)
    blocked_alert_days: int = Field(default=2, ge=0)
    slip_alert_days: int = Field(default=7, ge=0)
    overspend_alert_pct: Decimal = Field(default=Decimal("10"), ge=0, allow_inf_nan=False)
    qa_deviation_pct: Decimal = Field(
        default=Decimal("10"), ge=0, lt=100, decimal_places=2, allow_inf_nan=False
    )
    hours_per_day: Decimal = Field(
        default=Decimal("8"), ge=Decimal("0.01"), le=24, allow_inf_nan=False
    )
    workdays: Annotated[frozenset[int], NoDecode] = frozenset({0, 1, 2, 3, 4})
    holidays: Annotated[frozenset[date], NoDecode] = frozenset()

    # Phase 2: storage, inputs, models, media limits, jobs.
    # May hold a password, so it is left out of ``repr`` (``SecretStr`` fields mask themselves).
    database_url: str = Field(default="sqlite:///./data/local/reno.sqlite3", repr=False)
    media_root: Path = Path("data/local/media")
    inventory_csv: Path = Path("data/sample/inventory.csv")
    labor_csv: Path = Path("data/sample/labor_rates.csv")
    tier_rules_path: Path = Path("config/tier_rules.toml")
    assessor_model: str = "gemini-pro-latest"
    planner_model: str = "gemini-flash-latest"
    coordinator_model: str = "gemini-flash-latest"
    qa_model: str = "gemini-pro-latest"
    video_mode: Literal["auto", "native", "frames"] = "auto"
    native_video_max_mb: int = Field(default=20, gt=0)
    max_photo_mb: int = Field(default=50, gt=0)
    max_video_mb: int = Field(default=500, gt=0)
    max_items_per_upload: int = Field(default=100, gt=0)
    frame_interval_s: float = Field(default=3.0, gt=0, allow_inf_nan=False)
    max_frames_per_video: int = Field(default=60, gt=0)
    scene_threshold: float = Field(default=0.4, ge=0, le=1, allow_inf_nan=False)
    model_image_max_px: int = Field(default=1600, gt=0)
    batch_max_items: int = Field(default=20, gt=0)
    batch_max_mb: int = Field(default=15, gt=0)
    # Cost limits (a run's model calls and memory grow with what a unit holds). The media per
    # phase of one unit is the limit uploads enforce, and it bounds a run's calls: every batch
    # holds at least one file, so an assessment makes at most that many and QA at most twice that.
    # ``max_batches_per_run`` is a backstop at exactly that ceiling; lowering it means a unit can
    # be accepted at upload and then refused at run time until it is raised again (media cannot
    # be deleted).
    max_media_per_unit_phase: int = Field(default=200, gt=0)
    max_batches_per_run: int = Field(default=400, gt=0)
    job_max_attempts: int = Field(default=3, gt=0)
    job_stale_after_s: int = Field(default=900, gt=0)
    daily_run_hour: int = Field(default=7, ge=0, le=23)

    # Phase 3: web app, auth, email, time zone, storage backend, deploy.
    app_env: Literal["dev", "prod"] = "dev"
    secret_key: SecretStr = SecretStr(DEFAULT_SECRET_KEY)
    public_url: str = "http://localhost:8000"
    web_host: str | None = None  # None: 0.0.0.0 in prod, 127.0.0.1 (loopback) in dev
    timezone: str = "UTC"
    session_max_age_s: int = Field(default=43200, gt=0)
    login_max_failures: int = Field(default=5, gt=0)
    login_lockout_s: int = Field(default=900, gt=0)
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, gt=0, le=65535)
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str = "reno@example.com"
    smtp_starttls: bool = True
    cron_token: SecretStr | None = None
    media_backend: Literal["local", "gcs"] = "local"
    gcs_bucket: str | None = None
    base_dir: Path = Path(".")
    job_heartbeat_s: int = Field(default=60, gt=0)
    outbox_max_attempts: int = Field(default=5, gt=0)

    def resolve(self, path: Path) -> Path:
        """``path`` joined onto ``base_dir`` when relative; absolute paths are returned as is.

        Every data path setting (``media_root``, the CSVs, the tier rules) is read through this,
        so the app and worker don't depend on the directory they were started in (TD-007).
        """
        return path if path.is_absolute() else self.base_dir / path

    @property
    def effective_database_url(self) -> str:
        """``database_url`` with a relative SQLite file joined onto ``base_dir`` (TD-007).

        Every process (web, worker, migrations, CLI) connects through this, so they share one
        database whatever directory they start in. Other URLs are returned unchanged.
        """
        try:
            url = make_url(self.database_url)
        except Exception:
            # The text may hold a password: say which variable, not what it says.
            raise SettingsError("RENO_DATABASE_URL: not a valid database URL") from None
        if url.get_backend_name() != "sqlite" or not url.database:
            return self.database_url
        if url.database == ":memory:" or url.database.startswith("file:"):
            return self.database_url
        path = Path(url.database)
        if path.is_absolute():
            return self.database_url
        return url.set(database=str(self.resolve(path))).render_as_string(hide_password=False)

    @field_validator(
        "approval_threshold",
        "change_request_pct",
        "low_confidence_threshold",
        "blocked_alert_days",
        "slip_alert_days",
        "overspend_alert_pct",
        "qa_deviation_pct",
        "hours_per_day",
        "native_video_max_mb",
        "max_photo_mb",
        "max_video_mb",
        "max_items_per_upload",
        "frame_interval_s",
        "max_frames_per_video",
        "scene_threshold",
        "model_image_max_px",
        "batch_max_items",
        "batch_max_mb",
        "max_media_per_unit_phase",
        "max_batches_per_run",
        "job_max_attempts",
        "job_stale_after_s",
        "daily_run_hour",
        "session_max_age_s",
        "login_max_failures",
        "login_lockout_s",
        "smtp_port",
        "job_heartbeat_s",
        "outbox_max_attempts",
        mode="before",
    )
    @classmethod
    def _ascii_numbers(cls, value: Any) -> Any:
        # Refuse look-alike digits such as full-width "１５０００" instead of reading them.
        if isinstance(value, str) and not value.strip().isascii():
            raise ValueError("numbers must be written with ASCII digits")
        return value

    @field_validator("workdays", "holidays", mode="before")
    @classmethod
    def _parse_comma_list(cls, value: Any) -> Any:
        return _split_comma_list(value)

    @field_validator("holidays", mode="before")
    @classmethod
    def _check_holiday_format(cls, value: Any) -> Any:
        # Before-validators run last-defined first, so this one splits the text itself.
        value = _split_comma_list(value)
        if not isinstance(value, (str, bytes)) and hasattr(value, "__iter__"):
            value = list(value)  # a generator is read once, here
            for item in value:
                _strict_date(item)
        return value

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        if value not in _known_timezones():
            raise ValueError("unknown time zone; use an IANA name such as UTC")
        return value

    @field_validator(
        "smtp_host",
        "smtp_user",
        "smtp_password",
        "cron_token",
        "gcs_bucket",
        "web_host",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        # An empty optional variable (RENO_CRON_TOKEN=) counts as unset: it can't enable a feature.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("smtp_from", "smtp_host", "smtp_user", "public_url", "gcs_bucket", "web_host")
    @classmethod
    def _one_line(cls, value: str | None) -> str | None:
        if value is not None and any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("must be a single line with no control characters")
        return value

    @model_validator(mode="after")
    def _check_cross_fields(self) -> Self:
        if self.app_env == "prod":
            key = self.secret_key.get_secret_value()
            if DEFAULT_SECRET_KEY in key.casefold() or not _strong_secret(
                key, MIN_PROD_SECRET_CHARS
            ):
                raise ValueError(
                    "secret_key: RENO_SECRET_KEY must be set to a random value of at least "
                    f"{MIN_PROD_SECRET_CHARS} characters when RENO_APP_ENV=prod"
                )
            token = self.cron_token
            if token is not None and not _strong_secret(
                token.get_secret_value(), MIN_PROD_CRON_TOKEN_CHARS
            ):
                raise ValueError(
                    "cron_token: RENO_CRON_TOKEN must be a random value of at least "
                    f"{MIN_PROD_CRON_TOKEN_CHARS} characters when RENO_APP_ENV=prod"
                )
        if self.media_backend == "gcs" and not (self.gcs_bucket or "").strip():
            raise ValueError("gcs_bucket: RENO_GCS_BUCKET is required when RENO_MEDIA_BACKEND=gcs")
        return self

    @field_validator("workdays")
    @classmethod
    def _check_workdays(cls, value: frozenset[int]) -> frozenset[int]:
        if not value:
            raise ValueError("at least one workday is required")
        bad = sorted(d for d in value if not 0 <= d <= 6)
        if bad:
            raise ValueError("workdays must be 0 (Mon) to 6 (Sun)")
        return value


class SettingsError(ValueError):
    """The settings in the environment are invalid. The message names each variable and the
    reason, never a value: a value can be a secret (the session key, the SMTP password, a
    database URL), and a pydantic error prints the whole input."""


def settings_problems(exc: ValidationError, prefix: str = "") -> str:
    """``FIELD: reason`` for each problem, never the offending value (it may be a secret)."""
    problems = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        field = ".".join(str(part) for part in err["loc"])
        reason = " ".join(str(err["msg"]).removeprefix("Value error, ").split())
        if not field:  # a cross-field check: its message names the variables itself
            problems.append(reason)
            continue
        problems.append(f"{prefix}{field.upper() if prefix else field}: {reason}")
    return "; ".join(problems)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, read once.

    Raises ``SettingsError`` (variable names and reasons only) for invalid settings, so no entry
    point can print a secret as part of a start-up traceback.
    """
    try:
        return Settings()
    except ValidationError as exc:
        problems = settings_problems(exc, "RENO_")
    raise SettingsError(problems) from None  # outside the except: no chained error holds the input
