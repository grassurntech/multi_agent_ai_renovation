"""P3 re-check adversarial QA (backend): the worker (lazy transactions) and the web app (BEGIN
IMMEDIATE) writing the same SQLite file at the same time. Looks for ``database is locked`` errors
that the busy timeout should have absorbed (a lazy read-then-write upgrade fails at once with
SQLITE_BUSY_SNAPSHOT, it does not wait), lost updates, and jobs that never finish."""

import os
import threading
import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Job, Unit, User
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.notify.base import MemoryNotifier


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def engines(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], sessionmaker[Session]]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'stress.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng), make_session_factory(eng, lazy=True)  # web, worker
    eng.dispose()


def _ctx() -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=Settings(job_heartbeat_s=1),
        store=None,  # type: ignore[arg-type]
        ref=None,  # type: ignore[arg-type]
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 2),
    )


def test_worker_jobs_and_web_writes_interleave_without_lock_errors(
    engines: tuple[sessionmaker[Session], sessionmaker[Session]],
) -> None:
    web, wrk = engines
    saved = dict(worker.HANDLERS)
    try:

        @worker.register("rc_stress")
        def handler(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
            # Reads first (lazy: no lock), a pause like a model call, then reads and writes.
            n = s.scalar(select(func.count()).select_from(User))
            time.sleep(0.15)
            s.add(Unit(code=f"S-{job.id[:8]}-{n}", label="stress"))
            s.flush()
            time.sleep(0.05)

        with web() as s:
            for i in range(15):  # one unfinished job per unit and kind
                u = Unit(code=f"Y-{i}", label="y")
                s.add(u)
                s.flush()
                enqueue(s, "rc_stress", unit_id=u.id).run_after = utcnow()
            s.commit()

        errors: list[str] = []
        stop = threading.Event()

        def web_writer(k: int) -> None:
            i = 0
            while not stop.is_set():
                try:
                    with web() as s:
                        s.add(User(email=f"w{k}-{i}@example.com", display_name="w", roles=["pm"]))
                        s.commit()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"web {type(exc).__name__}: {str(exc)[:80]}")
                i += 1

        writers = [threading.Thread(target=web_writer, args=(k,)) for k in range(4)]
        for t in writers:
            t.start()
        ctx = _ctx()
        done = 0
        try:
            for _ in range(40):
                try:
                    ran = worker.run_once(wrk, ctx, "w1")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"worker {type(exc).__name__}: {str(exc)[:80]}")
                    continue
                done += ran
                with wrk() as s:
                    left = s.scalar(
                        select(func.count())
                        .select_from(Job)
                        .where(Job.status.in_(("queued", "running")))
                    )
                if not left:
                    break
        finally:
            stop.set()
            for t in writers:
                t.join(30)
        with wrk() as s:
            statuses = {j.status for j in s.scalars(select(Job))}
            errs = [j.error for j in s.scalars(select(Job)) if j.error]
        assert errors == [], errors[:5]
        assert statuses == {"done"}, (statuses, errs[:3])
        assert done >= 15
    finally:
        worker.HANDLERS.clear()
        worker.HANDLERS.update(saved)
