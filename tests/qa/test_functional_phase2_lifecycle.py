"""Functional QA (Phase 2): stage lifecycle beyond the happy path, through the real services.

Independent QA, written against ``46e2066``. The happy path is ``tests/e2e``; these tests drive the
QA-fail → rework → re-complete → re-QA loop, the QA job's failure modes, and zero/empty scopes
through the same worker and services. Every model is a ``FakeLlm``. Tests pinning a real bug are
strict ``xfail`` with the finding id in the reason.
"""

import io
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fakes import FakeLlm
from PIL import Image
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import coordinator as coordinator_agent
from reno_agents.agents import planner as planner_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import make_session_factory
from reno_agents.db.models import (
    Baseline,
    Issue,
    Job,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import QaResult, Stage
from reno_agents.domain.lifecycle import InvalidTransition
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.services.coordination import (
    mark_work_complete,
    set_task_status,
    sign_po,
    start_work,
)
from reno_agents.services.planning import ScopeSelection, submit_scope
from reno_agents.services.qa_review import decide_qa
from reno_agents.services.units import create_unit

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
APPROVED_ON = date(2026, 11, 2)  # Monday


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'reno.sqlite3'}",
        media_root=tmp_path / "media",
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        assessor_model="gemini-assessor-test",
        planner_model="gemini-planner-test",
        coordinator_model="gemini-coordinator-test",
        qa_model="gemini-qa-test",
    )


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(cfg, "head")
    eng = worker.make_worker_engine(settings.database_url)
    yield eng
    eng.dispose()


@dataclass
class Models:
    fakes: dict[str, FakeLlm] = field(default_factory=dict)

    def answer(self, agent: str, *responses: object) -> None:
        self.fakes[agent].responses.extend(
            r if isinstance(r, str) else json.dumps(r) for r in responses
        )


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch) -> Models:
    out = Models()
    for name, module in (
        ("assessor", assessor_agent),
        ("planner", planner_agent),
        ("coordinator", coordinator_agent),
        ("qa", qa_agent),
    ):
        fake = FakeLlm([])
        out.fakes[name] = fake
        monkeypatch.setattr(module, "build_model", lambda _n, fake=fake: fake)
    return out


def _photo(colour: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), colour).save(buf, format="JPEG")
    return buf.getvalue()


def _user(s: Session, email: str, roles: list[str]) -> User:
    u = User(email=email, display_name=email.split("@")[0], roles=roles)
    s.add(u)
    s.flush()
    return u


def _drain(factory: sessionmaker[Session], ctx: worker.WorkerContext) -> list[Job]:
    for _ in range(10):
        if not worker.run_once(factory, ctx, "qa-worker"):
            break
    with factory() as s:
        return list(s.scalars(select(Job).order_by(Job.created_at)))


@dataclass
class World:
    s: Session
    factory: sessionmaker[Session]
    ctx: worker.WorkerContext
    store: LocalMediaStore
    unit_id: str
    pm: User
    reviewer: User
    issue_ids: dict[str, str]  # room -> issue id
    line_ids: dict[str, str]  # room -> scope line id


