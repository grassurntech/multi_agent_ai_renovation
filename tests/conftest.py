"""Shared fixtures and marker gates. Later waves add their own ``tests/<area>/conftest.py``."""

import os
import shutil
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from reno_agents.config import get_settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Unit

# Variables that steer the test run itself, not the app under test.
RUNNER_VARS = frozenset({"RENO_LIVE_TESTS", "RENO_LIVE_QA_PHOTOS", "RENO_UPSTREAM_REPO_CHECKS"})
PROVIDER_KEYS = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
    }
)
_developer_settings = pytest.StashKey[dict[str, str]]()

# No library may load a developer's ``.env`` into ``os.environ``. ADK's agent loader reads one from
# the app folder or any parent; LiteLLM, on import, one above its own files (so above ``.venv``).
os.environ["ADK_DISABLE_LOAD_DOTENV"] = "1"
os.environ["LITELLM_MODE"] = "PRODUCTION"


def is_developer_setting(name: str) -> bool:
    name = name.upper()  # settings are read whatever the case of the name
    return name in PROVIDER_KEYS or (name.startswith("RENO_") and name not in RUNNER_VARS)


def pytest_configure(config: pytest.Config) -> None:
    """Take the developer's exported settings out before any test module or fixture reads them.

    A hook, not import-time code, so that importing this file again removes nothing. A
    sub-folder ``conftest.py`` can be imported before it runs, so none may read settings at import.
    """
    config.stash[_developer_settings] = {
        n: os.environ.pop(n) for n in list(os.environ) if is_developer_setting(n)
    }


@pytest.fixture(autouse=True)
def _settings_for_live_tests(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Live tests alone get the developer's settings and provider keys back."""
    if request.node.get_closest_marker("live") is None:
        yield
        return
    for name, value in request.config.stash[_developer_settings].items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def skip_reason(markers: set[str]) -> str | None:
    """Why a test with these markers must be skipped here, or None to run it."""
    if "live" in markers and os.environ.get("RENO_LIVE_TESTS") != "1":
        return "live model test: set RENO_LIVE_TESTS=1 to run"
    if "requires_ffmpeg" in markers and (
        shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None
    ):
        return "needs ffmpeg and ffprobe on PATH"
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        reason = skip_reason({m.name for m in item.iter_markers()})
        if reason is not None:
            item.add_marker(pytest.mark.skip(reason=reason))


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = make_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with make_session_factory(engine)() as s:
        yield s


@pytest.fixture
def unit(session: Session) -> Unit:
    u = Unit(code="U-TEST-1", label="Test unit")
    session.add(u)
    session.flush()
    return u
