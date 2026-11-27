"""Shared fixtures and marker gates. Later waves add their own ``tests/<area>/conftest.py``."""

import os
import shutil
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Unit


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
