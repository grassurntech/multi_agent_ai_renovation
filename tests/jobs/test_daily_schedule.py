"""The worker's daily schedule: ``daily_run`` and ``sweep_media`` once per local day (TD-015)."""

import os
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import DailySummary, Job
from reno_agents.jobs import worker
from reno_agents.jobs.schedule import DAILY_RETRY_GAP_S, maybe_enqueue_daily
from reno_agents.notify.base import MemoryNotifier

NY = "America/New_York"  # UTC-5 in December


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


def _at(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def _jobs(s: Session, kind: str) -> list[Job]:
    return list(s.scalars(select(Job).where(Job.kind == kind).order_by(Job.created_at)))


def test_schedule_enqueues_after_local_hour_once(session: Session) -> None:
    settings = Settings(timezone=NY, daily_run_hour=7)

    # 11:59 UTC is 06:59 in New York: too early, even though it is past 07:00 UTC.
    assert maybe_enqueue_daily(session, now=_at(11, 59), settings=settings) is None
    assert _jobs(session, "daily_run") == [] and _jobs(session, "sweep_media") == []

    job = maybe_enqueue_daily(session, now=_at(12, 0), settings=settings)
    assert job is not None and job.kind == "daily_run" and job.unit_id is None
    assert job.payload == {"run_date": "2026-12-01"}

    # Later ticks the same local day add nothing while the job is unfinished...
    for t in (_at(12, 1), _at(18, 0)):
        assert maybe_enqueue_daily(session, now=t, settings=settings) is None
    # ...or once the day's summary exists (03:00 UTC on the 2nd is still the 1st in New York).
    job.status = "done"
    session.add(DailySummary(run_date=date(2026, 12, 1), highlights="h", body="b"))
    session.flush()
    assert maybe_enqueue_daily(session, now=_at(3, 0, day=2), settings=settings) is None

    assert len(_jobs(session, "daily_run")) == 1
    [sweep] = _jobs(session, "sweep_media")
    assert sweep.payload == {"run_date": "2026-12-01"}


def test_schedule_follows_the_configured_time_zone(session: Session) -> None:
    # The same instant is past 07:00 in UTC: the UTC company gets its run.
    job = maybe_enqueue_daily(session, now=_at(11, 59), settings=Settings(daily_run_hour=7))
    assert job is not None and job.payload == {"run_date": "2026-12-01"}


def test_schedule_reenqueues_when_refused_run_left_no_summary(session: Session) -> None:
    settings = Settings(timezone=NY)
    first = maybe_enqueue_daily(session, now=_at(12, 5), settings=settings)
    assert first is not None
    # The run was refused its lock (another holder) and marked done with no summary written.
    first.status, first.finished_at = "done", _at(12, 6)
    session.flush()

    # Not straight away: a refused lock is held for a while, so retrying every tick would spin.
    soon = _at(12, 6) + timedelta(seconds=DAILY_RETRY_GAP_S - 1)
    assert maybe_enqueue_daily(session, now=soon, settings=settings) is None

    later = _at(12, 6) + timedelta(seconds=DAILY_RETRY_GAP_S)
    second = maybe_enqueue_daily(session, now=later, settings=settings)
    assert second is not None and second.id != first.id
    assert second.payload == {"run_date": "2026-12-01"}
    assert len(_jobs(session, "sweep_media")) == 1  # still once that day


def test_schedule_reenqueues_after_a_failed_run(session: Session) -> None:
    settings = Settings()
    first = maybe_enqueue_daily(session, now=_at(8), settings=settings)
    assert first is not None
    first.status, first.finished_at = "failed", _at(8, 10)
    session.flush()
    later = _at(8, 10) + timedelta(seconds=DAILY_RETRY_GAP_S)
    assert maybe_enqueue_daily(session, now=later, settings=settings) is not None


def test_yesterdays_run_does_not_block_today(session: Session) -> None:
    settings = Settings()
    first = maybe_enqueue_daily(session, now=_at(8), settings=settings)
    assert first is not None
    first.status, first.finished_at = "done", _at(8, 1)
    session.add(DailySummary(run_date=date(2026, 12, 1), highlights="h", body="b"))
    session.flush()

    second = maybe_enqueue_daily(session, now=_at(7, day=2), settings=settings)
    assert second is not None and second.payload == {"run_date": "2026-12-02"}
    assert [j.payload["run_date"] for j in _jobs(session, "sweep_media")] == [
        "2026-12-01",
        "2026-12-02",
    ]


def test_schedule_never_commits(session: Session) -> None:
    maybe_enqueue_daily(session, now=_at(8), settings=Settings())
    session.rollback()
    assert _jobs(session, "daily_run") == []


# --- in the worker tick ---------------------------------------------------------------------------


def _ctx(settings: Settings, *, schedule: bool, notifier: Any = None) -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=settings,
        store=cast(Any, object()),
        ref=cast(Any, object()),
        notifier=notifier or MemoryNotifier(),
        today=lambda: date(2026, 12, 1),
        schedule=schedule,
    )


