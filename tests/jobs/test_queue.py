"""DB-backed job queue: enqueue, atomic claim, completion, backoff and stale requeue."""

import threading
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import utcnow
from reno_agents.db.models import Job, Unit
from reno_agents.jobs.queue import (
    MAX_BACKOFF_S,
    ClaimLost,
    claim_next,
    complete,
    enqueue,
    fail,
    requeue_stale,
)


def _add_unit(s: Session, code: str = "U-Q-1") -> Unit:
    u = Unit(code=code, label="Queue test unit")
    s.add(u)
    s.flush()
    return u


def _due_job(s: Session, kind: str, at: datetime, **kw: Any) -> Job:
    """Enqueue a job that is due from ``at`` and commit it."""
    job = enqueue(s, kind, **kw)
    job.run_after = at
    s.commit()
    return job


# --- enqueue -------------------------------------------------------------------------------


def test_enqueue_creates_queued_job(session: Session, unit: Unit) -> None:
    job = enqueue(session, "assess_unit", unit_id=unit.id, payload={"k": 1}, max_attempts=5)
    assert (job.kind, job.unit_id, job.status, job.attempts, job.max_attempts) == (
        "assess_unit",
        unit.id,
        "queued",
        0,
        5,
    )
    assert job.payload == {"k": 1}


def test_enqueue_copies_payload(session: Session) -> None:
    payload = {"a": 1}
    job = enqueue(session, "x", payload=payload)
    payload["a"] = 2
    assert job.payload == {"a": 1}


def test_duplicate_enqueue_for_unit_returns_existing(session: Session, unit: Unit) -> None:
    first = enqueue(session, "assess_unit", unit_id=unit.id)
    second = enqueue(session, "assess_unit", unit_id=unit.id)
    assert second.id == first.id
    other_kind = enqueue(session, "plan_unit", unit_id=unit.id)
    assert other_kind.id != first.id
    assert len(session.scalars(select(Job)).all()) == 2


def test_duplicate_enqueue_while_running_returns_running_job(session: Session, unit: Unit) -> None:
    first = enqueue(session, "assess_unit", unit_id=unit.id)
    session.commit()
    claimed = claim_next(session, "w1", utcnow())
    assert claimed is not None and claimed.id == first.id
    assert enqueue(session, "assess_unit", unit_id=unit.id).id == first.id


def test_enqueue_after_finish_creates_new_job(session: Session, unit: Unit) -> None:
    first = enqueue(session, "assess_unit", unit_id=unit.id)
    session.commit()
    job = claim_next(session, "w1", utcnow())
    assert job is not None
    complete(session, job)
    session.commit()
    assert enqueue(session, "assess_unit", unit_id=unit.id).id != first.id


