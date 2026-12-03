"""P3 functional QA (core): scheduler, outbox, heartbeat and worker tick (Task 5).

Real queue, outbox and worker on a file SQLite database (separate connections), fake notifiers.
"""

import os
import smtplib
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import DailySummary, Job, Outbox
from reno_agents.jobs import worker
from reno_agents.jobs.queue import claim_next, enqueue, requeue_stale
from reno_agents.jobs.schedule import maybe_enqueue_daily
from reno_agents.notify.base import MemoryNotifier
from reno_agents.notify.outbox import backoff, queue_message, send_outbox
from reno_agents.timeutil import local_now, local_today


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'q.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


@pytest.fixture
def clean_handlers() -> Iterator[None]:
    saved = dict(worker.HANDLERS)
    yield
    worker.HANDLERS.clear()
    worker.HANDLERS.update(saved)


def _daily(s: Session) -> list[Job]:
    return list(s.scalars(select(Job).where(Job.kind == "daily_run").order_by(Job.created_at)))


# --- timeutil and the schedule across time zones, midnight and DST --------------------------------


def test_local_today_east_of_utc_is_already_tomorrow() -> None:
    s = Settings(timezone="Pacific/Auckland")  # UTC+13 in December
    assert local_today(s, now=datetime(2026, 12, 1, 11, 30, tzinfo=UTC)) == date(2026, 12, 2)
    with pytest.raises(ValueError, match="naive"):
        local_now(s, now=datetime(2026, 12, 1, 11, 30))


def test_schedule_uses_local_date_east_of_utc(session: Session) -> None:
    s = Settings(timezone="Pacific/Auckland", daily_run_hour=7)
    # 18:00 UTC on the 1st is 07:00 on the 2nd in Auckland.
    assert (
        maybe_enqueue_daily(session, now=datetime(2026, 12, 1, 17, 59, tzinfo=UTC), settings=s)
        is None
    )
    job = maybe_enqueue_daily(session, now=datetime(2026, 12, 1, 18, 0, tzinfo=UTC), settings=s)
    assert job is not None and job.payload == {"run_date": "2026-12-02"}


def test_schedule_hour_zero_runs_just_after_local_midnight(session: Session) -> None:
    s = Settings(timezone="America/Los_Angeles", daily_run_hour=0)
    # 08:00 UTC on the 2nd is 00:00 on the 2nd in Los Angeles (UTC-8).
    job = maybe_enqueue_daily(session, now=datetime(2026, 12, 2, 8, 0, tzinfo=UTC), settings=s)
    assert job is not None and job.payload == {"run_date": "2026-12-02"}
    # 07:59 UTC on the 2nd is still the 1st locally: that day's run, not a second one today.
    job.status, job.finished_at = "done", datetime(2026, 12, 2, 8, 1, tzinfo=UTC)
    session.add(DailySummary(run_date=date(2026, 12, 2), highlights="h", body="b"))
    session.flush()
    assert (
        maybe_enqueue_daily(session, now=datetime(2026, 12, 2, 23, 0, tzinfo=UTC), settings=s)
        is None
    )


def test_schedule_on_spring_forward_day_when_the_hour_does_not_exist(session: Session) -> None:
    # 2027-03-14 in New York: 02:00 local never happens (01:59 EST -> 03:00 EDT).
    s = Settings(timezone="America/New_York", daily_run_hour=2)
    assert (
        maybe_enqueue_daily(session, now=datetime(2027, 3, 14, 6, 59, tzinfo=UTC), settings=s)
        is None
    )
    job = maybe_enqueue_daily(session, now=datetime(2027, 3, 14, 7, 0, tzinfo=UTC), settings=s)
    assert job is not None and job.payload == {"run_date": "2027-03-14"}


def test_schedule_on_fall_back_day_runs_once(session: Session) -> None:
    # 2026-11-01 in New York: 01:00-02:00 local happens twice.
    s = Settings(timezone="America/New_York", daily_run_hour=1)
    first = maybe_enqueue_daily(session, now=datetime(2026, 11, 1, 5, 0, tzinfo=UTC), settings=s)
    assert first is not None
    assert (
        maybe_enqueue_daily(session, now=datetime(2026, 11, 1, 6, 0, tzinfo=UTC), settings=s)
        is None
    )
    assert len(_daily(session)) == 1


