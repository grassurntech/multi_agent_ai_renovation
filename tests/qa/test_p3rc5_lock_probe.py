"""P3RC5: can the lifecycle lock-probe test still see a handler that holds SQLite's write lock
across a model call, now that its job polls are lazy? Each fault is injected by monkeypatch."""

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from p3rc_fcore_support import RcLlm, clean_env, make_settings, migrate
from test_p3rc_fcore_worker_runtime import Rig, drive_unit, rig  # noqa: F401  (fixture)

from reno_agents.config import Settings
from reno_agents.db.base import LAZY, SQLITE_BEGIN, acquire_write_lock
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.services import daily


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_env(monkeypatch)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = make_settings(tmp_path, job_heartbeat_s=1, job_stale_after_s=30)
    migrate(s)
    return s


def _inject(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    worker.load_handlers()
    if kind == "daily_run":
        # The handler's own daily lock commits first, so take the write lock after it.
        facts = daily._facts

        def held_facts(s: Any, *a: Any) -> Any:
            out = facts(s, *a)
            acquire_write_lock(s)
            return out

        monkeypatch.setattr(daily, "_facts", held_facts)
        return
    real = worker.HANDLERS[kind]

    def held(s: Any, job: Any, ctx: Any) -> None:
        acquire_write_lock(s)
        real(s, job, ctx)

    monkeypatch.setitem(worker.HANDLERS, kind, held)


@pytest.mark.parametrize("kind", ["assess_unit", "plan_unit", "qa_unit", "daily_run"])
def test_control_the_probe_sees_each_handler_that_holds_the_lock(
    rig: Callable[..., Rig],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    _inject(monkeypatch, kind)
    r = rig(delay=0.05, probe=True)
    errors: list[BaseException] = []
    uid = drive_unit(r, "LOCK-1", errors)
    assert errors == [] and uid is not None, errors
    with r.web() as s:
        job = enqueue(s, "daily_run")
        s.commit()
        job_id = job.id
    r.clock[0] = date(2026, 11, 20)
    assert r.wait_job(job_id).status == "done"
    assert isinstance(r.llm, RcLlm)
    assert r.llm.locked_during, f"a lock held by {kind} went unnoticed"


def test_control_the_real_worker_entry_point_uses_lazy_transactions(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lifecycle test builds its own lazy factory, so it can't see ``reno-worker`` losing
    ``lazy=True``. This pins the factory ``worker.main`` really serves with."""
    seen: list[str] = []

    def serve(factory: Any, *_a: Any, **_k: Any) -> None:
        seen.append(factory.kw["bind"].get_execution_options().get(SQLITE_BEGIN))

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "default_context", lambda: None)
    monkeypatch.setattr(worker, "serve", serve)
    monkeypatch.setattr(worker.signal, "signal", lambda *_a: None)
    worker.main()
    assert seen == [LAZY]
