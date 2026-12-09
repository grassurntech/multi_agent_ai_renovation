"""Phase 3 adversarial QA (backend): two people act on the same unit at once (Review Focus 2).

Each attack runs two threads, each with its own session on one SQLite *file* database (the
default deployment), and holds both at a barrier after their reads and before their first write.
That makes the classic lost-update window deterministic. ``SELECT … FOR UPDATE`` is a no-op on
SQLite, so ``make_engine`` starts each transaction with ``BEGIN IMMEDIATE`` (the second thread
waits for the first one's write lock, so it never reaches the barrier and the barrier times out,
which the wrappers tolerate). On PostgreSQL the ``FOR UPDATE`` in ``apply_event`` /
``_locked_unit`` serialises these (not testable here: no PostgreSQL locally).
"""

import contextlib
import os
import threading
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import (
    Job,
    QaReport,
    ReferenceUpload,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Stage
from reno_agents.jobs.queue import enqueue
from reno_agents.reference import load_reference
from reno_agents.services import units as units_svc
from reno_agents.services.coordination import start_work
from reno_agents.services.qa_review import decide_qa
from reno_agents.services.reference_admin import upload_reference

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 2)


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'aback_race.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


def _race(fn: Callable[[], Any], n: int = 2) -> list[Any]:
    """Run ``fn`` in ``n`` threads at once; return each result or the exception it raised."""
    results: list[Any] = [None] * n

    def run(i: int) -> None:
        try:
            results[i] = fn()
        except BaseException as exc:
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    return results


@pytest.fixture
def hold_before_write(monkeypatch: pytest.MonkeyPatch) -> threading.Barrier:
    """Both threads stop inside ``apply_event`` after re-reading the unit and before writing."""
    barrier = threading.Barrier(2, timeout=1)
    real = units_svc.transition

    def held(*a: Any, **kw: Any) -> Any:
        out = real(*a, **kw)
        # A broken barrier: the other thread was refused before it got here, nothing to line up.
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return out

    monkeypatch.setattr(units_svc, "transition", held)
    return barrier


def _events(factory: sessionmaker[Session], unit_id: str, event: Event) -> int:
    with factory() as s:
        return int(
            s.scalar(
                select(func.count())
                .select_from(StageEvent)
                .where(StageEvent.unit_id == unit_id, StageEvent.event == event.value)
            )
            or 0
        )


# --- P3QA-ABACK-2: the stage machine primitive ---------------------------------------------------


def test_concurrent_apply_event_one_wins(
    factory: sessionmaker[Session], hold_before_write: threading.Barrier
) -> None:
    # Changed from the QA original (H1 fix): it raced ASSESSOR_RUN, which is legal from both
    # ``draft`` and ``assessed`` (a re-assess), so two serial runs both succeed and "exactly one
    # wins" was the wrong expectation. FIRST_PO_SIGNED (approved -> in_progress) can only apply
    # once, so serial execution lets exactly one of the two through.
    with factory() as s:
        unit = Unit(code="U-RACE-1", label="race", stage=Stage.APPROVED.value)
        s.add(unit)
        s.commit()
        unit_id = unit.id

    def act() -> Stage:
        with factory() as s:
            stage = units_svc.apply_event(s, unit_id, Event.FIRST_PO_SIGNED, actor_id=None)
            s.commit()
            return stage

    results = _race(act)
    assert sum(isinstance(r, Stage) for r in results) == 1, results
    assert _events(factory, unit_id, Event.FIRST_PO_SIGNED) == 1


def test_double_start_work_one_wins(
    factory: sessionmaker[Session], hold_before_write: threading.Barrier
) -> None:
    with factory() as s:
        pm = User(email="pm@example.com", display_name="pm", roles=["pm"])
        s.add(pm)
        s.flush()
        unit = Unit(code="U-RACE-2", label="race", stage=Stage.APPROVED.value, pm_user_id=pm.id)
        s.add(unit)
        s.commit()
        unit_id, pm_id = unit.id, pm.id

    def act() -> Stage:
        with factory() as s:
            stage = start_work(s, unit_id, pm_id=pm_id)
            s.commit()
            return stage

    results = _race(act)
    assert sum(isinstance(r, Stage) for r in results) == 1, results
    assert _events(factory, unit_id, Event.FIRST_PO_SIGNED) == 1