# --- settings guard rails -------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-3: Settings accepts RENO_JOB_HEARTBEAT_S >= RENO_JOB_STALE_AFTER_S, so a "
    "live handler's beats come too late and another worker re-runs it (TD-006 undone by config)",
)
def test_heartbeat_interval_must_be_shorter_than_the_stale_limit() -> None:
    with pytest.raises(ValidationError):
        Settings(job_heartbeat_s=900, job_stale_after_s=900)


def test_with_heartbeat_equal_to_stale_limit_a_live_job_is_requeued(
    factory: sessionmaker[Session],
) -> None:
    """Shows the consequence pinned above: no beat has landed when the job turns stale."""
    stale_s = 900
    claimed_at = utcnow() - timedelta(seconds=stale_s + 1)
    with factory() as s:
        queued = enqueue(s, "t_slow")
        queued.run_after = claimed_at
        s.commit()
        job = claim_next(s, "w1", claimed_at)
        assert job is not None
        # A beat every 900 s: none has fired yet, 901 s into the run.
        assert requeue_stale(s, utcnow(), stale_s) == 1
        s.commit()


# --- outbox ---------------------------------------------------------------------------------


def test_backoff_sequence_and_cap() -> None:
    assert [backoff(n).total_seconds() for n in range(0, 9)] == [
        60, 60, 120, 240, 480, 960, 1920, 3600, 3600,
    ]  # fmt: skip
    assert backoff(10**6).total_seconds() == 3600


def test_queue_in_a_rolled_back_transaction_writes_nothing_and_a_retry_writes_once(
    factory: sessionmaker[Session],
) -> None:
    with factory() as s:
        queue_message(s, ["pm@example.com", "PM@example.com"], "s", "b", dedupe_key="k")
        queue_message(s, ["pm@example.com"], "s", "b", dedupe_key="k")  # same transaction
        assert len(s.scalars(select(Outbox)).all()) == 1
        s.rollback()
    with factory() as s:
        assert s.scalars(select(Outbox)).all() == []
        assert len(queue_message(s, ["pm@example.com"], "s", "b", dedupe_key="k")) == 1
        s.commit()
    with factory() as s:
        assert queue_message(s, ["Pm@Example.com"], "s2", "b2", dedupe_key="k") == []
        s.commit()
        assert len(s.scalars(select(Outbox)).all()) == 1


def test_queue_with_no_recipients_writes_nothing(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        assert queue_message(s, [], "s", "b", dedupe_key="k") == []
        assert queue_message(s, (), "s", "b") == []


def test_send_outbox_with_a_not_yet_due_row_sends_nothing(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        [row] = queue_message(s, ["pm@example.com"], "s", "b")
        row.next_attempt_at = utcnow() + timedelta(minutes=5)
        s.commit()
    notifier = MemoryNotifier()
    assert send_outbox(factory, notifier, now=utcnow(), settings=Settings()) == 0
    assert notifier.sent == []


class _FlakyNotifier:
    """Fails the first ``fail`` sends with a transport error, then delivers."""

    def __init__(self, fail: int) -> None:
        self.fail = fail
        self.sent: list[tuple[tuple[str, ...], str]] = []

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        if self.fail > 0:
            self.fail -= 1
            raise smtplib.SMTPServerDisconnected("gone")
        self.sent.append((tuple(to), subject))


def test_worker_ticks_deliver_once_after_an_outage(
    factory: sessionmaker[Session], clean_handlers: None
) -> None:
    with factory() as s:
        queue_message(s, ["a@example.com", "b@example.com"], "[Reno] x", "b", dedupe_key="m")
        s.commit()
    notifier = _FlakyNotifier(fail=2)
    ctx = worker.WorkerContext(
        settings=Settings(),
        store=cast(Any, object()),
        ref=cast(Any, object()),
        notifier=notifier,
        today=lambda: date(2026, 12, 1),
    )
    t = utcnow()
    for minute in range(0, 6 * 60, 1):  # six hours of ticks, one a minute
        worker.run_once(factory, ctx, "w1", now=lambda m=minute: t + timedelta(minutes=m))
    assert sorted(notifier.sent) == [
        (("a@example.com",), "[Reno] x"),
        (("b@example.com",), "[Reno] x"),
    ]
    with factory() as s:
        rows = s.scalars(select(Outbox)).all()
        assert {r.status for r in rows} == {"sent"}
