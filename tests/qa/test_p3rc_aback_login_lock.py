"""P3 re-check adversarial QA (backend): an anonymous login attempt and SQLite's write lock.

``web.deps.LAZY_POST_PATHS`` makes ``/login`` lazy so that "an anonymous caller must not be able to
hold the write lock" with the ~0.14 s scrypt. ``authenticate`` however runs its atomic failure
reservation (an UPDATE, which takes the write lock) BEFORE the password check, so for an account
that exists the lock is held through the scrypt anyway.
"""

import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, lazy_session, make_engine, make_session_factory, utcnow
from reno_agents.db.models import User
from reno_agents.passwords import hash_password
from reno_agents.services import users as users_mod
from reno_agents.services.users import authenticate


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Path, sessionmaker[Session]]]:
    path = tmp_path / "login.sqlite3"
    eng = make_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng)  # the web app's factory (BEGIN IMMEDIATE by default)
    with factory() as s:
        s.add(
            User(
                email="pm@example.com", display_name="pm", roles=["pm"],
                password_hash=hash_password("Correct-horse-battery-9"),
            )
        )  # fmt: skip
        s.commit()
    yield path, factory
    eng.dispose()


def _write_blocked_during(path: Path, run: object) -> bool:
    """Run ``run()`` in a thread; True if another writer found the lock taken while it ran."""
    blocked = False
    t = threading.Thread(target=run)  # type: ignore[arg-type]
    t.start()
    while t.is_alive():
        con = sqlite3.connect(path, timeout=0.01, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        except sqlite3.OperationalError:
            blocked = True
        finally:
            con.close()
        time.sleep(0.01)
    t.join()
    return blocked


def _attempt(factory: sessionmaker[Session], email: str) -> object:
    def run() -> None:
        with lazy_session(factory) as s:  # exactly what ``deps.db`` gives POST /login
            authenticate(s, email, "wrong-password-1", now=utcnow(), settings=Settings())
            s.commit()

    return run


@pytest.fixture
def slow_password_check(monkeypatch: pytest.MonkeyPatch) -> None:
    real = users_mod.verify_password

    def slow(password: str, stored: str | None) -> bool:
        time.sleep(0.6)  # stands in for scrypt (~0.14 s) so the probe cannot miss it
        return real(password, stored)

    monkeypatch.setattr(users_mod, "verify_password", slow)


def test_a_login_for_an_unknown_email_never_blocks_other_writers(
    db: tuple[Path, sessionmaker[Session]], slow_password_check: None
) -> None:
    path, factory = db
    assert _write_blocked_during(path, _attempt(factory, "nobody@example.com")) is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-12: for an account that exists, authenticate() runs _reserve_attempt (an "
        "UPDATE) before verify_password, so on SQLite the request owns the write lock for the "
        "whole scrypt (and after the account is locked out the UPDATE still starts a write "
        "transaction). Anyone who knows one login email can keep every other write waiting by "
        "sending wrong passwords in parallel, which is exactly what LAZY_POST_PATHS set out to "
        "prevent."
    ),
)
def test_a_login_for_a_known_email_does_not_hold_the_write_lock_during_the_password_check(
    db: tuple[Path, sessionmaker[Session]], slow_password_check: None
) -> None:
    path, factory = db
    assert _write_blocked_during(path, _attempt(factory, "pm@example.com")) is False
