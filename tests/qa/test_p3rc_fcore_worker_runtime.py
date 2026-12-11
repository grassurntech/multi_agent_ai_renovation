"""P3 re-check, core: the worker running whole unit lifecycles on a migrated SQLite file while
"web" threads write to the same file through their own engine (separate connections, as separate
processes would have).

Looks for: ``database is locked``, jobs that fail or run twice, a heartbeat that stops during a
slow model call, a web write that waits for a whole job, lost updates.
"""

import threading
import time
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import pytest
from p3rc_fcore_support import (
    TODAY,
    RcLlm,
    clean_env,
    install_llm,
    make_settings,
    migrate,
    tint,
)
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import lazy_session, make_engine, make_session_factory
from reno_agents.db.models import (
    Baseline,
    Job,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Stage
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.services.coordination import (
    mark_work_complete,
    record_cost,
    set_task_status,
    sign_po,
)
from reno_agents.services.planning import ScopeSelection, submit_scope
from reno_agents.services.qa_review import decide_qa
from reno_agents.services.units import create_unit

ROOMS = ["Kitchen", "Bath 1", "Living", "Entry", "Bedroom 1"]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_env(monkeypatch)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = make_settings(tmp_path, job_heartbeat_s=1, job_stale_after_s=30)
    migrate(s)
    return s


class Rig:
    """A worker thread (lazy factory, its own engine) and a web-style factory (immediate, its
    own engine) on one migrated file database."""

    def __init__(self, settings: Settings, llm: RcLlm) -> None:
        self.settings = settings
        self.llm = llm
        self.web_engine: Engine = make_engine(settings.database_url)
        self.worker_engine: Engine = worker.make_worker_engine(settings.database_url)
        self.web: sessionmaker[Session] = make_session_factory(self.web_engine)
        self.wfactory: sessionmaker[Session] = make_session_factory(self.worker_engine, lazy=True)
        self.store = LocalMediaStore(settings.media_root)
        self.notifier = MemoryNotifier()
        self.clock = [TODAY]
        self.ref = load_reference(settings)
        self.ctx = worker.WorkerContext(
            settings=settings,
            store=self.store,
            ref=self.ref,
            notifier=self.notifier,
            today=lambda: self.clock[0],
        )
        self.stop = threading.Event()
        self.errors: list[BaseException] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        try:
            worker.serve(self.wfactory, self.ctx, "rc-worker", stop=self.stop, idle_sleep_s=0.05)
        except BaseException as exc:  # noqa: BLE001
            self.errors.append(exc)

    def start(self) -> None:
        worker.load_handlers()
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.thread.join(30)
        self.web_engine.dispose()
        self.worker_engine.dispose()

    def wait_job(self, job_id: str, timeout: float = 90) -> Job:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            # Polled the way a GET page reads (lazy). A default session would take the write lock
            # itself, and the lock probe in ``RcLlm`` would then blame the worker for it.
            with lazy_session(self.web) as s:
                job = s.get(Job, job_id)
                assert job is not None
                if job.status in ("done", "failed"):
                    s.expunge(job)
                    return job
            time.sleep(0.05)
        raise AssertionError(f"job {job_id} did not finish")


@pytest.fixture
def rig(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Rig]]:
    made: list[Rig] = []

    def build(delay: float = 0.0, probe: bool = False) -> Rig:
        llm = RcLlm(
            delay=delay,
            db_path=str(settings.database_url.removeprefix("sqlite:///")) if probe else "",
        )
        install_llm(monkeypatch, llm)
        r = Rig(settings, llm)
        made.append(r)
        r.start()
        return r

    yield build
    for r in made:
        r.close()


def _users(r: Rig, tag: str) -> dict[str, str]:
    with r.web() as s:
        out = {}
        for role in ("pm", "asset_manager", "qa_reviewer", "field_inspector"):
            u = User(email=f"{role}-{tag}@example.com", display_name=role, roles=[role])
            s.add(u)
            s.flush()
            out[role] = u.id
        s.commit()
        return out


