"""End-to-end: one unit from draft to ready_to_lease through the real services and worker (Task 13).

Every model is a ``FakeLlm``. The database is a temporary SQLite file built by the Alembic
migrations, the reference data is the sample inventory and labor rates, and the before photos are
the committed fixtures (with fake GPS that intake strips). Agent runs (assess, plan, daily run, QA)
go through ``enqueue`` and ``run_once`` exactly as the ``reno-worker`` would run them.
"""

import io
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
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
    Approval,
    Baseline,
    DailySummary,
    Issue,
    Job,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import LineVerdict, QaResult, Stage
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import Reference, load_reference
from reno_agents.services.coordination import (
    mark_work_complete,
    record_cost,
    set_task_status,
    sign_po,
)
from reno_agents.services.daily import SUMMARY_SUBJECT
from reno_agents.services.planning import ScopeSelection, decide_am_approval, submit_scope
from reno_agents.services.qa_review import decide_qa
from reno_agents.services.scope_edit import LineEdit, edit_line, line_version
from reno_agents.services.unit_dates import set_ready_by
from reno_agents.services.units import create_unit

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
FIXTURES = REPO / "tests" / "fixtures" / "media"

APPROVED_ON = date(2026, 11, 2)  # a Monday
DAILY_ON = date(2026, 11, 3)
SUBFLOOR_ESTIMATE = Decimal("16000.00")  # alone puts the scope over the 15,000 threshold

EXPECTED_EVENTS = [
    ("draft", "assessor_run", "assessed"),
    ("assessed", "planner_run", "planned"),
    ("planned", "scope_submitted", "awaiting_am_approval"),
    ("awaiting_am_approval", "am_approved", "approved"),
    ("approved", "first_po_signed", "in_progress"),
    ("in_progress", "work_completed", "complete"),
    ("complete", "qa_run", "qa_review"),
    ("qa_review", "qa_passed", "ready_to_lease"),
]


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
    """One FakeLlm per agent module; a test sets the next answers just before each run."""

    fakes: dict[str, FakeLlm] = field(default_factory=dict)

    def answer(self, agent: str, *responses: object) -> FakeLlm:
        fake = self.fakes[agent]
        fake.responses.extend(r if isinstance(r, str) else json.dumps(r) for r in responses)
        return fake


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
        monkeypatch.setattr(module, "build_model", lambda _name, fake=fake: fake)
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


def _drain(
    factory: sessionmaker[Session], ctx: worker.WorkerContext, *, limit: int = 10
) -> list[Job]:
    """Run the worker until the queue is empty; return the jobs it finished, in order."""
    for _ in range(limit):
        if not worker.run_once(factory, ctx, "e2e-worker"):
            break
    with factory() as s:
        return list(s.scalars(select(Job).order_by(Job.created_at)))


