"""Named DB locks with expiry: exclusive until the TTL passes, then taken over atomically."""

import threading
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import utcnow
from reno_agents.db.models import Lock
from reno_agents.jobs.locks import release, try_acquire


def test_lock_exclusive_until_expiry(session: Session) -> None:
    now = utcnow()
    assert try_acquire(session, "daily:2026-11-30", "a", 60, now) is True
    assert try_acquire(session, "daily:2026-11-30", "b", 60, now + timedelta(seconds=59)) is False
    # Expiry is inclusive: at exactly expires_at the lock is free (typed timestamp binding).
    assert try_acquire(session, "daily:2026-11-30", "b", 60, now + timedelta(seconds=60)) is True
    session.expire_all()
    got = session.get(Lock, "daily:2026-11-30")
    assert got is not None
    assert (got.holder, got.expires_at) == ("b", now + timedelta(seconds=120))


def test_lock_same_holder_reacquires_and_extends(session: Session) -> None:
    now = utcnow()
    assert try_acquire(session, "n", "a", 60, now)
    assert try_acquire(session, "n", "a", 60, now + timedelta(seconds=30))
    assert not try_acquire(session, "n", "b", 60, now + timedelta(seconds=80))
    session.expire_all()
    got = session.get(Lock, "n")
    assert got is not None and got.expires_at == now + timedelta(seconds=90)


def test_locks_are_independent_by_name(session: Session) -> None:
    now = utcnow()
    assert try_acquire(session, "one", "a", 60, now)
    assert try_acquire(session, "two", "b", 60, now)


def test_now_defaults_to_current_time(session: Session) -> None:
    assert try_acquire(session, "n", "a", 60)
    assert not try_acquire(session, "n", "b", 60)


def test_release_frees_lock_for_others(session: Session) -> None:
    now = utcnow()
    assert try_acquire(session, "n", "a", 600, now)
    release(session, "n", "a")
    assert try_acquire(session, "n", "b", 600, now)


def test_release_by_non_holder_is_ignored(session: Session) -> None:
    now = utcnow()
    assert try_acquire(session, "n", "a", 600, now)
    release(session, "n", "b")
    release(session, "missing", "a")
    assert not try_acquire(session, "n", "b", 600, now)


def test_acquire_is_visible_to_other_sessions(file_factory: sessionmaker[Session]) -> None:
    now = utcnow()
    with file_factory() as s1, file_factory() as s2:
        assert try_acquire(s1, "n", "a", 60, now)
        assert not try_acquire(s2, "n", "b", 60, now)


def test_concurrent_acquire_has_one_winner(file_factory: sessionmaker[Session]) -> None:
    now = utcnow()
    wins: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def work(holder: str) -> None:
        try:
            with file_factory() as s:
                start.wait()
                if try_acquire(s, "daily:x", holder, 60, now):
                    wins.append(holder)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(f"h{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    assert len(wins) == 1


def test_concurrent_takeover_of_expired_lock_has_one_winner(
    file_factory: sessionmaker[Session],
) -> None:
    now = utcnow()
    with file_factory() as s:
        assert try_acquire(s, "n", "old", 1, now - timedelta(seconds=10))
    wins: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def work(holder: str) -> None:
        try:
            with file_factory() as s:
                start.wait()
                if try_acquire(s, "n", holder, 60, now):
                    wins.append(holder)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(f"h{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    assert len(wins) == 1


@pytest.mark.parametrize("ttl", [0, -10])
def test_non_positive_ttl_is_rejected(session: Session, ttl: int) -> None:
    with pytest.raises(ValueError, match="ttl_s"):
        try_acquire(session, "n", "a", ttl)