def drive_unit(r: Rig, code: str, errors: list[BaseException]) -> str | None:
    """One unit from draft to ready_to_lease, the way the web routes would drive it."""
    try:
        people = _users(r, code.lower())
        with r.web() as s:
            unit = create_unit(s, code=code, label=code, pm_user_id=people["pm"])
            unit.qa_user_id = people["qa_reviewer"]
            unit_id = unit.id
            s.commit()
        with r.web() as s:
            res = ingest_many(
                s,
                r.store,
                unit_id=unit_id,
                files=[(f"{n}.jpg", tint(i + hash(code) % 50 * 10), room)
                       for i, (n, room) in enumerate(zip(range(5), ROOMS, strict=True))],
                phase="before",
                uploader_id=people["field_inspector"],
                settings=r.settings,
            )  # fmt: skip
            assert not res.rejected, res.rejected
            s.commit()
        for kind in ("assess_unit", "plan_unit"):
            with r.web() as s:
                job = enqueue(s, kind, unit_id=unit_id, payload={"actor_id": people["pm"]})
                s.commit()
                job_id = job.id
            done = r.wait_job(job_id)
            assert done.status == "done", (kind, done.error)
            assert done.attempts == 1, (kind, done.attempts)
        with r.web() as s:
            lines = list(s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id)))
            stage = submit_scope(
                s,
                unit_id,
                ScopeSelection(
                    included_line_ids=frozenset(ln.id for ln in lines), swaps={}, estimates={}
                ),
                actor_id=people["pm"],
                settings=r.settings,
                ref=r.ref,
                today=TODAY,
            )
            s.commit()
            assert stage == Stage.APPROVED, stage
        with r.web() as s:
            pos = list(s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit_id)))
            for po in pos:
                sign_po(s, po.id, pm_id=people["pm"], expected_delivery=None)
            s.get(Unit, unit_id).ready_by = date(
                2027, 6, 30
            )  # work can't be marked complete without it
            s.commit()
        with r.web() as s:
            finish = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id)).one()
            finish_on: date = finish.planned_finish
            for task in s.scalars(select(Task).where(Task.unit_id == unit_id)):
                set_task_status(s, task.id, "done", actor_id=people["pm"], today=finish_on)
            for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id)):
                record_cost(
                    s, ln.id, kind="materials", amount=ln.total,
                    invoice_ref=f"INV-{ln.id[:8]}", actor_id=people["pm"],
                )  # fmt: skip
            s.commit()
        with r.web() as s:
            res = ingest_many(
                s,
                r.store,
                unit_id=unit_id,
                files=[(f"a{n}.jpg", tint(100 + n + hash(code) % 50 * 10), room)
                       for n, room in enumerate(ROOMS)],
                phase="after",
                uploader_id=people["pm"],
                settings=r.settings,
            )  # fmt: skip
            assert not res.rejected, res.rejected
            s.commit()
        with r.web() as s:
            mark_work_complete(s, unit_id, pm_id=people["pm"], today=finish_on)
            s.commit()
        for _ in range(900):
            with lazy_session(r.web) as s:  # lazy for the same reason as ``Rig.wait_job``
                job = s.scalars(
                    select(Job).where(Job.unit_id == unit_id, Job.kind == "qa_unit")
                ).first()
                if job is not None and job.status in ("done", "failed"):
                    assert job.status == "done", job.error
                    assert job.attempts == 1, job.attempts
                    break
            time.sleep(0.1)
        else:
            raise AssertionError("qa job never finished")
        with r.web() as s:
            report = s.scalars(select(QaReport).where(QaReport.unit_id == unit_id)).one()
            stage = decide_qa(
                s, unit_id, report_id=report.id, reviewer_id=people["qa_reviewer"],
                passed=True, note=None, today=finish_on, settings=r.settings, ref=r.ref,
            )  # fmt: skip
            s.commit()
            assert stage == Stage.READY_TO_LEASE
        return unit_id
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)
        return None


def _noise(r: Rig, stop: threading.Event, errors: list[BaseException], counter: list[int]) -> None:
    """A busy web client: many short writes (a new unit, a label edit) as fast as it can."""
    n = 0
    while not stop.is_set():
        try:
            with r.web() as s:
                u = create_unit(s, code=f"NOISE-{threading.get_ident()}-{n}", label="n")
                s.commit()
                uid = u.id
            with r.web() as s:
                s.execute(update(Unit).where(Unit.id == uid).values(label="edited"))
                s.commit()
            n += 1
            counter[0] = n
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            return


def test_whole_lifecycles_through_one_worker_while_the_web_writes(
    rig: Callable[..., Rig],
) -> None:
    r = rig(delay=0.05)
    errors: list[BaseException] = []
    stop_noise = threading.Event()
    counter = [0]
    noise = [
        threading.Thread(target=_noise, args=(r, stop_noise, errors, counter)) for _ in range(2)
    ]
    for t in noise:
        t.start()
    results: list[str | None] = []
    drivers = [
        threading.Thread(target=lambda c=c: results.append(drive_unit(r, c, errors)))
        for c in ("RC-1", "RC-2", "RC-3")
    ]
    for t in drivers:
        t.start()
    for t in drivers:
        t.join(300)
    stop_noise.set()
    for t in noise:
        t.join(30)
    assert errors == [], errors
    assert r.errors == []
    assert len(results) == 3 and None not in results
    assert counter[0] > 5, "the web noise thread made no progress: it was starved"
    with r.web() as s:
        for uid in results:
            unit = s.get(Unit, uid)
            assert unit is not None and unit.stage == Stage.READY_TO_LEASE.value
            events = [
                e.event for e in s.scalars(select(StageEvent).where(StageEvent.unit_id == uid))
            ]
            # no event twice: no double run
            assert events.count("assessor_run") == 1 and events.count("qa_run") == 1, events
            assert s.scalars(select(QaReport).where(QaReport.unit_id == uid)).one()
        jobs = list(s.scalars(select(Job)))
        assert all(j.status == "done" for j in jobs), [(j.kind, j.status, j.error) for j in jobs]
        assert all(j.attempts == 1 for j in jobs)


