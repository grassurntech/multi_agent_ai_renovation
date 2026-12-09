"""Phase 3 adversarial QA (backend): the job worker, heartbeat and daily scheduler.

Attacks: rogue job rows (unknown kind, hostile payloads), a handler that fails half-way, two
workers on one queue, a live handler vs a stale requeue, settings that make a live job look dead,
two schedulers on one tick, and DST edges. Everything runs on a temp SQLite file with a memory
notifier; no model is called (the daily summary's model step is replaced).
"""

import os
import threading
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import DailySummary, Job, Outbox, Unit, User
from reno_agents.jobs import worker
from reno_agents.jobs.queue import claim_next, enqueue, requeue_stale
from reno_agents.jobs.schedule import DAILY_KIND, maybe_enqueue_daily
from reno_agents.notify.base import MemoryNotifier
from reno_agents.services import daily as daily_svc

CANARY = "CANARY-7f3a"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'aback_worker.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)  # as reno-worker does
    eng.dispose()


@pytest.fixture
def handlers() -> Iterator[dict[str, Any]]:
    saved = dict(worker.HANDLERS)
    yield worker.HANDLERS
    worker.HANDLERS.clear()
    worker.HANDLERS.update(saved)


def _ctx(settings: Settings | None = None) -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=settings or Settings(),
        store=cast(Any, object()),
        ref=cast(Any, object()),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 2),
    )


def _job(factory: sessionmaker[Session], job_id: str) -> Job:
    with factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        return job


def _drain(
    factory: sessionmaker[Session], ctx: worker.WorkerContext, *, start: datetime, ticks: int = 30
) -> datetime:
    """Run ticks with a clock that jumps a day each time, so every backoff is over."""
    now = start
    for _ in range(ticks):
        now += timedelta(days=1)
        if not worker.run_once(factory, ctx, "w-test", now=lambda n=now: n):
            break
    return now


# --- rogue job rows -------------------------------------------------------------------------------


def test_unknown_kind_fails_at_once_without_retry(
    factory: sessionmaker[Session], handlers: dict[str, Any]
) -> None:
    with factory() as s:
        job = enqueue(s, f"__import__('os').system('{CANARY}')", payload={"x": CANARY})
        s.commit()
        job_id = job.id
    assert worker.run_once(factory, _ctx(), "w1")
    row = _job(factory, job_id)
    assert row.status == "failed" and row.attempts == 1
    assert not worker.run_once(factory, _ctx(), "w1")  # never claimed again


@pytest.mark.parametrize(
    "run_date",
    [
        12345,
        ["2026-12-02"],
        {"y": 2026},
        "2026-13-01",
        "../../etc/x",
        "2026-12-02T00:00",
        "2026-12-02\n",
        "x" * 1_000_000,
        "２０２６-１２-０２",
    ],
)
def test_hostile_daily_payload_fails_bounded_and_writes_nothing(
    factory: sessionmaker[Session], run_date: Any
) -> None:
    with factory() as s:
        job = enqueue(s, DAILY_KIND, payload={"run_date": run_date})
        s.commit()
        job_id = job.id
    _drain(factory, _ctx(), start=utcnow())
    row = _job(factory, job_id)
    assert row.status == "failed"
    assert row.attempts == row.max_attempts
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(DailySummary)) == 0
        assert s.scalar(select(func.count()).select_from(Outbox)) == 0
    assert len(row.error or "") <= 2000


