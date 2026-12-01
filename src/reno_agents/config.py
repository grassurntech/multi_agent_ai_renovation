"""Runtime settings, read from ``RENO_*`` environment variables."""

from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from reno_agents.domain.enums import Grade


def _split_comma_list(value: Any) -> Any:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Settings(BaseSettings):
    """Every default comes from the design doc."""

    model_config = SettingsConfigDict(env_prefix="RENO_", env_file=None)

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
    database_url: str = "sqlite:///./data/local/reno.sqlite3"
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
    job_max_attempts: int = Field(default=3, gt=0)
    job_stale_after_s: int = Field(default=900, gt=0)
    daily_run_hour: int = Field(default=7, ge=0, le=23)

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
        "job_max_attempts",
        "job_stale_after_s",
        "daily_run_hour",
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

    @field_validator("workdays")
    @classmethod
    def _check_workdays(cls, value: frozenset[int]) -> frozenset[int]:
        if not value:
            raise ValueError("at least one workday is required")
        bad = sorted(d for d in value if not 0 <= d <= 6)
        if bad:
            raise ValueError(f"workdays must be 0 (Mon) to 6 (Sun), got {bad}")
        return value


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, read once."""
    return Settings()