def test_the_heartbeat_keeps_beating_while_a_model_call_runs_and_the_web_is_not_blocked(
    rig: Callable[..., Rig],
) -> None:
    r = rig(delay=2.5)  # each model call takes 2.5 s; heartbeat every 1 s
    with r.web() as s:
        unit = create_unit(s, code="HB-1", label="hb")
        unit_id = unit.id
        s.commit()
    with r.web() as s:
        ingest_many(
            s, r.store, unit_id=unit_id, files=[("a.jpg", tint(1), "Kitchen")],
            phase="before", uploader_id=None, settings=r.settings,
        )  # fmt: skip
        job = enqueue(s, "assess_unit", unit_id=unit_id)
        s.commit()
        job_id = job.id
    # wait until it is running
    for _ in range(100):
        with r.web() as s:
            j = s.get(Job, job_id)
            assert j is not None
            if j.status == "running":
                first_beat = j.heartbeat_at
                break
        time.sleep(0.05)
    else:
        raise AssertionError("job never started")
    # While the model call is in flight the web app must be able to write quickly.
    t0 = time.monotonic()
    waits = []
    for n in range(5):
        t1 = time.monotonic()
        with r.web() as s:
            create_unit(s, code=f"HB-WEB-{n}", label="x")
            s.commit()
        waits.append(time.monotonic() - t1)
        time.sleep(0.2)
    assert max(waits) < 1.0, waits  # a write must not wait for the job
    beats = set()
    while time.monotonic() - t0 < 2.0:
        with r.web() as s:
            j = s.get(Job, job_id)
            assert j is not None
            beats.add(j.heartbeat_at)
        time.sleep(0.2)
    done = r.wait_job(job_id)
    assert done.status == "done", done.error
    assert first_beat is None or len(beats | {first_beat}) >= 2, "the heartbeat never advanced"


def test_a_web_edit_to_the_unit_during_a_model_call_is_not_lost(
    rig: Callable[..., Rig],
) -> None:
    """The worker only reads while the model runs (lazy transactions): the person's edit to the
    unit's label made meanwhile must survive the job's own commit."""
    r = rig(delay=1.5)
    with r.web() as s:
        unit = create_unit(s, code="LOST-1", label="before")
        unit_id = unit.id
        s.commit()
    with r.web() as s:
        ingest_many(
            s, r.store, unit_id=unit_id, files=[("a.jpg", tint(3), "Kitchen")],
            phase="before", uploader_id=None, settings=r.settings,
        )  # fmt: skip
        job = enqueue(s, "assess_unit", unit_id=unit_id)
        s.commit()
        job_id = job.id
    for _ in range(100):
        with r.web() as s:
            j = s.get(Job, job_id)
            assert j is not None
            if j.status == "running":
                break
        time.sleep(0.05)
    with r.web() as s:
        s.execute(update(Unit).where(Unit.id == unit_id).values(label="edited by a person"))
        s.commit()
    done = r.wait_job(job_id)
    assert done.status == "done", done.error
    with r.web() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        assert unit.label == "edited by a person"
        assert unit.stage == Stage.ASSESSED.value


def test_no_handler_holds_the_sqlite_write_lock_across_a_model_call(
    rig: Callable[..., Rig],
) -> None:
    """Every agent call (assess, consolidate, plan, QA, daily) must happen with SQLite's write
    lock free: a lock held for the length of a model call blocks every web write for 30 s."""
    r = rig(delay=0.05, probe=True)
    errors: list[BaseException] = []
    uid = drive_unit(r, "LOCK-1", errors)
    assert errors == [] and uid is not None
    with r.web() as s:
        job = enqueue(s, "daily_run")
        s.commit()
        job_id = job.id
    r.clock[0] = date(2026, 11, 20)
    assert r.wait_job(job_id).status == "done"
    assert {"demo", "qa", "daily"} <= set(r.llm.calls), r.llm.calls
    assert r.llm.locked_during == [], r.llm.locked_during


def test_the_lock_probe_itself_detects_a_held_write_lock(settings: Settings) -> None:
    """Control for the test above: the probe reports a lock when one is held."""
    import sqlite3

    path = settings.database_url.removeprefix("sqlite:///")
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        llm = RcLlm(db_path=path)
        llm._probe(["held"])
        assert llm.locked_during == ["held"]
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    llm2 = RcLlm(db_path=path)
    llm2._probe(["free"])
    assert llm2.locked_during == []