def _qa_world(factory: sessionmaker[Session]) -> tuple[str, str, str, str]:
    """A unit in ``qa_review`` with one done line judged ``missing`` in a pending report."""
    with factory() as s:
        pm = User(email="pm@example.com", display_name="pm", roles=["pm"])
        reviewer = User(email="qa@example.com", display_name="qa", roles=["qa_reviewer"])
        s.add_all([pm, reviewer])
        s.flush()
        unit = Unit(
            code="U-RACE-3", label="race", stage=Stage.QA_REVIEW.value, pm_user_id=pm.id,
            qa_user_id=reviewer.id,
        )  # fmt: skip
        s.add(unit)
        s.flush()
        line = ScopeLine(
            unit_id=unit.id, tier="high", description="Repaint kitchen walls",
            task_code="L-PNT-WALL", primary_sku="PNT-002", measured_qty=Decimal("1"),
            qty_unit="each", purchase_qty=1, materials=Decimal("300"), labor=Decimal("0"),
            total=Decimal("300"), procurement_needed=False, status="done",
        )  # fmt: skip
        s.add(line)
        s.flush()
        s.add(
            Task(
                unit_id=unit.id,
                scope_line_id=line.id,
                trade="paint",
                hours=Decimal("6"),
                remaining_hours=Decimal("0"),
                status="done",
                planned_start=date(2026, 11, 2),
                planned_finish=date(2026, 11, 20),
                done_on=date(2026, 11, 20),
            )  # fmt: skip
        )
        report = QaReport(
            unit_id=unit.id, result="flagged", flags=[], scope_pct=Decimal("100"),
            photo_pct=Decimal("0"), budget_pct=Decimal("0"), timeline_pct=Decimal("0"),
            not_verifiable=0, photos_not_verifiable=0, budget_spent=Decimal("300"),
            budget_approved=Decimal("300"), planned_finish=date(2026, 11, 20),
            line_verdicts=[{"line_id": line.id, "verdict": "missing", "note": ""}],
            photo_results=[], summary="s", model="fake",
        )  # fmt: skip
        s.add(report)
        s.commit()
        return unit.id, reviewer.id, report.id, line.id


def test_double_qa_fail_creates_rework_once(
    factory: sessionmaker[Session], settings: Settings, hold_before_write: threading.Barrier
) -> None:
    unit_id, reviewer_id, report_id, line_id = _qa_world(factory)
    ref = load_reference(settings)

    def act() -> Stage:
        with factory() as s:
            stage = decide_qa(
                s, unit_id, report_id=report_id, reviewer_id=reviewer_id, passed=False,
                note="rework the walls", today=TODAY, settings=settings, ref=ref,
            )  # fmt: skip
            s.commit()
            return stage

    results = _race(act)
    with factory() as s:
        rework = s.scalar(
            select(func.count())
            .select_from(Task)
            .where(Task.scope_line_id == line_id, Task.rework.is_(True))
        )
    assert rework == 1, (rework, results)
    assert sum(isinstance(r, Stage) for r in results) == 1, results
    assert _events(factory, unit_id, Event.QA_FAILED) == 1


def test_two_admins_removing_each_other_leave_one_admin(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.services import users as users_svc

    with factory() as s:
        a = User(email="a@example.com", display_name="a", roles=["admin"])
        b = User(email="b@example.com", display_name="b", roles=["admin"])
        s.add_all([a, b])
        s.commit()
        a_id, b_id = a.id, b.id
    barrier = threading.Barrier(2, timeout=1)
    real = users_svc._other_active_admins

    def counted(s: Session, user_id: str) -> int:
        n = real(s, user_id)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return n

    monkeypatch.setattr(users_svc, "_other_active_admins", counted)
    pairs = iter([(a_id, b_id), (b_id, a_id)])
    lock = threading.Lock()

    def act() -> str:
        with lock:
            actor, target = next(pairs)
        with factory() as s:
            users_svc.deactivate(s, target, actor_id=actor)
            s.commit()
            return "ok"

    _race(act)
    with factory() as s:
        active_admins = [
            u for u in s.scalars(select(User)) if u.active and "admin" in (u.roles or [])
        ]
    assert len(active_admins) >= 1


# --- held: unique indexes catch the race ---------------------------------------------------------


def test_concurrent_reference_uploads_leave_one_active(
    factory: sessionmaker[Session], settings: Settings
) -> None:
    text = (SAMPLE / "labor_rates.csv").read_text(encoding="utf-8")
    with factory() as s:
        admin = User(email="admin@example.com", display_name="a", roles=["admin"])
        s.add(admin)
        s.commit()
        admin_id = admin.id
    barrier = threading.Barrier(2, timeout=1)

    def act() -> str:
        with factory() as s:
            s.get(User, admin_id)  # both read before either writes
            # Since the H1 fix the second session waits for the first one's write lock at its
            # first read, so it never reaches the barrier; the first one's wait times out.
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait()
            upload_reference(s, "labor", text, actor_id=admin_id, settings=settings)
            s.commit()
            return "ok"

    results = _race(act)
    with factory() as s:
        active = s.scalar(
            select(func.count())
            .select_from(ReferenceUpload)
            .where(ReferenceUpload.kind == "labor", ReferenceUpload.active.is_(True))
        )
    assert active == 1
    # The loser fails loudly (IntegrityError or a lock timeout), never a second active row.
    assert sum(r == "ok" for r in results) >= 1


def test_concurrent_enqueue_of_one_unit_job_gives_one_unfinished_job(
    factory: sessionmaker[Session],
) -> None:
    with factory() as s:
        unit = Unit(code="U-RACE-4", label="race")
        s.add(unit)
        s.commit()
        unit_id = unit.id
    barrier = threading.Barrier(2, timeout=1)

    def act() -> str:
        with factory() as s:
            barrier.wait()
            job = enqueue(s, "assess_unit", unit_id=unit_id)
            s.commit()
            return job.id

    results = _race(act)
    ids = {r for r in results if isinstance(r, str)}
    assert all(isinstance(r, str | IntegrityError) for r in results), results
    with factory() as s:
        jobs = s.scalar(select(func.count()).select_from(Job).where(Job.unit_id == unit_id))
    assert jobs == 1
    assert len(ids) == 1