@pytest.mark.usefixtures("clean_handlers")
def test_worker_tick_schedules_then_sends_then_claims(
    file_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.notify.outbox import queue_message

    order: list[str] = []
    ran: list[str] = []

    def daily(s: Session, job: Job, c: worker.WorkerContext) -> None:
        ran.append(job.kind)
        queue_message(s, ["am@example.com"], "[Reno] Daily summary", "Body")

    worker.HANDLERS["daily_run"] = daily
    worker.HANDLERS["sweep_media"] = lambda s, job, c: ran.append(job.kind)
    real_schedule, real_send = worker.maybe_enqueue_daily, worker.send_outbox

    def schedule(*a: Any, **kw: Any) -> Any:
        order.append("schedule")
        return real_schedule(*a, **kw)

    def send(*a: Any, **kw: Any) -> int:
        order.append("outbox")
        return real_send(*a, **kw)

    monkeypatch.setattr(worker, "maybe_enqueue_daily", schedule)
    monkeypatch.setattr(worker, "send_outbox", send)
    notifier = MemoryNotifier()
    ctx = _ctx(Settings(daily_run_hour=0), schedule=True, notifier=notifier)
    now = datetime.now(UTC) + timedelta(minutes=1)

    assert worker.run_once(file_factory, ctx, "w1", now=lambda: now) is True
    assert order == ["schedule", "outbox"]
    assert worker.run_once(file_factory, ctx, "w1", now=lambda: now) is True
    assert sorted(ran) == ["daily_run", "sweep_media"]
    assert worker.run_once(file_factory, ctx, "w1", now=lambda: now) is False
    # The summary queued by the handler went out on a later tick, after its commit.
    assert [m.to for m in notifier.sent] == [("am@example.com",)]


@pytest.mark.usefixtures("clean_handlers")
def test_worker_without_schedule_flag_enqueues_nothing(
    file_factory: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC) + timedelta(minutes=1)
    ctx = _ctx(Settings(daily_run_hour=0), schedule=False)
    assert worker.run_once(file_factory, ctx, "w1", now=lambda: now) is False
    with file_factory() as s:
        assert s.scalars(select(Job)).all() == []


@pytest.mark.usefixtures("clean_handlers")
def test_schedule_or_outbox_errors_do_not_stop_the_claim(
    file_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.jobs.queue import enqueue

    ran: list[str] = []
    worker.HANDLERS["t_ok"] = lambda s, job, c: ran.append(job.id)

    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(worker, "maybe_enqueue_daily", boom)
    monkeypatch.setattr(worker, "send_outbox", boom)
    with file_factory() as s:
        job = enqueue(s, "t_ok")
        s.commit()
        job_id = job.id
    now = datetime.now(UTC) + timedelta(seconds=1)
    assert worker.run_once(file_factory, _ctx(Settings(), schedule=True), "w1", now=lambda: now)
    assert ran == [job_id]


def test_failed_runs_are_retried_a_few_times_not_all_day(session: Session) -> None:
    from reno_agents.jobs.schedule import MAX_FAILED_DAILY_RUNS

    settings = Settings()
    now = _at(8)
    for _ in range(MAX_FAILED_DAILY_RUNS):
        job = maybe_enqueue_daily(session, now=now, settings=settings)
        assert job is not None
        job.status, job.finished_at = "failed", now
        session.flush()
        now += timedelta(seconds=DAILY_RETRY_GAP_S)
    assert maybe_enqueue_daily(session, now=now, settings=settings) is None
    assert maybe_enqueue_daily(session, now=_at(20), settings=settings) is None
    # The next local day starts afresh.
    assert maybe_enqueue_daily(session, now=_at(8, day=2), settings=settings) is not None
