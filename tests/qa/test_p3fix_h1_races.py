"""H1 follow-up: read-check-write races on SQLite that the Rule 2 QA pass named but did not pin.

Each test runs two threads, each with its own session on one SQLite *file* database opened by
``make_engine`` (the default deployment), and holds both at a barrier after their checks and before
their first write. That is the window two people clicking at the same moment hit. Serial
execution is the only acceptable outcome: exactly one action wins and the other is refused.

Paths covered: ``submit_change_request`` (only one pending), ``set_task_status`` (sibling tasks),
a stale-tab ``submit_scope``, ``link_procurement_line`` (two draft POs) and ``run_qa`` against
``decide_qa``. The barrier wrappers let a request that was refused before the barrier just go on.
"""

import contextlib
import importlib
import json
import threading
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from qa_volume import qa_unit
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_fweb_flows import _planned_unit

from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import (
    Approval,
    PoLine,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Tier
from reno_agents.reference import Reference
from reno_agents.services.coordination import (
    ChangeLine,
    link_procurement_line,
    set_task_status,
    sign_po,
    submit_change_request,
)
from reno_agents.services.planning import ScopeSelection, submit_scope
from reno_agents.services.qa_review import decide_qa, run_qa

TODAY = date(2026, 12, 1)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'h1_more.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


@pytest.fixture
def session(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Overrides the shared in-memory ``session`` so the imported ``world`` fixture lands in the
    file database the racing threads open."""
    with factory() as s:
        yield s
        s.commit()


def _together(monkeypatch: pytest.MonkeyPatch, module: str, name: str) -> threading.Barrier:
    """Wrap ``module.name`` so each call waits until two calls have arrived (1 s at most)."""
    target = importlib.import_module(module)
    real: Callable[..., Any] = getattr(target, name)
    barrier = threading.Barrier(2, timeout=1)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapped)
    return barrier


def _race(calls: list[Callable[[], Any]]) -> list[Any]:
    results: list[Any] = [None] * len(calls)

    def run(i: int) -> None:
        try:
            results[i] = calls[i]()
        except BaseException as exc:  # noqa: BLE001 - reported to the assertion
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def _wins(results: list[Any]) -> int:
    return sum(not isinstance(r, BaseException) for r in results)


# --- a unit in progress, built on the file database -----------------------------------------------


@pytest.fixture
def now_settings(tmp_path: Path) -> Settings:
    repo = Path(__file__).resolve().parents[2]
    return Settings(
        inventory_csv=repo / "data" / "sample" / "inventory.csv",
        labor_csv=repo / "data" / "sample" / "labor_rates.csv",
        tier_rules_path=repo / "config" / "tier_rules.toml",
        base_dir=tmp_path,
    )


def _in_progress(
    factory: sessionmaker[Session], settings: Settings, ref_: Reference
) -> dict[str, Any]:
    """A unit in progress: a paint line (with a PO signed) and a procurement-needed line."""
    with factory() as s:
        pm = User(email="pm@example.com", display_name="pm", roles=["pm"])
        s.add(pm)
        s.commit()
        pm_id = pm.id
    world_ = _planned_unit(factory, settings, pm_id)
    with factory() as s:
        submit_scope(
            s,
            world_["unit"],
            ScopeSelection(
                included_line_ids=frozenset({world_["paint"], world_["odd"]}),
                swaps={},
                estimates={world_["odd"]: Decimal("500")},
            ),
            actor_id=pm_id,
            settings=settings,
            ref=ref_,
            today=TODAY,
        )
        s.commit()
    with factory() as s:
        po_ids = list(
            s.scalars(select(PurchaseOrder.id).where(PurchaseOrder.unit_id == world_["unit"]))
        )
        for po_id in po_ids:
            sign_po(s, po_id, pm_id=pm_id, expected_delivery=None)
        s.commit()
    return {**world_, "pm": pm_id}


@pytest.fixture
def ref_(now_settings: Settings) -> Reference:
    from reno_agents.reference import load_reference

    return load_reference(now_settings)


def test_two_change_requests_at_once_leave_one_pending(
    factory: sessionmaker[Session],
    now_settings: Settings,
    ref_: Reference,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _in_progress(factory, now_settings, ref_)
    _together(monkeypatch, "reno_agents.services.coordination", "check_schedule")

    def submit() -> Approval:
        with factory() as s:
            approval = submit_change_request(
                s,
                w["unit"],
                [
                    ChangeLine(
                        issue_id=None,
                        description="Behind-the-wall repair",
                        room="Kitchen",
                        substitution_group=None,
                        task_code=None,
                        measured_qty=Decimal("1"),
                        qty_unit="each",
                        tier=Tier.HIGH,
                        estimate=Decimal("5000"),
                        labor_rate=Decimal("0"),
                    )  # fmt: skip
                ],
                actor_id=w["pm"],
                settings=now_settings,
                ref=ref_,
                today=TODAY,
            )
            s.commit()
            return approval

    results = _race([submit, submit])
    with factory() as s:
        pending = s.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.unit_id == w["unit"],
                Approval.kind == "change_request",
                Approval.decision == "pending",
            )
        )
    assert pending == 1, (pending, results)
    assert _wins(results) == 1, results


def test_two_tasks_done_at_once_close_their_line(
    factory: sessionmaker[Session],
    now_settings: Settings,
    ref_: Reference,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A line with two tasks: each request must see the other's result, so the line is ``done``."""
    w = _in_progress(factory, now_settings, ref_)
    with factory() as s:
        first = s.scalars(select(Task).where(Task.scope_line_id == w["paint"])).one()
        second = Task(
            unit_id=first.unit_id, scope_line_id=first.scope_line_id, trade=first.trade,
            hours=Decimal("1"), remaining_hours=Decimal("1"), status="not_started",
            planned_start=first.planned_start, planned_finish=first.planned_finish,
        )  # fmt: skip
        s.add(second)
        s.commit()
        ids = [first.id, second.id]
    _together(monkeypatch, "reno_agents.services.coordination", "_scope_line")

    def done(task_id: str) -> Callable[[], Any]:
        def act() -> Any:
            with factory() as s:
                set_task_status(s, task_id, "done", actor_id=w["pm"], today=TODAY)
                s.commit()

        return act

    results = _race([done(ids[0]), done(ids[1])])
    assert all(not isinstance(r, BaseException) for r in results), results
    with factory() as s:
        statuses = list(s.scalars(select(Task.status).where(Task.scope_line_id == w["paint"])))
        line = s.get(ScopeLine, w["paint"])
    assert statuses == ["done", "done"]
    assert line is not None and line.status == "done", line.status


def test_stale_tab_submit_scope_at_once_is_applied_once(
    factory: sessionmaker[Session],
    now_settings: Settings,
    ref_: Reference,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with factory() as s:
        pm = User(email="pm@example.com", display_name="pm", roles=["pm"])
        s.add(pm)
        s.commit()
        pm_id = pm.id
    w = _planned_unit(factory, now_settings, pm_id)
    from reno_agents.services import units as units_svc

    barrier = threading.Barrier(2, timeout=1)
    real = units_svc.transition

    def held(*a: Any, **kw: Any) -> Any:
        out = real(*a, **kw)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return out

    monkeypatch.setattr(units_svc, "transition", held)

    def submit() -> Any:
        with factory() as s:
            stage = submit_scope(
                s,
                w["unit"],
                ScopeSelection(
                    included_line_ids=frozenset({w["paint"], w["odd"]}),
                    swaps={},
                    estimates={w["odd"]: Decimal("500")},
                ),
                actor_id=pm_id,
                settings=now_settings,
                ref=ref_,
                today=TODAY,
            )
            s.commit()
            return stage

    results = _race([submit, submit])
    with factory() as s:
        submitted = s.scalar(
            select(func.count())
            .select_from(StageEvent)
            .where(StageEvent.unit_id == w["unit"], StageEvent.event == "scope_submitted")
        )
        approvals = s.scalar(
            select(func.count()).select_from(Approval).where(Approval.unit_id == w["unit"])
        )
    assert submitted == 1, (submitted, results)
    assert approvals == 1
    assert _wins(results) == 1, results


def test_two_links_of_one_line_at_once_draft_one_po_line(
    factory: sessionmaker[Session],
    now_settings: Settings,
    ref_: Reference,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _in_progress(factory, now_settings, ref_)
    _together(monkeypatch, "reno_agents.services.coordination", "_require_unit_pm")

    def link() -> Any:
        with factory() as s:
            line = link_procurement_line(
                s, w["odd"], "APL-002", actor_id=w["pm"], today=TODAY, ref=ref_,
                settings=now_settings,
            )  # fmt: skip
            s.commit()
            return line.id

    results = _race([link, link])
    with factory() as s:
        po_lines = s.scalar(
            select(func.count()).select_from(PoLine).where(PoLine.scope_line_id == w["odd"])
        )
    assert po_lines == 1, (po_lines, results)
    assert _wins(results) == 1, results


def test_run_qa_and_decide_qa_at_once_apply_only_one(
    factory: sessionmaker[Session],
    session: Session,
    tmp_path: Path,
    ref_: Reference,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer passes the flagged report while a re-run replaces it: one of the two wins."""
    built = qa_unit(session, tmp_path, 4, qa_model="gemini-qa-test", video_mode="native")
    settings = built.settings
    reviewer = User(email="qa@example.com", display_name="qa", roles=["qa_reviewer"])
    session.add(reviewer)
    session.commit()
    unit_id, reviewer_id = built.unit.id, reviewer.id
    verdicts = [
        {"line_id": ln.id, "verdict": "missing" if i == 0 else "done_as_specified", "note": ""}
        for i, ln in enumerate(built.lines)
    ]
    photos = [
        {"issue_id": issue.id, "resolved_as_planned": True, "note": ""} for issue in built.issues
    ]
    answer = json.dumps({"lines": verdicts, "photos": photos, "summary": "Mostly done."})
    fake = FakeLlm([answer] * 4)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    first = run_qa(session, built.store, unit_id, settings=settings, ref=ref_)
    session.commit()
    report_id = first.id

    from reno_agents.services import units as units_svc

    barrier = threading.Barrier(2, timeout=1)
    real = units_svc.transition

    def held(*a: Any, **kw: Any) -> Any:
        out = real(*a, **kw)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return out

    monkeypatch.setattr(units_svc, "transition", held)

    def decide() -> Any:
        with factory() as s:
            stage = decide_qa(
                s, unit_id, report_id=report_id, reviewer_id=reviewer_id, passed=True,
                note="accepted by the reviewer", today=TODAY, settings=settings, ref=ref_,
            )  # fmt: skip
            s.commit()
            return stage

    def rerun() -> Any:
        with factory() as s:
            report = run_qa(s, built.store, unit_id, settings=settings, ref=ref_)
            s.commit()
            return report.id

    results = _race([decide, rerun])
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        stage = unit.stage
        pending = s.scalar(
            select(func.count())
            .select_from(QaReport)
            .where(QaReport.unit_id == unit_id, QaReport.decision == "pending")
        )
    assert _wins(results) == 1, (results, stage)
    # Whichever won, the unit is never left with a decided report AND a fresh pending one.
    assert (stage == "ready_to_lease") == (pending == 0), (stage, pending)
