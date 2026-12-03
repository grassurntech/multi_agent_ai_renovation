"""P3RC2: sign-in now commits the attempt counter before the password hash.

Everything runs on a SQLite file database opened with ``make_engine``, through the same lazy
session the ``/login`` route uses, with real threads where timing matters.
"""

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.base import Base, lazy_session, make_engine, make_session_factory, utcnow
from reno_agents.db.models import User
from reno_agents.services import users
from reno_agents.services.users import authenticate, create_user, deactivate, set_password

GOOD = "correct horse battery"
NEW = "a brand new password 42"
EMAIL = "pm@example.com"


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@dataclass
class Db:
    engine: Engine
    factory: sessionmaker[Session]
    user_id: str
    admin_id: str

    def user(self) -> User:
        with lazy_session(self.factory) as s:
            found = s.get(User, self.user_id)
            assert found is not None
            return found

    def login(self, password: str, settings: Settings) -> bool:
        """One ``/login`` request: a lazy session, committed if nothing raised."""
        with lazy_session(self.factory) as s:
            found = authenticate(s, EMAIL, password, now=utcnow(), settings=settings)
            s.commit()
            return found is not None


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    engine = make_engine(f"sqlite:///{tmp_path / 'auth.sqlite3'}", connect_args={"timeout": 0.3})
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        pm = create_user(s, email=EMAIL, display_name="PM", roles=["pm"], password=GOOD)
        admin = create_user(
            s, email="admin@example.com", display_name="Admin", roles=["admin"], password=GOOD
        )
        s.commit()
        ids = (pm.id, admin.id)
    yield Db(engine, factory, *ids)
    engine.dispose()


def _during_verify(monkeypatch: pytest.MonkeyPatch, action: Any) -> None:
    """Run ``action`` once, while a sign-in is inside its password check."""
    real = users.verify_password
    done = threading.Event()

    def hooked(password: str, stored: str | None) -> bool:
        result = real(password, stored)
        if not done.is_set():
            done.set()
            action()
        return result

    monkeypatch.setattr(users, "verify_password", hooked)


def test_a_busy_database_during_the_last_attempt_does_not_lock_the_account_for_ever(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(login_max_failures=5, login_lockout_s=900)
    for _ in range(4):
        assert not db.login("wrong password here", settings)

    blocker = db.engine.connect()  # an IMMEDIATE transaction: holds the write lock

    def take_lock() -> None:
        blocker.begin()

    with monkeypatch.context() as m:
        _during_verify(m, take_lock)
        # Changed with the fix (it expected OperationalError here): a wrong password needs no write
        # after the reservation any more, so a busy database cannot interrupt this path.
        assert not db.login("wrong password here", settings)
    blocker.rollback()
    blocker.close()

    after = db.user()
    # A year later, with the right password:
    with lazy_session(db.factory) as s:
        found = authenticate(s, EMAIL, GOOD, now=utcnow() + timedelta(days=365), settings=settings)
        s.commit()
    assert found is not None, (
        f"locked for ever: failed_logins={after.failed_logins} locked_until={after.locked_until}"
    )


def test_right_passwords_that_hit_a_busy_database_do_not_lock_the_account(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(login_max_failures=3, login_lockout_s=900)
    for _ in range(3):
        blocker = db.engine.connect()
        with monkeypatch.context() as m:
            _during_verify(m, blocker.begin)
            with pytest.raises(OperationalError):
                db.login(GOOD, settings)
        blocker.rollback()
        blocker.close()
    # Changed with the fix (it expected an immediate success): right passwords whose success could
    # not be recorded still count, so after three the account is locked, but only for the normal
    # lockout time; it never stays locked.
    assert not db.login(GOOD, settings)
    with lazy_session(db.factory) as s:
        later = utcnow() + timedelta(seconds=settings.login_lockout_s + 1)
        found = authenticate(s, EMAIL, GOOD, now=later, settings=settings)
        s.commit()
    assert found is not None, f"failed_logins={db.user().failed_logins}"


def test_a_rehash_at_sign_in_does_not_undo_a_password_change_made_meanwhile(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings()
    with monkeypatch.context() as m:
        m.setattr(passwords, "SCRYPT_N", 2**7)  # the stored hash has older parameters
        old_hash = passwords.hash_password(GOOD)
    with db.factory() as s:
        s.execute(update(User).where(User.id == db.user_id).values(password_hash=old_hash))
        s.commit()

    def change() -> None:
        with db.factory() as s:
            set_password(s, db.user_id, NEW)  # e.g. the admin resets a leaked password
            s.commit()

    with monkeypatch.context() as m:
        _during_verify(m, change)
        db.login(GOOD, settings)  # the old (leaked) password, in flight during the reset

    assert not db.login(GOOD, settings), "the old password works again after the reset"
    assert db.login(NEW, settings), "the new password no longer works"


def test_a_password_change_during_sign_in_leaves_no_usable_session(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings()

    def change() -> None:
        with db.factory() as s:
            set_password(s, db.user_id, NEW)
            s.commit()

    with monkeypatch.context() as m:
        _during_verify(m, change)
        with lazy_session(db.factory) as s:
            found = authenticate(s, EMAIL, GOOD, now=utcnow(), settings=settings)
            epoch = found.session_epoch if found else None
            s.commit()
    assert epoch != db.user().session_epoch  # the cookie it would get is already dead
    assert not db.login(GOOD, settings)


def test_a_deactivation_during_sign_in_leaves_no_usable_session(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings()

    def off() -> None:
        with db.factory() as s:
            deactivate(s, db.user_id, actor_id=db.admin_id)
            s.commit()

    with monkeypatch.context() as m:
        _during_verify(m, off)
        with lazy_session(db.factory) as s:
            found = authenticate(s, EMAIL, GOOD, now=utcnow(), settings=settings)
            epoch = found.session_epoch if found else None
            s.commit()
    row = db.user()
    assert not row.active
    assert epoch != row.session_epoch


@pytest.mark.parametrize("attempt", range(5))
def test_parallel_guesses_never_get_more_password_checks_than_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attempt: int
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'guess.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        create_user(s, email=EMAIL, display_name="PM", roles=["pm"], password=GOOD)
        s.commit()
    settings = Settings(login_max_failures=5, login_lockout_s=900)
    real = users.verify_password
    real_checks: list[str] = []

    def counted(password: str, stored: str | None) -> bool:
        if stored is not None:
            real_checks.append(password)
        return real(password, stored)

    monkeypatch.setattr(users, "verify_password", counted)
    n = 30
    barrier = threading.Barrier(n)
    errors: list[str] = []

    def guess(i: int) -> None:
        barrier.wait(timeout=30)
        try:
            with lazy_session(factory) as s:
                authenticate(s, EMAIL, f"wrong guess number {i}", now=utcnow(), settings=settings)
                s.commit()
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=guess, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    with factory() as s:
        row = s.scalar(select(User))
    engine.dispose()
    assert not errors, errors
    assert len(real_checks) <= 5
    assert row is not None and row.locked_until is not None
