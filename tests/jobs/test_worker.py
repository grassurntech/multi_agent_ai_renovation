"""Worker: handler registry and discovery, run_once transactions, and the serve loop."""

import logging
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Job, Unit
from reno_agents.jobs import worker
from reno_agents.jobs.queue import claim_next, enqueue
from reno_agents.notify.base import MemoryNotifier

pytestmark = pytest.mark.usefixtures("clean_handlers")


@pytest.fixture
def ctx() -> worker.WorkerContext:
    # Task 3's Reference and Task 4's MediaStore aren't needed by the worker itself.
    return worker.WorkerContext(
        settings=Settings(),
        store=cast(Any, object()),
        ref=cast(Any, object()),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 11, 30),
    )


def _queue(
    factory: sessionmaker[Session], kind: str, due: timedelta = timedelta(hours=1), **kw: Any
) -> str:
    """Enqueue a job that has been due for ``due``; return its id."""
    with factory() as s:
        job = enqueue(s, kind, **kw)
        job.run_after = utcnow() - due
        s.commit()
        return job.id


def _job(factory: sessionmaker[Session], job_id: str) -> Job:
    with factory() as s:
        job = s.get(Job, job_id)
        assert job is not None
        return job


# --- registry ---------------------------------------------------------------------------------


def test_register_adds_handler() -> None:
    @worker.register("t_kind")
    def handle(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        pass

    assert worker.HANDLERS["t_kind"] is handle


def test_register_duplicate_kind_raises() -> None:
    @worker.register("t_dup")
    def first(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
        pass

    with pytest.raises(ValueError, match="t_dup"):

        @worker.register("t_dup")
        def second(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
            pass


@pytest.fixture
def fake_pkg(tmp_path: Path) -> Iterator[Path]:
    sys.path.insert(0, str(tmp_path))
    yield tmp_path
    sys.path.remove(str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("fake_services_pkg")]:
        del sys.modules[name]


def test_load_handlers_imports_every_service_module(fake_pkg: Path) -> None:
    pkg = fake_pkg / "fake_services_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for kind in ("t_alpha", "t_beta"):
        (pkg / f"{kind}.py").write_text(
            "from reno_agents.jobs.worker import register\n"
            f"@register({kind!r})\n"
            "def handle(s, job, ctx):\n"
            "    pass\n"
        )
    loaded = worker.load_handlers("fake_services_pkg")
    assert sorted(loaded) == ["fake_services_pkg.t_alpha", "fake_services_pkg.t_beta"]
    assert {"t_alpha", "t_beta"} <= set(worker.HANDLERS)
    assert worker.load_handlers("fake_services_pkg") == loaded  # idempotent: no duplicate error


def test_load_handlers_tolerates_missing_package() -> None:
    assert worker.load_handlers("reno_agents_no_such_services_pkg") == []


def test_load_handlers_does_not_hide_broken_imports(fake_pkg: Path) -> None:
    pkg = fake_pkg / "fake_services_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "broken.py").write_text("import reno_agents_missing_dependency_xyz\n")
    with pytest.raises(ModuleNotFoundError):
        worker.load_handlers("fake_services_pkg")


def test_importing_worker_registers_nothing_by_itself() -> None:
    # Discovery runs only in main() via load_handlers(), never at import time.
    code = "import reno_agents.jobs.worker as w; assert w.HANDLERS == {}, w.HANDLERS"
    subprocess.run([sys.executable, "-c", code], check=True)


# --- run_once ---------------------------------------------------------------------------------


def test_run_once_returns_false_when_idle(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    assert worker.run_once(file_factory, ctx, "w1") is False


def test_run_once_runs_handler_and_completes(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    seen: list[tuple[str, dict[str, Any], str]] = []

    @worker.register("t_ok")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        seen.append((job.kind, job.payload, job.status))
        s.add(Unit(code="U-W-1", label="made by handler"))

    job_id = _queue(file_factory, "t_ok", payload={"n": 1})
    assert worker.run_once(file_factory, ctx, "w1") is True
    assert seen == [("t_ok", {"n": 1}, "running")]
    job = _job(file_factory, job_id)
    assert (job.status, job.attempts, job.error) == ("done", 1, None)
    with file_factory() as s:
        assert s.scalar(select(Unit).where(Unit.code == "U-W-1")) is not None


def test_handler_exception_rolls_back_handler_writes(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    @worker.register("t_boom")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        s.add(Unit(code="U-W-2", label="must not persist"))
        s.flush()
        raise RuntimeError("handler exploded")

    t0 = utcnow()
    job_id = _queue(file_factory, "t_boom", max_attempts=3)
    assert worker.run_once(file_factory, ctx, "w1", now=lambda: t0) is True
    with file_factory() as s:
        assert s.scalar(select(Unit).where(Unit.code == "U-W-2")) is None
    job = _job(file_factory, job_id)
    assert (job.status, job.attempts) == ("queued", 1)
    assert job.error is not None and "RuntimeError" in job.error
    assert job.run_after == t0 + timedelta(seconds=60)


def test_unknown_kind_fails_without_retry(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    job_id = _queue(file_factory, "t_nobody_handles_this", max_attempts=3)
    assert worker.run_once(file_factory, ctx, "w1") is True
    job = _job(file_factory, job_id)
    assert (job.status, job.attempts) == ("failed", 1)
    assert job.error is not None and "t_nobody_handles_this" in job.error


def test_run_once_requeues_stale_job_before_claiming(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    ran: list[str] = []

    @worker.register("t_stale")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        ran.append(job.locked_by or "")

    now = utcnow()
    job_id = _queue(file_factory, "t_stale")
    with file_factory() as s:
        crashed = claim_next(s, "crashed", now - timedelta(minutes=20))
        assert crashed is not None and crashed.id == job_id
    assert worker.run_once(file_factory, ctx, "w2", now=lambda: now) is True
    assert ran == ["w2"]
    job = _job(file_factory, job_id)
    assert (job.status, job.attempts) == ("done", 2)


def test_run_once_uses_stale_after_setting(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    now = utcnow()
    job_id = _queue(file_factory, "t_x")
    with file_factory() as s:
        assert claim_next(s, "busy", now - timedelta(seconds=60)) is not None
    short = worker.WorkerContext(
        settings=Settings(job_stale_after_s=30),
        store=ctx.store,
        ref=ctx.ref,
        notifier=ctx.notifier,
        today=ctx.today,
    )
    assert worker.run_once(file_factory, ctx, "w2", now=lambda: now) is False  # 900 s default
    assert _job(file_factory, job_id).locked_by == "busy"
    assert worker.run_once(file_factory, short, "w2", now=lambda: now) is True  # requeued+claimed


def test_handler_that_loses_its_claim_does_not_commit(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    """If the job went stale and another worker took it, this worker's writes are dropped."""
    t0 = utcnow()

    @worker.register("t_slow")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        s.add(Unit(code="U-W-3", label="late write"))
        with file_factory() as other:  # meanwhile: another worker requeues and re-claims it
            from reno_agents.jobs.queue import requeue_stale

            requeue_stale(other, t0 + timedelta(hours=1), 900)
            other.commit()
            assert claim_next(other, "w-other", t0 + timedelta(hours=1)) is not None

    job_id = _queue(file_factory, "t_slow")
    assert worker.run_once(file_factory, ctx, "w1", now=lambda: t0) is True
    with file_factory() as s:
        assert s.scalar(select(Unit).where(Unit.code == "U-W-3")) is None
    job = _job(file_factory, job_id)
    assert (job.status, job.locked_by) == ("running", "w-other")


def test_run_once_never_logs_payload(
    file_factory: sessionmaker[Session],
    ctx: worker.WorkerContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    @worker.register("t_secret")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        raise ValueError(f"bad payload {job.payload['token']}")

    job_id = _queue(file_factory, "t_secret", payload={"token": "s3cr3t-payload-value"})
    worker.run_once(file_factory, ctx, "w1")
    assert job_id in caplog.text
    assert "t_secret" in caplog.text
    assert "s3cr3t-payload-value" not in caplog.text


# --- serve loop -------------------------------------------------------------------------------


def test_serve_runs_jobs_until_stopped(
    file_factory: sessionmaker[Session], ctx: worker.WorkerContext
) -> None:
    stop = threading.Event()
    ran: list[str] = []

    @worker.register("t_loop")
    def handle(s: Session, job: Job, c: worker.WorkerContext) -> None:
        ran.append(job.id)
        if len(ran) == 2:
            stop.set()

    ids = [_queue(file_factory, "t_loop"), _queue(file_factory, "t_loop")]
    worker.serve(file_factory, ctx, "w1", stop=stop, idle_sleep_s=0.01)
    assert sorted(ran) == sorted(ids)


def test_serve_sleeps_when_idle_and_survives_errors(
    file_factory: sessionmaker[Session],
    ctx: worker.WorkerContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = threading.Event()
    calls: list[int] = []

    def fake_run_once(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        if len(calls) == 3:
            stop.set()
        return False

    monkeypatch.setattr(worker, "run_once", fake_run_once)
    worker.serve(file_factory, ctx, "w1", stop=stop, idle_sleep_s=0.01)
    assert len(calls) == 3


def test_sqlite_worker_engine_waits_longer_for_the_write_lock(tmp_path: Path) -> None:
    eng = worker.make_worker_engine(f"sqlite:///{tmp_path / 'w.sqlite3'}")
    try:
        with eng.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30_000
    finally:
        eng.dispose()