def _planned_world(settings: Settings, engine: Engine, models: Models) -> World:
    """A unit in ``planned`` with a kitchen paint line and a bath procurement line."""
    worker.load_handlers()
    factory = make_session_factory(engine)
    store = LocalMediaStore(settings.media_root)
    ref = load_reference(settings)
    ctx = worker.WorkerContext(
        settings=settings,
        store=store,
        ref=ref,
        notifier=MemoryNotifier(),
        today=lambda: APPROVED_ON,
    )
    s = factory()
    pm = _user(s, "pm@example.com", ["pm"])
    reviewer = _user(s, "qa@example.com", ["qa_reviewer"])
    inspector = _user(s, "inspector@example.com", ["field_inspector"])
    unit = create_unit(s, code="QA-1", label="QA unit", pm_user_id=pm.id)
    s.commit()
    before = ingest_many(
        s,
        store,
        unit_id=unit.id,
        files=[
            ("k.jpg", _photo((10, 20, 30)), "Kitchen"),
            ("b.jpg", _photo((90, 110, 130)), "Bath 1"),
        ],
        phase="before",
        uploader_id=inspector.id,
        settings=settings,
    )
    k_photo, b_photo = before.stored
    s.commit()
    issue = {
        "ref": "x",
        "category": "paint",
        "severity": "moderate",
        "est_quantity": "400",
        "quantity_unit": "sq_ft",
        "confidence": 0.9,
    }
    models.answer(
        "assessor",
        {
            "issues": [
                {
                    **issue,
                    "room": "Kitchen",
                    "description": "Scuffed walls",
                    "evidence": [{"media_id": k_photo.id}],
                }
            ]
        },
        {
            "issues": [
                {
                    **issue,
                    "room": "Bath 1",
                    "description": "Cracked tile",
                    "evidence": [{"media_id": b_photo.id}],
                }
            ]
        },
        {"groups": []},
    )
    enqueue(s, "assess_unit", unit_id=unit.id, payload={"actor_id": inspector.id})
    s.commit()
    _drain(factory, ctx)
    s.expire_all()
    issues = {i.room: i.id for i in s.scalars(select(Issue).where(Issue.unit_id == unit.id))}
    models.answer(
        "planner",
        {
            "lines": [
                {
                    "issue_id": issues["Kitchen"],
                    "description": "Repaint kitchen walls",
                    "tier": "medium",
                    "substitution_group": "PAINT-INT-WALL",
                    "procurement_note": None,
                    "task_code": "L-PNT-WALL",
                    "measured_qty": "400",
                    "qty_unit": "sq_ft",
                },
                {
                    "issue_id": issues["Bath 1"],
                    "description": "Replace cracked tile",
                    "tier": "medium",
                    "substitution_group": None,
                    "procurement_note": "Special tile",
                    "task_code": None,
                    "measured_qty": "1",
                    "qty_unit": "each",
                },
            ]
        },
    )
    enqueue(s, "plan_unit", unit_id=unit.id)
    s.commit()
    jobs = _drain(factory, ctx)
    assert jobs[-1].status == "done", jobs[-1].error
    s.expire_all()
    assert s.get(Unit, unit.id).stage == Stage.PLANNED
    lines = {
        ln.issue_id: ln.id
        for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id))
    }
    return World(
        s=s,
        factory=factory,
        ctx=ctx,
        store=store,
        unit_id=unit.id,
        pm=pm,
        reviewer=reviewer,
        issue_ids=issues,
        line_ids={room: lines[iid] for room, iid in issues.items()},
    )


def _in_progress(w: World, settings: Settings) -> None:
    s = w.s
    submit_scope(
        s,
        w.unit_id,
        ScopeSelection(
            included_line_ids=frozenset(w.line_ids.values()),
            swaps={},
            estimates={w.line_ids["Bath 1"]: Decimal("300.00")},
        ),
        actor_id=w.pm.id,
        settings=settings,
        ref=w.ctx.ref,
        today=APPROVED_ON,
    )
    s.commit()
    assert s.get(Unit, w.unit_id).stage == Stage.APPROVED
    po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == w.unit_id)).one()
    sign_po(s, po.id, pm_id=w.pm.id, expected_delivery=None)
    s.commit()


def _finish_all(w: World, today: date) -> None:
    for task in w.s.scalars(select(Task).where(Task.unit_id == w.unit_id, Task.status != "done")):
        set_task_status(w.s, task.id, "done", today=today)
    w.s.commit()


def _after_media(w: World, settings: Settings, colour: tuple[int, int, int]) -> None:
    res = ingest_many(
        w.s,
        w.store,
        unit_id=w.unit_id,
        files=[
            ("k-after.jpg", _photo(colour), "Kitchen"),
            ("b-after.jpg", _photo(tuple(255 - c for c in colour)), "Bath 1"),  # type: ignore[arg-type]
        ],
        phase="after",
        uploader_id=w.pm.id,
        settings=settings,
    )
    assert res.rejected == []
    w.s.commit()


