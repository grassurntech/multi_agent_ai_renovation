"""How ``make_engine`` starts SQLite transactions (H1): the write lock comes first, never late.

SQLite ignores ``SELECT ... FOR UPDATE``, so a "lock the row, re-read, check, write" guard only
holds if the transaction already owns the write lock when it re-reads. ``make_engine`` therefore
starts every transaction with ``BEGIN IMMEDIATE``, except sessions made ``lazy`` (the worker, the
CLI, a GET page, an upload being stored), which keep pysqlite's behaviour so that a session that
only reads never blocks writers, and take the lock at ``SELECT ... FOR UPDATE``.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from reno_agents.db.base import (
    Base,
    acquire_write_lock,
    lazy_session,
    make_engine,
    make_session_factory,
)
from reno_agents.db.models import Unit


@pytest.fixture
def url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'tx.sqlite3'}"


@pytest.fixture
def engine(url: str) -> Iterator[Engine]:
    eng = make_engine(url)
    Base.metadata.create_all(eng)
    with sessionmaker(eng)() as s:
        s.add(Unit(code="U-TX", label="tx"))
        s.commit()
    yield eng
    eng.dispose()


@pytest.fixture
def impatient(url: str) -> Iterator[Engine]:
    """A second connection that gives up after 0.2 s, to probe whether the write lock is taken."""
    eng = make_engine(url, connect_args={"timeout": 0.2})
    yield eng
    eng.dispose()


def _can_write(other: Engine) -> bool:
    try:
        with other.connect() as c:
            c.execute(text("UPDATE units SET label = 'probe'"))
            c.rollback()
    except OperationalError:
        return False
    return True


def test_default_busy_timeout_is_long_and_can_be_overridden(url: str) -> None:
    eng = make_engine(url)
    short = make_engine(url, connect_args={"timeout": 1.5})
    try:
        with eng.connect() as c:
            assert c.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30_000
        with short.connect() as c:
            assert c.exec_driver_sql("PRAGMA busy_timeout").scalar() == 1_500
    finally:
        eng.dispose()
        short.dispose()


def test_a_default_session_owns_the_write_lock_from_its_first_read(
    engine: Engine, impatient: Engine
) -> None:
    with make_session_factory(engine)() as s:
        s.scalar(select(Unit.id))  # a read, no write yet
        assert not _can_write(impatient)
        s.rollback()
        assert _can_write(impatient)


def test_a_lazy_session_that_only_reads_never_blocks_a_writer(
    engine: Engine, impatient: Engine
) -> None:
    with make_session_factory(engine, lazy=True)() as s:
        s.scalar(select(Unit.id))
        assert _can_write(impatient)


def test_lazy_session_writes_are_one_transaction_that_rolls_back(engine: Engine) -> None:
    with make_session_factory(engine, lazy=True)() as s:
        s.add(Unit(code="U-ROLLED", label="x"))
        s.flush()
        s.rollback()
    with make_session_factory(engine)() as s:
        assert s.scalar(select(Unit.id).where(Unit.code == "U-ROLLED")) is None


def test_for_update_takes_the_write_lock_in_a_lazy_session(
    engine: Engine, impatient: Engine
) -> None:
    with make_session_factory(engine, lazy=True)() as s:
        s.scalar(select(Unit.id))
        assert _can_write(impatient)
        s.scalars(select(Unit).with_for_update()).all()  # SQLite drops FOR UPDATE; we lock instead
        assert not _can_write(impatient)
        s.commit()
        assert _can_write(impatient)


def test_a_lazy_guard_rereads_the_latest_committed_row_after_locking(engine: Engine) -> None:
    """The "check, then write" shape: a change committed after the session's first read is seen by
    the locked re-read, and no stale snapshot survives to make the later write fail."""
    lazy = make_session_factory(engine, lazy=True)
    with lazy() as s, make_session_factory(engine)() as other:
        unit = s.scalars(select(Unit)).one()
        assert unit.label == "tx"
        other_unit = other.scalars(select(Unit)).one()
        other_unit.label = "changed elsewhere"
        other.commit()
        locked = s.scalars(
            select(Unit).where(Unit.id == unit.id).with_for_update(),
            execution_options={"populate_existing": True},
        ).one()
        assert locked.label == "changed elsewhere"
        locked.label = "mine"
        s.commit()
    with lazy() as s:
        assert s.scalars(select(Unit)).one().label == "mine"


def test_lazy_session_helper_matches_a_lazy_factory(engine: Engine, impatient: Engine) -> None:
    factory = make_session_factory(engine)
    with lazy_session(factory) as s:
        s.scalar(select(Unit.id))
        assert _can_write(impatient)
    with factory() as s:
        s.scalar(select(Unit.id))
        assert not _can_write(impatient)


def test_acquire_write_lock_is_safe_to_repeat_and_after_a_write(engine: Engine) -> None:
    for lazy in (False, True):
        with make_session_factory(engine, lazy=lazy)() as s:
            acquire_write_lock(s)
            acquire_write_lock(s)
            unit = s.scalars(select(Unit)).one()
            unit.label = f"lock-{lazy}"
            s.flush()
            acquire_write_lock(s)
            s.commit()
    with make_session_factory(engine)() as s:
        assert s.scalars(select(Unit)).one().label == "lock-True"


def test_savepoints_and_nested_transactions_still_work(engine: Engine) -> None:
    for lazy in (False, True):
        with make_session_factory(engine, lazy=lazy)() as s:
            s.add(Unit(code=f"U-SP-{lazy}", label="kept"))
            s.flush()
            with s.begin_nested():
                s.add(Unit(code=f"U-SP-{lazy}-gone", label="undone"))
                s.flush()
            nested = s.begin_nested()
            s.add(Unit(code=f"U-SP-{lazy}-rolled", label="undone"))
            s.flush()
            nested.rollback()
            s.commit()
    with make_session_factory(engine)() as s:
        codes = set(s.scalars(select(Unit.code)))
    assert {"U-SP-False", "U-SP-True", "U-SP-False-gone", "U-SP-True-gone"} <= codes
    assert not any(c.endswith("-rolled") for c in codes)


def test_two_sessions_sharing_one_connection_do_not_start_a_transaction_twice() -> None:
    """The unit-test engine shares one connection between sessions (StaticPool)."""
    from sqlalchemy.pool import StaticPool

    eng = make_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        Base.metadata.create_all(eng)
        factory = make_session_factory(eng)
        with factory() as a, factory() as b:
            a.add(Unit(code="U-A", label="a"))
            a.flush()
            b.scalar(select(Unit.id))
            a.commit()
            b.rollback()
    finally:
        eng.dispose()
