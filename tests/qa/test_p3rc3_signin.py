"""P3RC3: sign-in attempt counting and locking, on a SQLite file with real threads.

The session is built the way ``POST /login`` builds it (a lazy session from the web's factory).
"""

import os
import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import sessionmaker

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.base import Base, lazy_session, make_engine, make_session_factory, utcnow
from reno_agents.db.models import User
from reno_agents.services import users

EMAIL, GOOD, BAD = "victim@example.com", "correct horse battery", "wrong horse battery!"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**10)
    yield


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Engine, sessionmaker[Any]]]:
    engine = make_engine(f"sqlite:///{tmp_path / 'p3rc3.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        users.create_user(s, email=EMAIL, display_name="v", roles=["admin"], password=GOOD)
        s.commit()
    yield engine, factory
    engine.dispose()


def _login(factory: sessionmaker[Any], password: str, now: Any = None) -> User | None:
    with lazy_session(factory) as s:
        got = users.authenticate(s, EMAIL, password, now=now or utcnow(), settings=Settings())
        s.commit()
        return got


def _row(factory: sessionmaker[Any]) -> User:
    with factory() as s:
        return s.scalars(select(User)).one()


def _checked(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """One entry per password check made against the account's real hash."""
    seen: list[bool] = []
    real = users.verify_password

    def spy(password: str, stored: str | None) -> bool:
        ok = real(password, stored)
        if stored is not None:
            seen.append(ok)
        return ok

    monkeypatch.setattr(users, "verify_password", spy)
    return seen


def _storm(factory: sessionmaker[Any], n: int, now: Any = None) -> list[BaseException]:
    gate = threading.Barrier(n)
    errors: list[BaseException] = []

    def go() -> None:
        gate.wait()
        try:
            assert _login(factory, BAD, now) is None
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    return errors


@pytest.mark.parametrize("attempt", range(5))
def test_parallel_guesses_never_pass_the_cap_in_a_window_nor_after_the_lock_expires(
    db: tuple[Engine, sessionmaker[Any]], monkeypatch: pytest.MonkeyPatch, attempt: int
) -> None:
    _, factory = db
    seen = _checked(monkeypatch)
    assert _storm(factory, 40) == []
    assert len(seen) == 5
    locked = _row(factory)
    assert locked.failed_logins == 0 and locked.locked_until is not None
    assert _login(factory, GOOD) is None  # locked: even the right password
    assert len(seen) == 5
    later = locked.locked_until + timedelta(microseconds=1)
    assert _storm(factory, 40, later) == []
    assert len(seen) == 10
    again = _row(factory).locked_until
    assert again is not None and again > later
    assert _login(factory, GOOD, again + timedelta(seconds=1)) is not None
    row = _row(factory)
    assert (row.failed_logins, row.locked_until) == (0, None)


def test_the_lock_written_by_the_case_expression_compares_like_any_other_timestamp(
    db: tuple[Engine, sessionmaker[Any]],
) -> None:
    engine, factory = db
    start = utcnow().replace(microsecond=0)  # a whole second: the shortest string form
    for _ in range(5):
        _login(factory, BAD, start)
    with engine.connect() as c:
        raw = c.execute(text("select locked_until from users")).scalar_one()
    assert len(raw) == len("2026-01-01 00:00:00.000000"), raw
    assert _login(factory, GOOD, start + timedelta(seconds=899, microseconds=999999)) is None
    assert _login(factory, GOOD, start + timedelta(seconds=900)) is not None


@pytest.mark.parametrize("failed", [4, 5, 6, 10_000])
def test_a_legacy_row_at_or_over_the_cap_with_no_lock_is_not_stranded(
    db: tuple[Engine, sessionmaker[Any]], monkeypatch: pytest.MonkeyPatch, failed: int
) -> None:
    _, factory = db
    with factory() as s:
        s.scalars(select(User)).one().failed_logins = failed
        s.commit()
    assert _login(factory, GOOD) is not None
    with factory() as s:
        s.scalars(select(User)).one().failed_logins = failed
        s.commit()
    seen = _checked(monkeypatch)
    for _ in range(4):
        _login(factory, BAD)
    assert len(seen) == 1  # one check, then locked
    assert _row(factory).locked_until is not None


@pytest.mark.parametrize("change", ["password", "deactivate"])
def test_a_change_landing_while_the_password_is_checked_leaves_no_live_session(
    db: tuple[Engine, sessionmaker[Any]], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    _, factory = db
    with factory() as s:
        other = users.create_user(
            s, email="boss@example.com", display_name="b", roles=["admin"], password=GOOD
        )
        s.commit()
        boss = other.id
        uid = s.scalars(select(User).where(User.email == EMAIL)).one().id
    # force the rehash path as well
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**11)
    real = users.verify_password

    def slow(password: str, stored: str | None) -> bool:
        ok = real(password, stored)
        with factory() as s:
            if change == "password":
                users.set_password(s, uid, "a brand new secret!!")
            else:
                users.deactivate(s, uid, actor_id=boss)
            s.commit()
        return ok

    monkeypatch.setattr(users, "verify_password", slow)
    got = _login(factory, GOOD)
    monkeypatch.setattr(users, "verify_password", real)
    with factory() as s:
        row = s.get(User, uid)
        assert row is not None
        # whatever was returned carries an epoch the next request refuses
        assert got is None or got.session_epoch != row.session_epoch
        if change == "password":
            assert real("a brand new secret!!", row.password_hash)
            assert not real(GOOD, row.password_hash)