def _qa_answer(w: World, kitchen: str, bath: str, *, resolved: bool = True) -> dict[str, object]:
    return {
        "lines": [
            {"line_id": w.line_ids["Kitchen"], "verdict": kitchen, "note": ""},
            {"line_id": w.line_ids["Bath 1"], "verdict": bath, "note": ""},
        ],
        "photos": [
            {"issue_id": i, "resolved_as_planned": resolved, "note": ""}
            for i in w.issue_ids.values()
        ],
        "summary": "ok",
    }


# --- 1. QA fail → rework → re-complete → re-QA → pass ------------------------------------------


def test_qa_fail_rework_loop_reaches_ready_to_lease(
    settings: Settings, engine: Engine, models: Models
) -> None:
    w = _planned_world(settings, engine, models)
    _in_progress(w, settings)
    s = w.s
    finish = s.scalars(select(Baseline).where(Baseline.unit_id == w.unit_id)).one().planned_finish
    _finish_all(w, finish)
    _after_media(w, settings, (240, 240, 235))
    assert mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=finish) == Stage.COMPLETE
    s.commit()

    models.answer("qa", _qa_answer(w, "partial", "done_as_specified"))
    jobs = _drain(w.factory, w.ctx)
    assert jobs[-1].kind == "qa_unit" and jobs[-1].status == "done", jobs[-1].error
    s.expire_all()
    report = s.scalars(select(QaReport).where(QaReport.unit_id == w.unit_id)).one()
    assert report.result == QaResult.FLAGGED.value

    stage = decide_qa(
        s, w.unit_id, report_id=report.id, reviewer_id=w.reviewer.id, passed=False,
        note="redo", today=finish, settings=settings, ref=w.ctx.ref,
    )  # fmt: skip
    assert stage == Stage.IN_PROGRESS
    s.commit()
    rework = list(s.scalars(select(Task).where(Task.unit_id == w.unit_id, Task.rework.is_(True))))
    assert [t.scope_line_id for t in rework] == [w.line_ids["Kitchen"]]
    assert s.get(ScopeLine, w.line_ids["Kitchen"]).status == "approved"
    assert s.get(ScopeLine, w.line_ids["Bath 1"]).status == "done"
    assert s.get(Unit, w.unit_id).completed_on is None

    # The rework is done; the PM adds fresh after media and marks the unit complete again.
    later = finish + timedelta(days=3)
    _finish_all(w, later)
    assert s.get(ScopeLine, w.line_ids["Kitchen"]).status == "done"
    _after_media(w, settings, (200, 200, 200))
    assert mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=later) == Stage.COMPLETE
    s.commit()
    models.answer("qa", _qa_answer(w, "done_as_specified", "done_as_specified"))
    jobs = _drain(w.factory, w.ctx)
    qa_jobs = [j for j in jobs if j.kind == "qa_unit"]
    assert [j.status for j in qa_jobs] == ["done", "done"], qa_jobs[-1].error
    s.expire_all()
    reports = sorted(
        s.scalars(select(QaReport).where(QaReport.unit_id == w.unit_id)),
        key=lambda r: r.created_at,
    )
    assert [r.decision for r in reports] == ["failed", "pending"]
    second = reports[-1]
    assert second.actual_finish == later
    # Timeline is now late (later > planned finish), but the line verdicts are clean.
    assert second.scope_pct == 0
    stage = decide_qa(
        s,
        w.unit_id,
        report_id=second.id,
        reviewer_id=w.reviewer.id,
        passed=True,
        note=None if second.result == QaResult.PASS_.value else "late but done",
        today=later,
        settings=settings,
        ref=w.ctx.ref,
    )
    assert stage == Stage.READY_TO_LEASE


# --- 2. A QA job that can never succeed strands the unit in `complete` -------------------------