def test_enqueue_race_returns_the_job_that_won(
    session: Session, unit: Unit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer inserted between our check and our insert: return its job, no error."""
    from reno_agents.jobs import queue

    winner = enqueue(session, "assess_unit", unit_id=unit.id)
    real = queue._unfinished
    calls: list[int] = []

    def miss_first(s: Session, unit_id: str, kind: str) -> Job | None:
        calls.append(1)
        return None if len(calls) == 1 else real(s, unit_id, kind)

    monkeypatch.setattr(queue, "_unfinished", miss_first)
    assert enqueue(session, "assess_unit", unit_id=unit.id).id == winner.id
    assert len(calls) == 2
    assert session.scalars(select(Job).where(Job.unit_id == unit.id)).all() == [winner]


def test_enqueue_without_unit_is_not_deduplicated(session: Session) -> None:
    assert enqueue(session, "daily_run").id != enqueue(session, "daily_run").id


# --- claim ---------------------------------------------------------------------------------


def test_claim_marks_running_and_counts_attempt(session: Session) -> None:
    job = enqueue(session, "x")
    session.commit()
    now = utcnow()
    claimed = claim_next(session, "worker-1", now)
    assert claimed is not None and claimed.id == job.id
    assert (claimed.status, claimed.attempts, claimed.locked_by, claimed.locked_at) == (
        "running",
        1,
        "worker-1",
        now,
    )
    assert claim_next(session, "worker-1", now) is None


def test_claim_respects_run_after_including_exact_boundary(session: Session) -> None:
    job = enqueue(session, "x")
    due = utcnow() + timedelta(minutes=5)
    job.run_after = due
    session.commit()
    assert claim_next(session, "w", due - timedelta(microseconds=1)) is None
    claimed = claim_next(session, "w", due)
    assert claimed is not None and claimed.id == job.id


def test_claim_takes_oldest_first(session: Session) -> None:
    a = enqueue(session, "x")
    b = enqueue(session, "x")
    now = utcnow()
    a.created_at = now - timedelta(seconds=1)
    b.created_at = now - timedelta(seconds=2)
    session.commit()
    first = claim_next(session, "w", now)
    assert first is not None and first.id == b.id


def test_claim_is_visible_to_other_sessions(file_factory: sessionmaker[Session]) -> None:
    with file_factory() as s:
        enqueue(s, "x")
        s.commit()
        claimed = claim_next(s, "w1", utcnow())
        assert claimed is not None
    with file_factory() as other:
        got = other.get(Job, claimed.id)
        assert got is not None and got.status == "running"


def test_two_workers_never_claim_the_same_job(file_factory: sessionmaker[Session]) -> None:
    with file_factory() as s:
        enqueue(s, "x")
        s.commit()
    now = utcnow()
    with file_factory() as s1, file_factory() as s2:
        # Both sessions have read the queue before either claims.
        assert s1.scalars(select(Job)).all() and s2.scalars(select(Job)).all()
        s1.rollback()
        s2.rollback()
        got = [claim_next(s1, "w1", now), claim_next(s2, "w2", now)]
    assert sum(j is not None for j in got) == 1


def test_concurrent_claims_take_each_job_exactly_once(
    file_factory: sessionmaker[Session],
) -> None:
    with file_factory() as s:
        for _ in range(30):
            enqueue(s, "x")
        s.commit()
    now = utcnow()
    claims: dict[str, list[str]] = {}
    errors: list[BaseException] = []
    start = threading.Barrier(6)

    def work(worker_id: str) -> None:
        mine: list[str] = []
        try:
            with file_factory() as s:
                start.wait()
                while (job := claim_next(s, worker_id, now)) is not None:
                    mine.append(job.id)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        claims[worker_id] = mine

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors
    all_ids = [jid for ids in claims.values() for jid in ids]
    assert len(all_ids) == 30
    assert len(set(all_ids)) == 30


# --- complete / fail -------------------------------------------------------------------------


def test_complete_marks_done(session: Session) -> None:
    enqueue(session, "x")
    session.commit()
    job = claim_next(session, "w", utcnow())
    assert job is not None
    complete(session, job)
    session.commit()
    session.expire_all()
    got = session.get(Job, job.id)
    assert got is not None
    assert got.status == "done"
    assert got.finished_at is not None
    assert (got.locked_by, got.locked_at) == (None, None)


def test_failure_backoff_then_failed_after_max_attempts(session: Session) -> None:
    enqueue(session, "x", max_attempts=3)
    session.commit()
    t0 = utcnow()

    job = claim_next(session, "w", t0)
    assert job is not None
    fail(session, job, "boom 1", t0)
    session.commit()
    assert (job.status, job.attempts, job.error) == ("queued", 1, "boom 1")
    assert job.run_after == t0 + timedelta(seconds=60)
    assert (job.locked_by, job.locked_at) == (None, None)
    assert claim_next(session, "w", t0 + timedelta(seconds=59)) is None

    t1 = t0 + timedelta(seconds=60)
    job2 = claim_next(session, "w", t1)
    assert job2 is not None and job2.attempts == 2
    fail(session, job2, "boom 2", t1)
    session.commit()
    assert job2.status == "queued"
    assert job2.run_after == t1 + timedelta(seconds=120)

    t2 = t1 + timedelta(seconds=120)
    job3 = claim_next(session, "w", t2)
    assert job3 is not None and job3.attempts == 3
    fail(session, job3, "boom 3", t2)
    session.commit()
    assert (job3.status, job3.error, job3.finished_at) == ("failed", "boom 3", t2)
    assert claim_next(session, "w", t2 + timedelta(days=1)) is None


def test_fail_without_retry_fails_at_once(session: Session) -> None:
    enqueue(session, "x", max_attempts=3)
    session.commit()
    now = utcnow()
    job = claim_next(session, "w", now)
    assert job is not None
    fail(session, job, "unknown kind", now, retry=False)
    session.commit()
    assert (job.status, job.attempts) == ("failed", 1)


def test_fail_truncates_error(session: Session) -> None:
    enqueue(session, "x", max_attempts=1)
    session.commit()
    now = utcnow()
    job = claim_next(session, "w", now)
    assert job is not None
    fail(session, job, "e" * 5000, now)
    session.commit()
    session.expire_all()
    got = session.get(Job, job.id)
    assert got is not None and got.error is not None and len(got.error) == 2000


def test_complete_after_claim_lost_raises(file_factory: sessionmaker[Session]) -> None:
    """A stale worker that wakes up after its job was requeued and re-claimed can't finish it."""
    t0 = utcnow() - timedelta(hours=1)
    later = t0 + timedelta(hours=1)
    with file_factory() as slow, file_factory() as fresh:
        _due_job(slow, "x", t0)
        old = claim_next(slow, "slow", t0)
        assert old is not None
        assert requeue_stale(fresh, later, 900) == 1
        fresh.commit()
        new = claim_next(fresh, "fresh", later)
        assert new is not None and new.id == old.id
        with pytest.raises(ClaimLost):
            complete(slow, old)
        slow.rollback()
        with pytest.raises(ClaimLost):
            fail(slow, old, "late", later)
        slow.rollback()
    with file_factory() as s:
        got = s.get(Job, new.id)
        assert got is not None
        assert (got.status, got.locked_by, got.attempts) == ("running", "fresh", 2)


def test_complete_with_same_worker_id_after_reclaim_raises(
    file_factory: sessionmaker[Session],
) -> None:
    """Worker ids can repeat (a restart); the attempt number still tells the claims apart."""
    t0 = utcnow() - timedelta(hours=1)
    later = t0 + timedelta(hours=1)
    with file_factory() as a, file_factory() as b:
        _due_job(a, "x", t0)
        old = claim_next(a, "w", t0)
        assert old is not None
        requeue_stale(b, later, 900)
        b.commit()
        assert claim_next(b, "w", later) is not None
        with pytest.raises(ClaimLost):
            complete(a, old)


# --- stale requeue ---------------------------------------------------------------------------


def test_stale_running_job_requeued_once(session: Session) -> None:
    now = utcnow()
    _due_job(session, "x", now - timedelta(minutes=20), max_attempts=3)
    job = claim_next(session, "crashed", now - timedelta(minutes=20))
    assert job is not None
    assert requeue_stale(session, now, 900) == 1
    session.commit()
    session.expire_all()
    got = session.get(Job, job.id)
    assert got is not None
    assert (got.status, got.locked_by, got.locked_at, got.attempts) == ("queued", None, None, 1)
    assert got.run_after <= now
    assert requeue_stale(session, now, 900) == 0
    session.commit()
    again = claim_next(session, "w2", now)
    assert again is not None and again.attempts == 2


def test_fresh_running_job_not_requeued(session: Session) -> None:
    now = utcnow()
    _due_job(session, "x", now - timedelta(seconds=900))
    assert claim_next(session, "w", now - timedelta(seconds=900)) is not None
    assert requeue_stale(session, now, 900) == 0  # exactly at the limit: not older than it


def test_stale_job_at_attempt_limit_fails(session: Session) -> None:
    now = utcnow()
    _due_job(session, "x", now - timedelta(minutes=20), max_attempts=1)
    job = claim_next(session, "crashed", now - timedelta(minutes=20))
    assert job is not None
    assert requeue_stale(session, now, 900) == 1
    session.commit()
    session.expire_all()
    got = session.get(Job, job.id)
    assert got is not None
    assert (got.status, got.finished_at) == ("failed", now)
    assert got.error is not None and "stale" in got.error
    assert requeue_stale(session, now, 900) == 0


def test_requeue_stale_leaves_queued_and_done_jobs(session: Session) -> None:
    queued = enqueue(session, "x")
    session.commit()
    now = utcnow()
    _add_unit(session)
    assert requeue_stale(session, now + timedelta(days=1), 900) == 0
    session.expire_all()
    got = session.get(Job, queued.id)
    assert got is not None and got.status == "queued"


# --- review fixes ----------------------------------------------------------------------------


def test_fail_after_rolled_back_complete_does_not_steal_new_claim(
    file_factory: sessionmaker[Session],
) -> None:
    """complete() then a failed commit: the claim snapshot must survive for the fail() guard."""
    t0 = utcnow() - timedelta(hours=1)
    later = t0 + timedelta(hours=1)
    with file_factory() as a, file_factory() as b:
        _due_job(a, "x", t0)
        job = claim_next(a, "w-a", t0)
        assert job is not None
        job_id = job.id
        complete(a, job)
        a.rollback()  # as if the commit had failed
        requeue_stale(b, later, 900)
        b.commit()
        assert claim_next(b, "w-b", later) is not None
        with pytest.raises(ClaimLost):
            fail(a, job, "commit failed", later)
        a.rollback()
    with file_factory() as s:
        got = s.get(Job, job_id)
        assert got is not None and (got.status, got.locked_by) == ("running", "w-b")


def test_backoff_is_capped_at_high_attempt_counts(session: Session) -> None:
    now = utcnow()
    job = _due_job(session, "x", now, max_attempts=100)
    job.attempts = 44
    session.commit()
    claimed = claim_next(session, "w", now)
    assert claimed is not None and claimed.attempts == 45
    fail(session, claimed, "again", now)
    session.commit()
    assert claimed.status == "queued"
    assert claimed.run_after == now + timedelta(seconds=MAX_BACKOFF_S)


def test_complete_uses_given_time(session: Session) -> None:
    t = utcnow() - timedelta(minutes=5)
    _due_job(session, "x", t)
    job = claim_next(session, "w", t)
    assert job is not None
    complete(session, job, t + timedelta(seconds=7))
    session.commit()
    assert job.finished_at == t + timedelta(seconds=7)
