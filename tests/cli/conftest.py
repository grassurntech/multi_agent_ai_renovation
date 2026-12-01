"""Fixtures for the ``reno`` CLI tests: a temporary base folder and settings that point into it.

No test here calls a real model. Model keys are removed from the environment; tests that need
the key check to pass set a dummy value themselves.
"""

import io
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from PIL import Image

from reno_agents.cli.main import main
from reno_agents.config import Settings

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
KEY_VARS = (
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)


@dataclass
class Result:
    code: int
    out: str
    err: str


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_") or name in KEY_VARS:
            monkeypatch.delenv(name)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        base_dir=tmp_path,
        database_url="sqlite:///./data/local/reno.sqlite3",
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        assessor_model="gemini-assessor-test",
        planner_model="gemini-planner-test",
    )


@pytest.fixture
def reno(settings: Settings, capsys: pytest.CaptureFixture[str]) -> Callable[..., Result]:
    """Run ``reno <argv>`` in-process and capture its exit code, stdout and stderr."""

    def run(*argv: str) -> Result:
        capsys.readouterr()  # drop anything printed before this command
        code = main(list(argv), settings=settings)
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err)

    return run


@pytest.fixture
def jpeg() -> Callable[[tuple[int, int, int]], bytes]:
    """``jpeg((r, g, b))``: a small JPEG of one colour (different colours, different files)."""

    def make(colour: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), colour).save(buf, format="JPEG")
        return buf.getvalue()

    return make
