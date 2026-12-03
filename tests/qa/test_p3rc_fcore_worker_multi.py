# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3 re-check, core: two worker processes (two engines, two threads) on one migrated SQLite file.

Every job runs once; a live slow job (heartbeat beating) is not stolen; a dead worker's job is
re-run exactly once more; the failure path (a handler error) retries with backoff and a limit
refusal does not; the outbox step of two workers sends each row once.
"""

import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from p3rc_fcore_support import clean_env, make_settings, migrate
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import make_engine, make_session_factory, utcnow
from reno_agents.db.models import Job, Outbox
from reno_agents.domain.errors import RunTooLarge
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.notify.base import MemoryNotifier

RUNS: list[tuple[str, str]] = []
RUNS_LOCK = threading.Lock()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clean_env(monkeypatch)
    saved = dict(worker.HANDLERS)
    RUNS.clear()

    @worker.register("rc_quick")
    def quick(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        with RUNS_LOCK:
            RUNS.append((job.id, "quick"))
        time.sleep(0.05)

    @worker.register("rc_slow")
    def slow(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        with RUNS_LOCK:
            RUNS.append((job.id, "slow"))
        time.sleep(float(job.payload.get("secs", 5)))  # reads only: no write lock held

    @worker.register("rc_limit")
    def limit(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        with RUNS_LOCK:
            RUNS.append((job.id, "limit"))
        raise RunTooLarge("over the limit")

    @worker.register("rc_boom")
    def boom(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        with RUNS_LOCK:
            RUNS.append((job.id, "boom"))
        raise RuntimeError("provider down")

    yield
    worker.HANDLERS.clear()
    worker.HANDLERS.update(saved)


class Pair:
    def __init__(self, settings: Settings, n: int = 2) -> None:
        self.settings = settings
        self.engines = [worker.make_worker_engine(settings.database_url) for _ in range(n)]
        self.factories: list[sessionmaker[Session]] = [
            make_session_factory(e, lazy=True) for e in self.engines
        ]
        self.web = make_session_factory(make_engine(settings.database_url))
        self.stop = threading.Event()
        self.errors: list[BaseException] = []
        self.threads = []
        for i, f in enumerate(self.factories):
            ctx = worker.WorkerContext(
                settings=settings, store=None, ref=None,  # type: ignore[arg-type]
                notifier=MemoryNotifier(), today=lambda: utcnow().date(),
            )  # fmt: skip
            self.threads.append(threading.Thread(target=self._run, args=(f, ctx, f"w{i}")))

    def _run(self, f: sessionmaker[Session], ctx: worker.WorkerContext, wid: str) -> None:
        try:
            worker.serve(f, ctx, wid, stop=self.stop, idle_sleep_s=0.05)
        except BaseException as exc:  # noqa: BLE001
            self.errors.append(exc)

    def start(self) -> None:
        for t in self.threads:
            t.start()

    def close(self) -> None:
        self.stop.set()
        for t in self.threads:
            t.join(30)
        for e in self.engines:
            e.dispose()

    def wait(self, ids: list[str], timeout: float = 60) -> list[Job]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self.web() as s:
                jobs = [s.get(Job, i) for i in ids]
                if all(j is not None and j.status in ("done", "failed") for j in jobs):
                    for j in jobs:
                        s.expunge(j)  # type: ignore[arg-type]
                    return jobs  # type: ignore[return-value]
            time.sleep(0.05)
        raise AssertionError("jobs did not finish")


@pytest.fixture
def pair(tmp_path: Path) -> Iterator[Any]:
    made: list[Pair] = []

    def build(**kw: Any) -> Pair:
        settings = make_settings(tmp_path, **kw)
        migrate(settings)
        p = Pair(settings)
        made.append(p)
        return p

    yield build
    for p in made:
        p.close()


def test_every_job_runs_exactly_once_across_two_workers(pair: Any) -> None:
    p: Pair = pair(job_heartbeat_s=1, job_stale_after_s=30)
    with p.web() as s:
        ids = [enqueue(s, "rc_quick", payload={"n": n}).id for n in range(30)]
        s.commit()
    p.start()
    jobs = p.wait(ids)
    assert p.errors == []
    assert all(j.status == "done" and j.attempts == 1 for j in jobs)
    assert sorted(i for i, _ in RUNS) == sorted(ids)


def test_a_live_slow_job_is_not_stolen_while_its_heartbeat_beats(pair: Any) -> None:
    p: Pair = pair(job_heartbeat_s=1, job_stale_after_s=3)
    with p.web() as s:
        job = enqueue(s, "rc_slow", payload={"secs": 7})
        s.commit()
        job_id = job.id
    p.start()
    [done] = p.wait([job_id])
    assert done.status == "done" and done.attempts == 1, (done.status, done.attempts, done.error)
    assert [i for i, _ in RUNS] == [job_id]


def test_a_dead_workers_job_is_taken_over_once(pair: Any) -> None:
    p: Pair = pair(job_heartbeat_s=1, job_stale_after_s=3)
    old = utcnow() - timedelta(seconds=600)
    with p.web() as s:
        job = enqueue(s, "rc_quick")
        s.commit()
        job_id = job.id
    with p.web() as s:  # as if worker "dead" claimed it long ago and never beat again
        s.execute(
            update(Job).where(Job.id == job_id).values(
                status="running", locked_by="dead:1", locked_at=old, heartbeat_at=old, attempts=1
            )
        )  # fmt: skip
        s.commit()
    p.start()
    [done] = p.wait([job_id])
    assert done.status == "done" and done.attempts == 2
    assert [i for i, _ in RUNS] == [job_id]


def test_a_limit_refusal_fails_without_retry_and_an_ordinary_error_is_retried(pair: Any) -> None:
    p: Pair = pair(job_heartbeat_s=1, job_stale_after_s=30)
    with p.web() as s:
        lim = enqueue(s, "rc_limit").id
        bad = enqueue(s, "rc_boom").id
        s.commit()
    p.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with p.web() as s:
            a, b = s.get(Job, lim), s.get(Job, bad)
            assert a is not None and b is not None
            if a.status == "failed" and b.attempts >= 1 and b.status == "queued":
                break
        time.sleep(0.05)
    with p.web() as s:
        a, b = s.get(Job, lim), s.get(Job, bad)
        assert a is not None and b is not None
        assert (a.status, a.attempts) == ("failed", 1)
        assert "over the limit" in (a.error or "")
        assert (b.status, b.attempts) == ("queued", 1)  # waits out its backoff
        assert b.run_after > utcnow()
    assert [k for _, k in RUNS].count("limit") == 1 and [k for _, k in RUNS].count("boom") == 1


def test_two_workers_send_each_outbox_row_once(pair: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    p: Pair = pair(job_heartbeat_s=1, job_stale_after_s=30)
    sent = MemoryNotifier()
    with p.web() as s:
        for i in range(20):
            s.add(Outbox(to=[f"u{i}@example.com"], subject="s", body="b"))
        s.commit()
    for t in p.threads:
        pass
    # both workers share one notifier object so every send is visible
    p.threads = []
    for i, f in enumerate(p.factories):
        ctx = worker.WorkerContext(
            settings=p.settings, store=None, ref=None, notifier=sent,  # type: ignore[arg-type]
            today=lambda: utcnow().date(),
        )  # fmt: skip
        p.threads.append(threading.Thread(target=p._run, args=(f, ctx, f"o{i}")))
    p.start()
    end = time.monotonic() + 30
    while time.monotonic() < end and len(sent.sent) < 20:
        time.sleep(0.05)
    time.sleep(0.5)
    assert sorted(m.to[0] for m in sent.sent) == sorted(f"u{i}@example.com" for i in range(20))
    with p.web() as s:
        assert {r.status for r in s.scalars(select(Outbox))} == {"sent"}
