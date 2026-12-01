"""Job heartbeat (TD-006): a live slow handler keeps its claim; a dead worker's job is requeued."""

import time
from datetime import date, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Job
from reno_agents.jobs import worker
from reno_agents.jobs.heartbeat import heartbeat
from reno_agents.jobs.queue import claim_next, enqueue, requeue_stale
from reno_agents.notify.base import MemoryNotifier


def _claimed(factory: sessionmaker[Session], at: datetime, worker_id: str = "w1") -> Job:
    with factory() as s:
        job = enqueue(s, "t_slow")
        job.run_after = at
        s.commit()
        claimed = claim_next(s, worker_id, at)
        assert claimed is not None
        s.expunge(claimed)
        return claimed


def _get(factory: sessionmaker[Session], job_id: str) -> Job:
    with factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        s.expunge(job)
        return job


def _wait_for_beat(factory: sessionmaker[Session], job_id: str, timeout_s: float = 5.0) -> datetime:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        beat = _get(factory, job_id).heartbeat_at
        if beat is not None:
            return beat
        time.sleep(0.02)
    raise AssertionError("no heartbeat was written")


def test_live_slow_handler_not_requeued_while_heartbeating(
    file_factory: sessionmaker[Session],
) -> None:
    # Claimed 20 minutes ago: past the 900 s stale limit on locked_at alone.
    job = _claimed(file_factory, utcnow() - timedelta(minutes=20))

    with heartbeat(file_factory, job.id, 0.05):
        _wait_for_beat(file_factory, job.id)
        with file_factory() as other:  # another worker's requeue sweep
            assert requeue_stale(other, utcnow(), 900) == 0
            other.commit()
    after = _get(file_factory, job.id)
    assert (after.status, after.locked_by) == ("running", "w1")


@pytest.mark.usefixtures("clean_handlers")
def test_run_once_heartbeats_the_handler(file_factory: sessionmaker[Session]) -> None:
    beats: list[datetime] = []

    @worker.register("t_beat")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        beats.append(_wait_for_beat(file_factory, job.id))

    ctx = worker.WorkerContext(
        settings=Settings(job_heartbeat_s=1),
        store=cast(Any, object()),
        ref=cast(Any, object()),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 1),
    )
    with file_factory() as s:
        job = enqueue(s, "t_beat")
        job.run_after = utcnow() - timedelta(seconds=1)
        s.commit()
        job_id = job.id
    assert worker.run_once(file_factory, ctx, "w1") is True
    assert len(beats) == 1
    assert _get(file_factory, job_id).status == "done"


def test_dead_worker_requeued_after_heartbeat_stops(file_factory: sessionmaker[Session]) -> None:
    t0 = utcnow() - timedelta(hours=2)
    job = _claimed(file_factory, t0)
    with heartbeat(file_factory, job.id, 0.05):
        beat = _wait_for_beat(file_factory, job.id)
    # The worker died: no more beats once the context is gone.
    time.sleep(0.15)
    assert _get(file_factory, job.id).heartbeat_at == beat

    with file_factory() as s:
        # Within the stale limit of the last beat: left alone.
        assert requeue_stale(s, beat + timedelta(seconds=899), 900) == 0
        # Past it: requeued for another worker.
        assert requeue_stale(s, beat + timedelta(seconds=901), 900) == 1
        s.commit()
    after = _get(file_factory, job.id)
    assert (after.status, after.locked_by) == ("queued", None)


def test_heartbeat_stops_once_the_claim_is_lost(file_factory: sessionmaker[Session]) -> None:
    """An old worker's thread must not keep alive a claim another worker now holds."""
    job = _claimed(file_factory, utcnow() - timedelta(minutes=1))
    with file_factory() as s:
        s.execute(update(Job).where(Job.id == job.id).values(attempts=2, locked_by="w2"))
        s.commit()
    with heartbeat(file_factory, job.id, 0.02, attempts=job.attempts, locked_by="w1"):
        time.sleep(0.2)
    assert _get(file_factory, job.id).heartbeat_at is None


def test_a_new_claim_clears_the_previous_heartbeat(file_factory: sessionmaker[Session]) -> None:
    job = _claimed(file_factory, utcnow() - timedelta(hours=1))
    with file_factory() as s:
        s.execute(update(Job).where(Job.id == job.id).values(heartbeat_at=utcnow()))
        assert requeue_stale(s, utcnow() + timedelta(hours=1), 900) == 1
        s.commit()
        again = claim_next(s, "w2", utcnow() + timedelta(hours=1))
        assert again is not None and again.heartbeat_at is None


def test_heartbeat_survives_database_errors(file_factory: sessionmaker[Session]) -> None:
    job = _claimed(file_factory, utcnow())
    calls: list[int] = []

    def broken() -> Session:
        calls.append(1)
        raise RuntimeError("database is locked")

    with heartbeat(cast(Any, broken), job.id, 0.02, attempts=job.attempts, locked_by="w1"):
        time.sleep(0.15)
    assert len(calls) >= 2  # it kept trying, and the block itself was unaffected


def test_heartbeat_stops_after_its_runtime_cap(file_factory: sessionmaker[Session]) -> None:
    """A handler hung on a call with no timeout must stop looking alive, to be requeued."""
    job = _claimed(file_factory, utcnow())
    with heartbeat(file_factory, job.id, 0.02, max_s=1.0):
        _wait_for_beat(file_factory, job.id)
        time.sleep(1.5)  # past the cap, even on a slow runner
        last = _get(file_factory, job.id).heartbeat_at
        time.sleep(0.3)
        assert _get(file_factory, job.id).heartbeat_at == last


@pytest.mark.usefixtures("clean_handlers")
def test_a_handler_holding_the_write_lock_still_finishes_while_beats_fire(
    file_factory: sessionmaker[Session],
) -> None:
    from reno_agents.db.models import Unit

    @worker.register("t_writer")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        s.add(Unit(code="U-HB-1", label="holds the SQLite write lock"))
        s.flush()
        time.sleep(1.5)  # a beat fires (every 1 s) while this transaction is open

    ctx = worker.WorkerContext(
        settings=Settings(job_heartbeat_s=1),
        store=cast(Any, object()),
        ref=cast(Any, object()),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 1),
    )
    with file_factory() as s:
        job = enqueue(s, "t_writer")
        job.run_after = utcnow() - timedelta(seconds=1)
        s.commit()
        job_id = job.id
    assert worker.run_once(file_factory, ctx, "w1") is True
    assert _get(file_factory, job_id).status == "done"
