"""Job-queue fixtures: a file-based SQLite database shared by several sessions."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import Base, make_engine, make_session_factory


@pytest.fixture
def file_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """A session factory on a file-based SQLite DB, so sessions use separate connections.

    Lazy transactions, like the worker's own factory (``reno-worker`` never takes SQLite's write
    lock for a session that has only read): these tests hold several sessions open at once.
    """
    eng = make_engine(f"sqlite:///{tmp_path / 'jobs.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


@pytest.fixture
def clean_handlers() -> Iterator[dict[str, Any]]:
    """Tests register throwaway handlers; restore the registry afterwards."""
    from reno_agents.jobs import worker

    saved = dict(worker.HANDLERS)
    yield worker.HANDLERS
    worker.HANDLERS.clear()
    worker.HANDLERS.update(saved)