def test_handler_failing_half_way_leaves_no_partial_write(
    factory: sessionmaker[Session], handlers: dict[str, Any]
) -> None:
    with factory() as s:
        unit = Unit(code="U-W-1", label="before")
        s.add(unit)
        s.flush()
        job = enqueue(s, "p3qa_half", unit_id=unit.id)
        s.commit()
        unit_id, job_id = unit.id, job.id

    @worker.register("p3qa_half")
    def half(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        u = s.get(Unit, job.unit_id)
        assert u is not None
        u.label = CANARY
        s.flush()
        raise RuntimeError("boom after a write")

    assert worker.run_once(factory, _ctx(), "w1")
    with factory() as s:
        u = s.get(Unit, unit_id)
        assert u is not None and u.label == "before"
    row = _job(factory, job_id)
    assert row.status == "queued" and row.attempts == 1 and row.locked_by is None


def test_two_workers_never_claim_one_job(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        enqueue(s, "p3qa_once")
        s.commit()
    barrier = threading.Barrier(4, timeout=3)
    claims: list[str | None] = []

    def claim(i: int) -> None:
        with factory() as s:
            barrier.wait()
            job = claim_next(s, f"w{i}", utcnow())
            claims.append(job.id if job else None)

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sum(c is not None for c in claims) == 1


# --- heartbeat vs stale requeue ---------------------------------------------------------------


def test_live_handler_is_not_requeued_and_its_heartbeat_thread_ends(
    factory: sessionmaker[Session], handlers: dict[str, Any]
) -> None:
    settings = Settings(job_stale_after_s=2, job_heartbeat_s=1)
    with factory() as s:
        job = enqueue(s, "p3qa_slow")
        s.commit()
        job_id = job.id
    requeued: list[int] = []

    @worker.register("p3qa_slow")
    def slow(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        time.sleep(3.2)

    def other_worker() -> None:
        time.sleep(2.6)
        with factory() as s:
            requeued.append(requeue_stale(s, utcnow(), settings.job_stale_after_s))
            s.commit()

    t = threading.Thread(target=other_worker)
    t.start()
    worker.run_once(factory, _ctx(settings), "w1")
    t.join(10)
    assert requeued == [0]
    assert _job(factory, job_id).status == "done"
    time.sleep(0.2)
    assert not [th for th in threading.enumerate() if th.name.startswith("heartbeat-")]


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-4: settings accept job_heartbeat_s >= job_stale_after_s, so a live job "
    "always looks stale and is re-run concurrently by another worker",
)
def test_settings_refuse_a_heartbeat_slower_than_the_stale_limit() -> None:
    with pytest.raises(ValidationError):
        Settings(job_heartbeat_s=900, job_stale_after_s=60)


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-4: with heartbeat >= stale limit a live handler is requeued and run twice",
)
def test_live_handler_runs_once_even_with_a_slow_heartbeat(
    factory: sessionmaker[Session], handlers: dict[str, Any]
) -> None:
    settings = Settings(job_stale_after_s=1, job_heartbeat_s=30)
    with factory() as s:
        enqueue(s, "p3qa_twice")
        s.commit()
    runs: list[str] = []

    @worker.register("p3qa_twice")
    def twice(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        runs.append(job.locked_by or "")
        time.sleep(2.5)

    def second_worker() -> None:
        time.sleep(1.6)
        worker.run_once(factory, _ctx(settings), "w2")

    t = threading.Thread(target=second_worker)
    t.start()
    worker.run_once(factory, _ctx(settings), "w1")
    t.join(15)
    assert len(runs) == 1, runs


# --- the daily schedule -----------------------------------------------------------------------


def _people(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add_all(
            [
                User(email="am@example.com", display_name="am", roles=["asset_manager"]),
                User(email="pm@example.com", display_name="pm", roles=["pm"]),
                User(email="admin@example.com", display_name="admin", roles=["admin"]),
            ]
        )
        s.commit()


def test_two_schedulers_on_one_tick_still_summarise_and_mail_once(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daily_svc, "_highlights", lambda facts, units, settings: (CANARY, []))
    _people(factory)
    settings = Settings(timezone="UTC", daily_run_hour=7)
    at = datetime(2026, 12, 2, 7, 0, 5, tzinfo=UTC)
    barrier = threading.Barrier(3, timeout=3)

    def schedule() -> None:
        with factory() as s:
            s.scalar(select(func.count()).select_from(Job))  # read first, like a real tick
            barrier.wait()
            maybe_enqueue_daily(s, now=at, settings=settings)
            s.commit()

    threads = [threading.Thread(target=schedule) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    with factory() as s:
        daily_jobs = s.scalar(select(func.count()).select_from(Job).where(Job.kind == DAILY_KIND))
    assert daily_jobs is not None and daily_jobs >= 1
    ctx = _ctx(settings)
    for _ in range(20):
        if not worker.run_once(factory, ctx, "w1"):
            break
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(DailySummary)) == 1
        rows = list(s.scalars(select(Outbox)))
    assert sorted(r.to[0] for r in rows) == ["admin@example.com"]  # admins only


def test_dst_fall_back_repeated_hour_runs_once(factory: sessionmaker[Session]) -> None:
    """2026-11-01 in New York: 01:00-02:00 happens twice. The run hour is 1."""
    settings = Settings(timezone="America/New_York", daily_run_hour=1)
    first = datetime(2026, 11, 1, 5, 0, 30, tzinfo=UTC)  # 01:00 EDT
    second = datetime(2026, 11, 1, 6, 0, 30, tzinfo=UTC)  # 01:00 EST, an hour later
    with factory() as s:
        job = maybe_enqueue_daily(s, now=first, settings=settings)
        assert job is not None and job.payload["run_date"] == "2026-11-01"
        s.add(DailySummary(run_date=date(2026, 11, 1), highlights="h", body="b"))
        job.status, job.finished_at = "done", first
        s.commit()
    with factory() as s:
        assert maybe_enqueue_daily(s, now=second, settings=settings) is None


@pytest.mark.parametrize(
    ("tz", "hour", "before", "after"),
    [
        # 2026-03-08 New York springs forward 02:00 -> 03:00: hour 2 never exists that day.
        (
            "America/New_York",
            2,
            datetime(2026, 3, 8, 6, 59, tzinfo=UTC),
            datetime(2026, 3, 8, 7, 0, tzinfo=UTC),
        ),
        # A zone 14 h ahead of UTC: the local date is already tomorrow's.
        (
            "Pacific/Kiritimati",
            7,
            datetime(2026, 12, 1, 16, 59, tzinfo=UTC),
            datetime(2026, 12, 1, 17, 0, tzinfo=UTC),
        ),
        # Last hour of the day.
        (
            "UTC",
            23,
            datetime(2026, 12, 2, 22, 59, tzinfo=UTC),
            datetime(2026, 12, 2, 23, 0, tzinfo=UTC),
        ),
    ],
)
def test_daily_run_is_never_skipped_on_odd_clock_days(
    factory: sessionmaker[Session], tz: str, hour: int, before: datetime, after: datetime
) -> None:
    settings = Settings(timezone=tz, daily_run_hour=hour)
    with factory() as s:
        assert maybe_enqueue_daily(s, now=before, settings=settings) is None
        job = maybe_enqueue_daily(s, now=after, settings=settings)
        assert job is not None
        s.commit()
    with factory() as s:
        assert maybe_enqueue_daily(s, now=after + timedelta(minutes=5), settings=settings) is None