def test_unit_lifecycle_end_to_end(settings: Settings, engine: Engine, models: Models) -> None:
    worker.load_handlers()
    assert {"assess_unit", "plan_unit", "daily_run", "qa_unit"} <= set(worker.HANDLERS)

    factory = make_session_factory(engine, lazy=True)  # as reno-worker does
    store = LocalMediaStore(settings.media_root)
    ref: Reference = load_reference(settings)
    notifier = MemoryNotifier()
    clock = [APPROVED_ON]
    ctx = worker.WorkerContext(
        settings=settings, store=store, ref=ref, notifier=notifier, today=lambda: clock[0]
    )
    s = factory()

    # 1. Unit and users (example.com addresses only).
    pm = _user(s, "pm@example.com", ["pm"])
    am = _user(s, "am@example.com", ["asset_manager"])
    reviewer = _user(s, "qa@example.com", ["qa_reviewer"])
    _user(s, "admin@example.com", ["admin"])  # gets the daily summary
    inspector = _user(s, "inspector@example.com", ["field_inspector"])
    unit = create_unit(s, code="E2E-101", label="Sample unit 101", pm_user_id=pm.id)
    unit.qa_user_id = reviewer.id
    unit_id = unit.id
    s.commit()

    # 2. Before media: the GPS-tagged JPEG fixture (kitchen) and a generated bath photo. (The HEIC
    # fixture is the same picture, so intake would deduplicate it against the JPEG.)
    result = ingest_many(
        s,
        store,
        unit_id=unit_id,
        files=[
            ("kitchen.jpg", (FIXTURES / "photo_gps.jpg").read_bytes(), "Kitchen"),
            ("bath.jpg", _photo((90, 110, 130)), "Bath 1"),
        ],
        phase="before",
        uploader_id=inspector.id,
        settings=settings,
    )
    assert result.rejected == []
    kitchen_photo, bath_photo = result.stored
    s.commit()

    # 3. Assessment through the worker: one model call per room batch, then consolidation.
    models.answer(
        "assessor",
        {
            "issues": [
                {
                    "ref": "k1",
                    "room": "Kitchen",
                    "category": "paint",
                    "description": "Scuffed and stained kitchen walls",
                    "severity": "moderate",
                    "est_quantity": "400",
                    "quantity_unit": "sq_ft",
                    "confidence": 0.9,
                    "evidence": [{"media_id": kitchen_photo.id}],
                }
            ]
        },
        {
            "issues": [
                {
                    "ref": "b1",
                    "room": "Bath 1",
                    "category": "structural",
                    "description": "Soft subfloor next to the tub",
                    "severity": "major",
                    "est_quantity": "1",
                    "quantity_unit": "each",
                    "confidence": 0.8,
                    "evidence": [{"media_id": bath_photo.id}],
                }
            ]
        },
    )
    models.answer("assessor", {"groups": []})
    enqueue(s, "assess_unit", unit_id=unit_id, payload={"actor_id": inspector.id})
    s.commit()
    jobs = _drain(factory, ctx)
    assert [(j.kind, j.status) for j in jobs] == [("assess_unit", "done")], jobs[-1].error
    s.expire_all()
    assert s.get(Unit, unit_id).stage == Stage.ASSESSED
    issues = {i.room: i for i in s.scalars(select(Issue).where(Issue.unit_id == unit_id))}
    assert set(issues) == {"Kitchen", "Bath 1"}
    assert models.fakes["assessor"].responses == []

    # 4. Planning through the worker. The model names groups and task codes, never prices.
    models.answer(
        "planner",
        {
            "lines": [
                {
                    "issue_id": issues["Kitchen"].id,
                    "description": "Repaint kitchen walls",
                    "tier": "medium",
                    "substitution_group": "PAINT-INT-WALL",
                    "procurement_note": None,
                    "task_code": "L-PNT-WALL",
                    "measured_qty": "400",
                    "qty_unit": "sq_ft",
                },
                {
                    "issue_id": issues["Bath 1"].id,
                    "description": "Replace soft subfloor section",
                    "tier": "high",
                    "substitution_group": None,
                    "procurement_note": "Subfloor repair by a specialist",
                    "task_code": None,
                    "measured_qty": "1",
                    "qty_unit": "each",
                },
            ]
        },
    )
    enqueue(s, "plan_unit", unit_id=unit_id)
    s.commit()
    jobs = _drain(factory, ctx)
    assert jobs[-1].kind == "plan_unit" and jobs[-1].status == "done", jobs[-1].error
    s.expire_all()
    assert s.get(Unit, unit_id).stage == Stage.PLANNED
    lines = {
        ln.issue_id: ln for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id))
    }
    paint = lines[issues["Kitchen"].id]
    subfloor = lines[issues["Bath 1"].id]
    assert paint.primary_sku is not None and not paint.procurement_needed
    assert paint.total > 0  # priced by code from the sample inventory and labor rates
    assert subfloor.procurement_needed and subfloor.total == 0

    # The model gave the subfloor no labor task, so the PM types its rate (0 counts).
    edit_line(
        s,
        subfloor.id,
        LineEdit(
            description=subfloor.description,
            room=subfloor.room,
            tier=subfloor.tier,
            task_code=None,
            measured_qty=subfloor.measured_qty,
            qty_unit=subfloor.qty_unit,
            supply_install=False,
            sku=None,
            estimate=None,
            labor_rate=Decimal("0"),
            si_price=None,
            included=True,
        ),
        actor_id=pm.id,
        expected=line_version(subfloor),
        ref=ref,
        today=APPROVED_ON,
    )

    # 5. Scope over 15,000 → asset manager approval → baseline and a draft PO.
    stage = submit_scope(
        s,
        unit_id,
        ScopeSelection(
            included_line_ids=frozenset({paint.id, subfloor.id}),
            swaps={},
            estimates={subfloor.id: SUBFLOOR_ESTIMATE},
        ),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=APPROVED_ON,
    )
    assert stage == Stage.AWAITING_AM_APPROVAL
    s.commit()
    stage = decide_am_approval(
        s,
        unit_id,
        approver_id=am.id,
        approve=True,
        note=None,
        today=APPROVED_ON,
        settings=settings,
        ref=ref,
    )
    assert stage == Stage.APPROVED
    s.commit()
    approval = s.scalars(select(Approval).where(Approval.unit_id == unit_id)).one()
    assert approval.decision == "approved" and approval.decided_by == am.id
    baseline = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id)).one()
    s.refresh(paint)
    s.refresh(subfloor)
    assert baseline.version == 1
    assert baseline.approved_budget == paint.total + subfloor.total
    assert baseline.approved_budget > settings.approval_threshold
    pos = list(s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit_id)))
    assert len(pos) == 1 and pos[0].status == "draft"  # the procurement line gets no PO

    # 6. The PM signs the PO → in progress.
    sign_po(s, pos[0].id, pm_id=pm.id, expected_delivery=None)
    s.commit()
    assert s.get(Unit, unit_id).stage == Stage.IN_PROGRESS
    set_ready_by(s, unit_id, date(2027, 6, 30), actor_id=pm.id, today=APPROVED_ON)
    s.commit()

    # The daily run, triggered twice on the same day, sends one summary.
    clock[0] = DAILY_ON
    models.answer(
        "coordinator", {"highlights": "E2E-101 started work on schedule.", "watch_units": []}
    )
    enqueue(s, "daily_run")
    s.commit()
    _drain(factory, ctx)
    enqueue(s, "daily_run")
    s.commit()
    jobs = _drain(factory, ctx)
    assert [j.status for j in jobs if j.kind == "daily_run"] == ["done", "done"]
    s.expire_all()
    assert len(list(s.scalars(select(DailySummary)))) == 1

    # 7. Work done, costs recorded at the approved amounts, after media ingested.
    finish = baseline.planned_finish
    clock[0] = finish
    for task in s.scalars(select(Task).where(Task.unit_id == unit_id)):
        set_task_status(s, task.id, "done", actor_id=pm.id, today=finish)
    for line in (paint, subfloor):
        record_cost(
            s,
            line.id,
            kind="materials",
            amount=line.total,
            invoice_ref=f"INV-{line.id[:8]}",
            actor_id=pm.id,
        )
    after = ingest_many(
        s,
        store,
        unit_id=unit_id,
        files=[
            ("kitchen-after.jpg", _photo((240, 240, 235)), "Kitchen"),
            ("bath-after.jpg", _photo((210, 205, 200)), "Bath 1"),
        ],
        phase="after",
        uploader_id=pm.id,
        settings=settings,
    )
    assert after.rejected == [] and len(after.stored) == 2
    s.commit()

    # 8. Mark complete → the QA job is queued, and the worker moves the unit to qa_review.
    assert mark_work_complete(s, unit_id, pm_id=pm.id, today=finish) == Stage.COMPLETE
    s.commit()
    models.answer(
        "qa",
        {
            "lines": [
                {"line_id": paint.id, "verdict": "done_as_specified", "note": ""},
                {"line_id": subfloor.id, "verdict": "done_as_specified", "note": ""},
            ],
            "photos": [
                {"issue_id": issues["Kitchen"].id, "resolved_as_planned": True, "note": ""},
                {"issue_id": issues["Bath 1"].id, "resolved_as_planned": True, "note": ""},
            ],
            "summary": "Both lines look complete.",
        },
    )
    jobs = _drain(factory, ctx)
    assert jobs[-1].kind == "qa_unit" and jobs[-1].status == "done", jobs[-1].error
    s.expire_all()
    assert s.get(Unit, unit_id).stage == Stage.QA_REVIEW
    report = s.scalars(select(QaReport).where(QaReport.unit_id == unit_id)).one()
    assert report.result == QaResult.PASS_ and report.decision == "pending"
    assert {v["verdict"] for v in report.line_verdicts} == {LineVerdict.DONE_AS_SPECIFIED.value}

    # 9. The QA reviewer passes it → ready to lease.
    stage = decide_qa(
        s,
        unit_id,
        report_id=report.id,
        reviewer_id=reviewer.id,
        passed=True,
        note=None,
        today=finish,
        settings=settings,
        ref=ref,
    )
    assert stage == Stage.READY_TO_LEASE
    s.commit()

    # The whole audit trail, in order.
    events = list(
        s.scalars(select(StageEvent).where(StageEvent.unit_id == unit_id).order_by(StageEvent.at))
    )
    assert [(e.from_stage, e.event, e.to_stage) for e in events] == EXPECTED_EVENTS

    # One daily summary was sent, to the admin only (the worker's outbox step sends it after
    # the run commits); every model answer was used.
    summaries = [m for m in notifier.sent if m.subject == SUMMARY_SUBJECT.format(date=DAILY_ON)]
    assert [m.to for m in summaries] == [("admin@example.com",)]
    assert all(not f.responses for f in models.fakes.values())
    s.close()