def test_zero_budget_scope_is_approved_then_qa_can_never_run(
    settings: Settings, engine: Engine, models: Models
) -> None:
    """F-2: a $0 scope (procurement line, estimate 0, no labor) is approved, worked and completed,
    but ``run_qa`` refuses a zero budget forever, so the unit sits in ``complete`` with no way on.
    """
    w = _planned_world(settings, engine, models)
    s = w.s
    submit_scope(
        s,
        w.unit_id,
        ScopeSelection(
            included_line_ids=frozenset({w.line_ids["Bath 1"]}),
            swaps={},
            estimates={w.line_ids["Bath 1"]: Decimal("0")},
        ),
        actor_id=w.pm.id,
        settings=settings,
        ref=w.ctx.ref,
        today=APPROVED_ON,
    )
    s.commit()
    baseline = s.scalars(select(Baseline).where(Baseline.unit_id == w.unit_id)).one()
    assert baseline.approved_budget == 0  # accepted at approval time
    start_work(s, w.unit_id, pm_id=w.pm.id)  # no PO for a procurement line
    s.commit()
    _finish_all(w, baseline.planned_finish)
    _after_media(w, settings, (1, 2, 3))
    mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=baseline.planned_finish)
    s.commit()
    jobs = _drain(w.factory, w.ctx)
    # Three attempts with backoff; drain more by moving time is unnecessary: check the error.
    qa_job = next(j for j in jobs if j.kind == "qa_unit")
    s.expire_all()
    assert s.get(Unit, w.unit_id).stage == Stage.COMPLETE
    assert qa_job.status == "queued" and "approved budget must be greater than 0" in (
        qa_job.error or ""
    )
    # No service can move the unit on: the PM cannot re-complete it and the reviewer has no report.
    with pytest.raises(InvalidTransition):
        mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=baseline.planned_finish)
    s.rollback()
    with pytest.raises(InvalidTransition):
        decide_qa(
            s, w.unit_id, report_id="none", reviewer_id=w.reviewer.id, passed=True, note="ok!",
            today=APPROVED_ON, settings=settings, ref=w.ctx.ref,
        )  # fmt: skip


@pytest.mark.xfail(
    strict=True,
    reason="F-2: a zero-budget scope is approved but can never be QA'd; it should be refused "
    "at submission (or QA should report budget as not applicable)",
)
def test_zero_budget_scope_is_refused_or_qa_runs(
    settings: Settings, engine: Engine, models: Models
) -> None:
    w = _planned_world(settings, engine, models)
    s = w.s
    try:
        submit_scope(
            s,
            w.unit_id,
            ScopeSelection(
                included_line_ids=frozenset({w.line_ids["Bath 1"]}),
                swaps={},
                estimates={w.line_ids["Bath 1"]: Decimal("0")},
            ),
            actor_id=w.pm.id,
            settings=settings,
            ref=w.ctx.ref,
            today=APPROVED_ON,
        )
    except ValueError:
        return  # refused up front: fine
    s.commit()
    baseline = s.scalars(select(Baseline).where(Baseline.unit_id == w.unit_id)).one()
    start_work(s, w.unit_id, pm_id=w.pm.id)
    s.commit()
    _finish_all(w, baseline.planned_finish)
    _after_media(w, settings, (1, 2, 3))
    mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=baseline.planned_finish)
    s.commit()
    models.answer("qa", _qa_answer(w, "done_as_specified", "done_as_specified"))
    _drain(w.factory, w.ctx)
    s.expire_all()
    assert s.get(Unit, w.unit_id).stage == Stage.QA_REVIEW


@pytest.mark.xfail(
    strict=True,
    reason="F-3: an empty scope (no line included) is auto-approved and can be completed, but "
    "run_qa refuses 'no approved scope lines' forever",
)
def test_empty_scope_is_refused_at_submission(
    settings: Settings, engine: Engine, models: Models
) -> None:
    w = _planned_world(settings, engine, models)
    with pytest.raises(ValueError):
        submit_scope(
            w.s,
            w.unit_id,
            ScopeSelection(included_line_ids=frozenset(), swaps={}, estimates={}),
            actor_id=w.pm.id,
            settings=settings,
            ref=w.ctx.ref,
            today=APPROVED_ON,
        )


def test_empty_scope_reaches_complete_and_strands(
    settings: Settings, engine: Engine, models: Models
) -> None:
    """F-3 repro: nothing included → approved → started → complete with no after media at all."""
    w = _planned_world(settings, engine, models)
    s = w.s
    stage = submit_scope(
        s,
        w.unit_id,
        ScopeSelection(included_line_ids=frozenset(), swaps={}, estimates={}),
        actor_id=w.pm.id,
        settings=settings,
        ref=w.ctx.ref,
        today=APPROVED_ON,
    )
    assert stage == Stage.APPROVED
    s.commit()
    start_work(s, w.unit_id, pm_id=w.pm.id)
    assert mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=APPROVED_ON) == Stage.COMPLETE
    s.commit()
    jobs = _drain(w.factory, w.ctx)
    qa_job = next(j for j in jobs if j.kind == "qa_unit")
    assert "no approved scope lines" in (qa_job.error or "")
    s.expire_all()
    assert s.get(Unit, w.unit_id).stage == Stage.COMPLETE


# --- 3. Change request (no issue) and the daily run around a QA failure ------------------------


def test_change_line_without_issue_is_judged_and_daily_run_handles_rework(
    settings: Settings, engine: Engine, models: Models
) -> None:
    from reno_agents.db.models import DailySummary
    from reno_agents.domain.enums import Tier
    from reno_agents.services.coordination import ChangeLine, submit_change_request
    from reno_agents.services.daily import daily_run

    w = _planned_world(settings, engine, models)
    _in_progress(w, settings)
    s = w.s
    approval = submit_change_request(
        s,
        w.unit_id,
        [
            ChangeLine(
                issue_id=None,
                description="Patch hallway wall found behind fridge",
                substitution_group="PAINT-INT-WALL",
                task_code="L-PNT-WALL",
                measured_qty=Decimal("20"),
                qty_unit="sq_ft",
                tier=Tier.MEDIUM,
                estimate=None,
            )
        ],
        actor_id=w.pm.id,
        settings=settings,
        ref=w.ctx.ref,
        today=APPROVED_ON,
    )
    assert approval.decision == "auto"
    s.commit()
    change = s.scalars(
        select(ScopeLine).where(ScopeLine.unit_id == w.unit_id, ScopeLine.is_change_request)
    ).one()
    assert change.status == "approved"
    baselines = list(s.scalars(select(Baseline).where(Baseline.unit_id == w.unit_id)))
    assert sorted(b.version for b in baselines) == [1, 2]
    latest = max(baselines, key=lambda b: b.version)
    finish = latest.planned_finish
    _finish_all(w, finish)
    _after_media(w, settings, (100, 100, 100))
    mark_work_complete(s, w.unit_id, pm_id=w.pm.id, today=finish)
    s.commit()

    answer = _qa_answer(w, "done_as_specified", "done_as_specified")
    answer["lines"].append(  # type: ignore[attr-defined]
        {"line_id": change.id, "verdict": "missing", "note": ""}
    )
    models.answer("qa", answer)
    jobs = _drain(w.factory, w.ctx)
    assert jobs[-1].status == "done", jobs[-1].error
    s.expire_all()
    report = s.scalars(select(QaReport).where(QaReport.unit_id == w.unit_id)).one()
    verdicts = {v["line_id"]: v["verdict"] for v in report.line_verdicts}
    assert verdicts[change.id] == "missing"
    assert report.budget_approved == latest.approved_budget

    decide_qa(
        s, w.unit_id, report_id=report.id, reviewer_id=w.reviewer.id, passed=False, note="no",
        today=finish, settings=settings, ref=w.ctx.ref,
    )  # fmt: skip
    s.commit()
    rework = s.scalars(select(Task).where(Task.unit_id == w.unit_id, Task.rework)).one()
    assert rework.scope_line_id == change.id and rework.status == "not_started"

    # The daily run a few days later sees the reworked unit in progress.
    models.answer("coordinator", {"highlights": "One unit back in rework.", "watch_units": []})
    summary = daily_run(
        s,
        today=finish + timedelta(days=3),
        notifier=w.ctx.notifier,
        settings=settings,
        holder="h1",
    )
    assert summary is not None
    s.commit()
    assert s.scalars(select(DailySummary)).one().body
