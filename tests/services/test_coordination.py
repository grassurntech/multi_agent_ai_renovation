"""Coordinator services: roadmap, POs, tracking, change requests and hand-off (plan Task 10).

Every number here is computed by code: the schedule by ``build_schedule``, costs by ``line_cost``,
the re-approval rule by ``change_request_needs_asset_manager``. Stage changes go only through
``apply_event``.
"""

import dataclasses
import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import (
    MissingEstimate,
    MissingLaborRate,
    MissingPrice,
    line_cost,
)
from reno_agents.config import Settings
from reno_agents.db.models import (
    Activity,
    Approval,
    Baseline,
    CostEntry,
    Issue,
    Job,
    Media,
    PoLine,
    PurchaseOrder,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Severity, Stage, Tier
from reno_agents.domain.lifecycle import GuardFailed, InvalidTransition
from reno_agents.reference import Reference, load_reference
from reno_agents.services.coordination import (
    ChangeLine,
    apply_change_request,
    decide_change_request,
    link_procurement_line,
    mark_work_complete,
    on_scope_approved,
    record_cost,
    record_invoice,
    set_expected_delivery,
    set_installed_item,
    set_task_status,
    sign_po,
    start_work,
    submit_change_request,
)
from reno_agents.services.planning import ScopeSelection, decide_am_approval, submit_scope
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 11, 30)  # a Monday


# --- fixtures ---------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings read RENO_* variables; keep the developer's shell out of these tests.
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


@pytest.fixture
def ref(settings: Settings) -> Reference:
    return load_reference(settings)


@pytest.fixture
def pm(session: Session) -> User:
    return _user(session, "pm@example.com", ["pm"])


@pytest.fixture
def am(session: Session) -> User:
    return _user(session, "am@example.com", ["asset_manager"])


def _user(s: Session, email: str, roles: list[str]) -> User:
    u = User(email=email, display_name=email.split("@")[0], roles=roles)
    s.add(u)
    s.flush()
    return u


def _issue(s: Session, unit: Unit, *, room: str, category: str = "paint") -> Issue:
    issue = Issue(
        unit_id=unit.id,
        room=room,
        category=category,
        description=f"{category} problem in the {room}",
        severity=Severity.MODERATE.value,
        est_quantity=Decimal("1"),
        quantity_unit="each",
        confidence=0.9,
        source="assessor",
    )
    s.add(issue)
    s.flush()
    return issue


def _line(
    s: Session,
    unit: Unit,
    issue: Issue,
    ref: Reference,
    *,
    group: str | None,
    task: str | None,
    qty: str,
    qty_unit: str = "sq_ft",
) -> ScopeLine:
    """A proposed line priced the way the Planner prices it (the sample data, grade better)."""
    pick = ref.catalog.pick(group, Settings().preferred_grade, TODAY) if group else None
    labor = ref.labor[task] if task else None
    measured = Decimal(qty)
    if pick is None:
        purchase, materials, labor_cost, total = None, Decimal("0"), Decimal("0"), Decimal("0")
    else:
        cost = line_cost(measured, pick.primary, labor)
        purchase, materials, labor_cost, total = (
            cost.purchase_qty,
            cost.materials,
            cost.labor,
            cost.total,
        )
    line = ScopeLine(
        unit_id=unit.id,
        issue_id=issue.id,
        tier=Tier.HIGH.value,
        description=issue.description,
        task_code=task,
        substitution_group=group if pick else None,
        primary_sku=pick.primary.sku if pick else None,
        fallback_skus=[i.sku for i in pick.fallbacks] if pick else [],
        fallback_shortfall=pick.fallback_shortfall if pick else 0,
        measured_qty=measured,
        qty_unit=qty_unit,
        purchase_qty=purchase,
        materials=materials,
        labor=labor_cost,
        total=total,
        procurement_needed=pick is None,
        procurement_note="custom part" if pick is None else None,
        flags=[],
        included=True,
        status="proposed",
        labor_rate=None if task else Decimal("0"),  # submit needs a rate on every line
    )
    s.add(line)
    s.flush()
    return line


@pytest.fixture
def planned(session: Session, unit: Unit, pm: User, ref: Reference) -> dict[str, ScopeLine]:
    """A planned unit (its PM assigned) with five lines over two rooms, plus one spare line.

    | line  | item (supplier)            | total   | trade               | hours |
    |-------|----------------------------|---------|---------------------|-------|
    | paint | PNT-002 (Acme Supply)      | 601.00  | paint               | 8.4   |
    | trim  | PNT-011 (Acme Supply)      | 204.00  | paint               | 3     |
    | dish  | APL-002 (ApplianceHub)     | 679.00  | fixtures_appliances | 2     |
    | floor | FLR-002 (BuildRight Co)    | 1188.00 | flooring            | 8     |
    | odd   | procurement (estimate 500) | 500.00  | repairs             | 1     |
    | spare | PNT-002, not included      | 601.00  | paint               |       |
    """
    unit.pm_user_id = pm.id
    session.flush()
    apply_event(session, unit.id, Event.ASSESSOR_RUN, actor_id=None)
    apply_event(session, unit.id, Event.PLANNER_RUN, actor_id=None)
    kitchen = _issue(session, unit, room="kitchen")
    living = _issue(session, unit, room="living room", category="flooring")
    return {
        "paint": _line(
            session, unit, kitchen, ref, group="PAINT-INT-WALL", task="L-PNT-WALL", qty="420"
        ),
        "trim": _line(
            session, unit, kitchen, ref, group="PAINT-TRIM", task="L-PNT-TRIM", qty="100"
        ),
        "dish": _line(
            session,
            unit,
            kitchen,
            ref,
            group="APPL-DISHWASHER",
            task="L-APPL-INSTALL",
            qty="1",
            qty_unit="each",
        ),
        "floor": _line(session, unit, living, ref, group="FLR-LVP", task="L-FLR-LVP", qty="200"),
        "odd": _line(session, unit, living, ref, group=None, task=None, qty="1", qty_unit="each"),
        "spare": _line(
            session, unit, living, ref, group="PAINT-INT-WALL", task="L-PNT-WALL", qty="420"
        ),
    }


def _selection(planned: dict[str, ScopeLine], *, odd_estimate: str = "500") -> ScopeSelection:
    included = [planned[k] for k in ("paint", "trim", "dish", "floor", "odd")]
    return ScopeSelection(
        included_line_ids=frozenset(ln.id for ln in included),
        swaps={},
        estimates={planned["odd"].id: Decimal(odd_estimate)},
    )


@pytest.fixture
def approved(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> dict[str, ScopeLine]:
    """The planned unit's scope submitted under the threshold: auto-approved on ``TODAY``."""
    stage = submit_scope(
        session,
        unit.id,
        _selection(planned),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.APPROVED
    return planned


@pytest.fixture
def in_progress(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> dict[str, ScopeLine]:
    for po in _pos(session, unit):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS
    unit.ready_by = date(2027, 6, 30)  # work can't be marked complete without it
    session.flush()
    return approved


def _pos(s: Session, unit: Unit) -> list[PurchaseOrder]:
    pos = list(s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)))
    return sorted(pos, key=lambda p: p.supplier)


def _po_lines(s: Session, po: PurchaseOrder) -> list[PoLine]:
    return sorted(s.scalars(select(PoLine).where(PoLine.po_id == po.id)), key=lambda p: p.sku)


def _tasks(s: Session, unit: Unit) -> dict[str, Task]:
    return {t.scope_line_id: t for t in s.scalars(select(Task).where(Task.unit_id == unit.id))}


def _baselines(s: Session, unit: Unit) -> list[Baseline]:
    rows = s.scalars(select(Baseline).where(Baseline.unit_id == unit.id))
    return sorted(rows, key=lambda b: b.version)


def _media(s: Session, unit: Unit, room: str | None, phase: str = "after") -> Media:
    m = Media(
        unit_id=unit.id,
        phase=phase,
        room=room,
        kind="photo",
        mime="image/jpeg",
        storage_key=f"k/{room}/{phase}",
        sha256=f"{room}-{phase}".ljust(64, "0"),
        bytes=10,
    )
    s.add(m)
    s.flush()
    return m


# --- on_scope_approved: lines, tasks, schedule, baseline -----------------------------------------


def test_baseline_budget_equals_included_totals(
    session: Session, unit: Unit, approved: dict[str, ScopeLine]
) -> None:
    [baseline] = _baselines(session, unit)
    assert baseline.version == 1
    # 601 + 204 + 679 + 1188 + 500; the spare line is not included.
    assert baseline.approved_budget == Decimal("3172.00")
    assert baseline.start_on == TODAY
    session.refresh(unit)
    assert unit.approved_on == TODAY
    for key in ("paint", "trim", "dish", "floor", "odd"):
        assert approved[key].status == "approved"
    assert approved["spare"].status == "proposed"


def test_tasks_come_from_labor_rates_and_lead_times(
    session: Session, unit: Unit, approved: dict[str, ScopeLine]
) -> None:
    tasks = _tasks(session, unit)
    assert approved["spare"].id not in tasks
    paint, trim = tasks[approved["paint"].id], tasks[approved["trim"].id]
    dish, floor, odd = (tasks[approved[k].id] for k in ("dish", "floor", "odd"))

    assert (paint.trade, paint.hours, paint.remaining_hours) == (
        "paint",
        Decimal("8.4"),
        Decimal("8.4"),
    )
    assert (trim.trade, trim.hours) == ("paint", Decimal("3"))
    assert (dish.trade, dish.hours) == ("fixtures_appliances", Decimal("2"))
    assert (floor.trade, floor.hours) == ("flooring", Decimal("8"))
    # No labor rate: the repairs trade and the 1-hour minimum.
    assert (odd.trade, odd.hours) == ("repairs", Decimal("1"))
    assert all(t.status == "not_started" for t in tasks.values())

    # Materials ready = approval date + the item's lead time (calendar days).
    assert paint.materials_ready == TODAY + timedelta(days=2)
    assert dish.materials_ready == TODAY + timedelta(days=7)
    assert floor.materials_ready == TODAY + timedelta(days=5)
    assert odd.materials_ready is None


def test_schedule_runs_in_trade_order_from_the_approval_date(
    session: Session, unit: Unit, approved: dict[str, ScopeLine]
) -> None:
    tasks = _tasks(session, unit)
    planned = {
        k: (tasks[approved[k].id].planned_start, tasks[approved[k].id].planned_finish)
        for k in ("odd", "paint", "trim", "floor", "dish")
    }
    assert planned == {
        "odd": (date(2026, 11, 30), date(2026, 11, 30)),  # repairs, Monday
        "paint": (date(2026, 12, 2), date(2026, 12, 3)),  # waits for paint (lead 2)
        "trim": (date(2026, 12, 2), date(2026, 12, 2)),
        "floor": (date(2026, 12, 7), date(2026, 12, 7)),  # lead 5 lands on a Saturday
        "dish": (date(2026, 12, 8), date(2026, 12, 8)),
    }
    [baseline] = _baselines(session, unit)
    assert baseline.planned_finish == date(2026, 12, 8)


def test_one_po_per_supplier_excluding_procurement_lines(
    session: Session, unit: Unit, approved: dict[str, ScopeLine]
) -> None:
    pos = _pos(session, unit)
    assert [p.supplier for p in pos] == ["Acme Supply", "ApplianceHub", "BuildRight Co"]
    assert all(p.status == "draft" and p.signed_by is None for p in pos)
    acme, appliance, build = pos

    lines = _po_lines(session, acme)
    assert [(pl.sku, pl.qty, pl.unit_cost, pl.amount) for pl in lines] == [
        ("PNT-002", 2, Decimal("38.00"), Decimal("76.00")),
        ("PNT-011", 1, Decimal("44.00"), Decimal("44.00")),
    ]
    assert {pl.scope_line_id for pl in lines} == {approved["paint"].id, approved["trim"].id}
    assert acme.total == Decimal("120.00")
    assert [(pl.sku, pl.amount) for pl in _po_lines(session, appliance)] == [
        ("APL-002", Decimal("529.00"))
    ]
    assert [(pl.sku, pl.qty, pl.amount) for pl in _po_lines(session, build)] == [
        ("FLR-002", 11, Decimal("638.00"))
    ]
    all_po_lines = list(session.scalars(select(PoLine)))
    assert approved["odd"].id not in {pl.scope_line_id for pl in all_po_lines}


def test_on_scope_approved_twice_is_refused(
    session: Session,
    unit: Unit,
    approved: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(ValueError, match="already"):
        on_scope_approved(session, unit.id, approved_on=TODAY, settings=settings, ref=ref)
    assert len(_baselines(session, unit)) == 1


def test_on_scope_approved_needs_an_approved_unit(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(ValueError, match="approved"):
        on_scope_approved(session, unit.id, approved_on=TODAY, settings=settings, ref=ref)
    assert _baselines(session, unit) == []


# --- wiring into planning ------------------------------------------------------------------------


def test_am_approval_builds_the_roadmap_on_its_own_day(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    stage = submit_scope(
        session,
        unit.id,
        _selection(planned, odd_estimate="20000"),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.AWAITING_AM_APPROVAL
    assert _baselines(session, unit) == [] and _tasks(session, unit) == {}
    assert planned["paint"].status == "proposed"

    later = date(2026, 12, 3)
    stage = decide_am_approval(
        session,
        unit.id,
        approver_id=am.id,
        approve=True,
        note=None,
        today=later,
        settings=settings,
        ref=ref,
    )
    assert stage is Stage.APPROVED
    [baseline] = _baselines(session, unit)
    assert baseline.start_on == later
    assert baseline.approved_budget == Decimal("22672.00")
    session.refresh(unit)
    assert unit.approved_on == later
    assert planned["paint"].status == "approved"


def test_am_rejection_builds_nothing(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    submit_scope(
        session,
        unit.id,
        _selection(planned, odd_estimate="20000"),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    stage = decide_am_approval(
        session,
        unit.id,
        approver_id=am.id,
        approve=False,
        note="Too much",
        today=TODAY,
        settings=settings,
        ref=ref,
    )
    assert stage is Stage.PLANNED
    assert _baselines(session, unit) == [] and _tasks(session, unit) == {}
    assert _pos(session, unit) == []
    assert planned["paint"].status == "proposed"


# --- signing POs ---------------------------------------------------------------------------------


def _stage_events(s: Session, unit: Unit, event: Event) -> list[StageEvent]:
    return list(
        s.scalars(
            select(StageEvent).where(StageEvent.unit_id == unit.id, StageEvent.event == event.value)
        )
    )


def test_first_signature_moves_to_in_progress_second_does_not_re_apply(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> None:
    first, second, _ = _pos(session, unit)
    po = sign_po(session, first.id, pm_id=pm.id, expected_delivery=None)
    assert po.status == "issued"
    assert po.signed_by == pm.id and po.signed_at is not None
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS

    sign_po(session, second.id, pm_id=pm.id, expected_delivery=None)
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS
    assert len(_stage_events(session, unit, Event.FIRST_PO_SIGNED)) == 1

    with pytest.raises(ValueError, match="draft"):
        sign_po(session, first.id, pm_id=pm.id, expected_delivery=None)


def test_only_unit_pm_can_sign(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User, am: User
) -> None:
    other_pm = _user(session, "pm2@example.com", ["pm"])
    inactive = _user(session, "old-pm@example.com", ["pm"])
    inactive.active = False
    unit.pm_user_id = inactive.id
    session.flush()
    po = _pos(session, unit)[0]
    for signer in (inactive.id,):
        with pytest.raises(PermissionError):
            sign_po(session, po.id, pm_id=signer, expected_delivery=None)
    unit.pm_user_id = pm.id
    session.flush()
    for signer in (other_pm.id, am.id, "no-such-user"):
        with pytest.raises(PermissionError):
            sign_po(session, po.id, pm_id=signer, expected_delivery=None)
    assert po.status == "draft"
    session.refresh(unit)
    assert unit.stage == Stage.APPROVED


def test_signing_with_a_delivery_date_sets_materials_ready(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> None:
    acme = _pos(session, unit)[0]
    delivery = date(2026, 12, 10)
    sign_po(session, acme.id, pm_id=pm.id, expected_delivery=delivery)
    assert acme.expected_delivery == delivery
    tasks = _tasks(session, unit)
    assert tasks[approved["paint"].id].materials_ready == delivery
    assert tasks[approved["trim"].id].materials_ready == delivery
    assert tasks[approved["dish"].id].materials_ready == TODAY + timedelta(days=7)


def test_expected_delivery_only_for_issued_po_and_skips_done_tasks(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> None:
    acme, appliance, _ = _pos(session, unit)
    with pytest.raises(ValueError, match="issued"):
        set_expected_delivery(session, acme.id, date(2026, 12, 9))
    assert acme.expected_delivery is None

    sign_po(session, appliance.id, pm_id=pm.id, expected_delivery=None)
    sign_po(session, acme.id, pm_id=pm.id, expected_delivery=None)
    tasks = _tasks(session, unit)
    set_task_status(session, tasks[approved["trim"].id].id, "done", actor_id=pm.id, today=TODAY)
    set_expected_delivery(session, acme.id, date(2026, 12, 9))
    assert acme.expected_delivery == date(2026, 12, 9)
    assert tasks[approved["paint"].id].materials_ready == date(2026, 12, 9)
    assert tasks[approved["trim"].id].materials_ready == TODAY + timedelta(days=2)


def test_unknown_po_raises_lookup_error(session: Session, pm: User) -> None:
    with pytest.raises(LookupError):
        sign_po(session, "no-such-po", pm_id=pm.id, expected_delivery=None)


# --- costs ---------------------------------------------------------------------------------------


def _costs(s: Session) -> list[CostEntry]:
    return list(s.scalars(select(CostEntry)))


def test_record_cost_stores_cents_and_refuses_bad_amounts(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    entry = record_cost(
        session,
        in_progress["paint"].id,
        kind="materials",
        amount=Decimal("75.999"),
        invoice_ref="INV-1",
        actor_id=pm.id,
    )
    assert entry.amount == Decimal("76.00")
    assert entry.entered_by == pm.id and entry.kind == "materials"
    for bad in (Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity"), Decimal("1e15")):
        with pytest.raises(ValueError):
            record_cost(
                session,
                in_progress["paint"].id,
                kind="materials",
                amount=bad,
                invoice_ref=None,
                actor_id=pm.id,
            )
    with pytest.raises(ValueError, match="kind"):
        record_cost(
            session,
            in_progress["paint"].id,
            kind="travel",
            amount=Decimal("1"),
            invoice_ref=None,
            actor_id=pm.id,
        )
    assert len(_costs(session)) == 1


def test_record_cost_needs_an_approved_line_and_the_units_pm(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    other_pm = _user(session, "pm2@example.com", ["pm"])
    with pytest.raises(PermissionError):
        record_cost(
            session,
            in_progress["paint"].id,
            kind="labor",
            amount=Decimal("10"),
            invoice_ref=None,
            actor_id=other_pm.id,
        )
    with pytest.raises(ValueError, match="approved"):
        record_cost(
            session,
            in_progress["spare"].id,
            kind="labor",
            amount=Decimal("10"),
            invoice_ref=None,
            actor_id=pm.id,
        )
    with pytest.raises(LookupError):
        record_cost(
            session, "nope", kind="labor", amount=Decimal("10"), invoice_ref=None, actor_id=pm.id
        )
    assert _costs(session) == []


def test_invoice_split_must_sum(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    paint, trim = in_progress["paint"], in_progress["trim"]
    with pytest.raises(ValueError, match="sum"):
        record_invoice(
            session,
            invoice_ref="INV-7",
            total=Decimal("120.00"),
            split={paint.id: Decimal("76.00"), trim.id: Decimal("43.99")},
            kind="materials",
            actor_id=pm.id,
        )
    assert _costs(session) == []

    entries = record_invoice(
        session,
        invoice_ref="INV-7",
        total=Decimal("120.00"),
        split={paint.id: Decimal("76.00"), trim.id: Decimal("44.00")},
        kind="materials",
        actor_id=pm.id,
    )
    assert sorted((e.scope_line_id, e.amount) for e in entries) == sorted(
        [(paint.id, Decimal("76.00")), (trim.id, Decimal("44.00"))]
    )
    assert all(e.invoice_ref == "INV-7" for e in entries)

    # The same invoice cannot be recorded twice for the same kind of cost.
    with pytest.raises(ValueError, match="already"):
        record_invoice(
            session,
            invoice_ref="INV-7",
            total=Decimal("120.00"),
            split={paint.id: Decimal("76.00"), trim.id: Decimal("44.00")},
            kind="materials",
            actor_id=pm.id,
        )
    assert len(_costs(session)) == 2


def test_invoice_split_lines_must_share_one_unit(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User, ref: Reference
) -> None:
    other = Unit(code="U-TEST-2", label="Other", pm_user_id=pm.id)
    session.add(other)
    session.flush()
    foreign = _line(
        session,
        other,
        _issue(session, other, room="kitchen"),
        ref,
        group="PAINT-INT-WALL",
        task="L-PNT-WALL",
        qty="10",
    )
    foreign.status = "approved"
    session.flush()
    with pytest.raises(ValueError, match="unit"):
        record_invoice(
            session,
            invoice_ref="INV-8",
            total=Decimal("20"),
            split={in_progress["paint"].id: Decimal("10"), foreign.id: Decimal("10")},
            kind="labor",
            actor_id=pm.id,
        )
    with pytest.raises(ValueError):
        record_invoice(
            session, invoice_ref="INV-9", total=Decimal("0"), split={}, kind="labor", actor_id=pm.id
        )
    assert _costs(session) == []


# --- installed item ------------------------------------------------------------------------------


def test_installed_item_outside_group_requires_change_request(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User, ref: Reference
) -> None:
    paint = in_progress["paint"]
    with pytest.raises(ValueError, match="needs a change request"):
        set_installed_item(session, paint.id, "FLR-002", actor_id=pm.id, today=TODAY, ref=ref)
    # PNT-004 is in the group but expired before today; FLR-004 is not approved at all.
    with pytest.raises(ValueError, match="needs a change request"):
        set_installed_item(session, paint.id, "PNT-004", actor_id=pm.id, today=TODAY, ref=ref)
    with pytest.raises(ValueError, match="needs a change request"):
        set_installed_item(
            session, in_progress["odd"].id, "PNT-001", actor_id=pm.id, today=TODAY, ref=ref
        )
    assert paint.installed_sku is None

    # Any approved item in the same group is fine, fallback or not.
    line = set_installed_item(session, paint.id, "PNT-003", actor_id=pm.id, today=TODAY, ref=ref)
    assert line.installed_sku == "PNT-003"
    with pytest.raises(ValueError, match="approved"):
        set_installed_item(
            session, in_progress["spare"].id, "PNT-001", actor_id=pm.id, today=TODAY, ref=ref
        )


# --- task status ---------------------------------------------------------------------------------


def test_task_status_tracks_blocking_and_completion(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    tasks = _tasks(session, unit)
    paint, trim = tasks[in_progress["paint"].id], tasks[in_progress["trim"].id]

    set_task_status(session, paint.id, "blocked", actor_id=pm.id, today=TODAY)
    assert paint.blocked_since == TODAY
    set_task_status(session, paint.id, "blocked", actor_id=pm.id, today=TODAY + timedelta(days=1))
    assert paint.blocked_since == TODAY  # same blocking episode
    set_task_status(
        session,
        paint.id,
        "in_progress",
        actor_id=pm.id,
        today=TODAY + timedelta(days=2),
        remaining_hours=Decimal("4"),
    )
    assert paint.blocked_since is None and paint.remaining_hours == Decimal("4")

    # One line has two tasks: done only when both are.
    second = Task(
        unit_id=unit.id,
        scope_line_id=in_progress["paint"].id,
        trade="paint",
        hours=Decimal("2"),
        remaining_hours=Decimal("2"),
        planned_start=TODAY,
        planned_finish=TODAY,
        rework=True,
    )
    session.add(second)
    session.flush()
    set_task_status(session, paint.id, "done", actor_id=pm.id, today=date(2026, 12, 4))
    assert paint.done_on == date(2026, 12, 4) and paint.remaining_hours == 0
    assert in_progress["paint"].status == "approved"
    set_task_status(session, second.id, "done", actor_id=pm.id, today=date(2026, 12, 5))
    assert in_progress["paint"].status == "done"

    # Reopening a task reopens its line.
    set_task_status(session, second.id, "in_progress", actor_id=pm.id, today=date(2026, 12, 6))
    assert second.done_on is None
    assert in_progress["paint"].status == "approved"

    set_task_status(session, trim.id, "done", actor_id=pm.id, today=TODAY)
    assert in_progress["trim"].status == "done"


def test_task_status_refuses_bad_input(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> None:
    tasks = _tasks(session, unit)
    paint = tasks[approved["paint"].id]
    with pytest.raises(ValueError, match="in progress"):
        set_task_status(
            session, paint.id, "done", actor_id=pm.id, today=TODAY
        )  # unit is only approved
    for po in _pos(session, unit):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    with pytest.raises(ValueError, match="status"):
        set_task_status(session, paint.id, "finished", actor_id=pm.id, today=TODAY)
    for bad in (Decimal("-1"), Decimal("NaN"), Decimal("100000")):
        with pytest.raises(ValueError):
            set_task_status(
                session, paint.id, "in_progress", actor_id=pm.id, today=TODAY, remaining_hours=bad
            )
    with pytest.raises(LookupError):
        set_task_status(session, "no-such-task", "done", actor_id=pm.id, today=TODAY)
    assert paint.status == "not_started"


# --- change requests -----------------------------------------------------------------------------


def _change(
    *,
    group: str | None = "PAINT-TRIM",
    task: str | None = "L-PNT-TRIM",
    qty: str = "100",
    qty_unit: str = "sq_ft",
    issue_id: str | None = None,
    estimate: Decimal | None = None,
    room: str | None = "kitchen",
) -> ChangeLine:
    return ChangeLine(
        issue_id=issue_id,
        room=room,
        description="Water damage behind the wall",
        substitution_group=group,
        task_code=task,
        measured_qty=Decimal(qty),
        qty_unit=qty_unit,
        tier=Tier.HIGH,
        estimate=estimate,
    )


def _cr_lines(s: Session, unit: Unit) -> list[ScopeLine]:
    return list(
        s.scalars(
            select(ScopeLine).where(
                ScopeLine.unit_id == unit.id, ScopeLine.is_change_request.is_(True)
            )
        )
    )


def test_change_request_under_both_limits_auto_applies_and_rebaselines(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    later = date(2026, 12, 2)
    # +204.00 on 3172.00: under 10 % (317.20) and the total stays under 15,000.
    approval = submit_change_request(
        session, unit.id, [_change()], actor_id=pm.id, settings=settings, ref=ref, today=later
    )
    assert approval.kind == "change_request"
    assert approval.decision == "auto" and approval.decided_by == pm.id
    assert approval.total == Decimal("3376.00")
    assert approval.original_total == Decimal("3172.00")

    v1, v2 = _baselines(session, unit)
    assert (v1.version, v1.approved_budget) == (1, Decimal("3172.00"))
    assert (v2.version, v2.approved_budget) == (2, Decimal("3376.00"))
    assert v2.start_on == v1.start_on

    [cr] = _cr_lines(session, unit)
    assert cr.status == "approved" and cr.approval_id == approval.id
    assert cr.primary_sku == "PNT-011" and cr.total == Decimal("204.00")
    task = _tasks(session, unit)[cr.id]
    assert task.trade == "paint" and task.materials_ready == later + timedelta(days=2)
    # The remaining work is rescheduled from the change's approval date.
    assert all(t.planned_start >= later for t in _tasks(session, unit).values())
    assert v2.planned_finish >= v1.planned_finish
    # Its item gets a new draft PO.
    new_po = [p for p in _pos(session, unit) if p.status == "draft"]
    assert [(p.supplier, p.total) for p in new_po] == [("Acme Supply", Decimal("44.00"))]


def test_change_request_over_pct_needs_am(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    # +1188.00 on 3172.00 is over 10 %, though the total is far under the threshold.
    approval = submit_change_request(
        session,
        unit.id,
        [_change(group="FLR-LVP", task="L-FLR-LVP", qty="200")],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert approval.decision == "pending" and approval.decided_by is None
    assert approval.total == Decimal("4360.00")
    assert len(_baselines(session, unit)) == 1
    [cr] = _cr_lines(session, unit)
    assert cr.status == "proposed" and cr.id not in _tasks(session, unit)

    # Only one change request waits for the asset manager at a time.
    with pytest.raises(ValueError, match="waiting"):
        submit_change_request(
            session, unit.id, [_change()], actor_id=pm.id, settings=settings, ref=ref, today=TODAY
        )
    # The PM cannot approve it, nor apply it before a decision.
    with pytest.raises(PermissionError):
        decide_change_request(
            session,
            approval.id,
            approver_id=pm.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=settings,
            ref=ref,
        )
    with pytest.raises(ValueError, match="not approved"):
        apply_change_request(session, approval.id, approved_on=TODAY, settings=settings, ref=ref)

    baseline = decide_change_request(
        session,
        approval.id,
        approver_id=am.id,
        approve=True,
        note="ok",
        today=TODAY,
        settings=settings,
        ref=ref,
    )
    assert approval.decision == "approved" and approval.decided_by == am.id
    assert baseline is not None and baseline.version == 2
    assert baseline.approved_budget == Decimal("4360.00")
    assert cr.status == "approved"
    with pytest.raises(ValueError, match="already"):
        apply_change_request(session, approval.id, approved_on=TODAY, settings=settings, ref=ref)


def test_change_request_over_threshold_needs_am_and_rejection_applies_nothing(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    approval = submit_change_request(
        session,
        unit.id,
        [
            dataclasses.replace(
                _change(group=None, task=None, qty="1", qty_unit="each", estimate=Decimal("12000")),
                labor_rate=Decimal("0"),
            )
        ],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert approval.decision == "pending"
    baseline = decide_change_request(
        session,
        approval.id,
        approver_id=am.id,
        approve=False,
        note="no",
        today=TODAY,
        settings=settings,
        ref=ref,
    )
    assert baseline is None
    assert approval.decision == "rejected"
    [cr] = _cr_lines(session, unit)
    assert cr.status == "proposed" and cr.included is False
    assert len(_baselines(session, unit)) == 1
    with pytest.raises(ValueError):
        apply_change_request(session, approval.id, approved_on=TODAY, settings=settings, ref=ref)


def test_change_request_is_priced_like_the_planner(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(MissingEstimate):
        submit_change_request(
            session,
            unit.id,
            [_change(group="NO-SUCH-GROUP", task=None, qty="1", qty_unit="each")],
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    with pytest.raises(ValueError, match="estimate"):
        submit_change_request(
            session,
            unit.id,
            [_change(estimate=Decimal("10"))],
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert _cr_lines(session, unit) == []

    submit_change_request(
        session,
        unit.id,
        [
            dataclasses.replace(  # an unknown task has no company rate, so one is typed
                _change(group="paint-trim", task="NO-SUCH-TASK", qty="10", qty_unit="each"),
                labor_rate=Decimal("0"),
            ),
            _change(group="NO-SUCH-GROUP", task="L-DRYWALL", qty="2", estimate=Decimal("50")),
        ],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    trim, odd = sorted(_cr_lines(session, unit), key=lambda ln: ln.procurement_needed)
    assert trim.substitution_group == "PAINT-TRIM" and trim.task_code is None
    assert "unit_mismatch" in trim.flags
    assert trim.total == Decimal("44.00")  # one gallon, no labor
    assert odd.procurement_needed and odd.primary_sku is None
    assert odd.pm_estimate == Decimal("50.00") and odd.total == Decimal("59.00")  # + 2 x 4.50


def test_change_request_checks_actor_stage_and_issue(
    session: Session,
    unit: Unit,
    approved: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(ValueError, match="in progress"):
        submit_change_request(
            session, unit.id, [_change()], actor_id=pm.id, settings=settings, ref=ref, today=TODAY
        )
    for po in _pos(session, unit):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    other_pm = _user(session, "pm2@example.com", ["pm"])
    with pytest.raises(PermissionError):
        submit_change_request(
            session,
            unit.id,
            [_change()],
            actor_id=other_pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    with pytest.raises(ValueError):
        submit_change_request(
            session, unit.id, [], actor_id=pm.id, settings=settings, ref=ref, today=TODAY
        )
    other = Unit(code="U-TEST-2", label="Other")
    session.add(other)
    session.flush()
    foreign_issue = _issue(session, other, room="kitchen")
    with pytest.raises(ValueError, match="issue"):
        submit_change_request(
            session,
            unit.id,
            [_change(issue_id=foreign_issue.id)],
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert _cr_lines(session, unit) == []


# --- hand-off ------------------------------------------------------------------------------------


def test_complete_blocked_until_after_media_for_every_scoped_room(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    _media(session, unit, "kitchen")
    _media(session, unit, "living room", phase="before")
    with pytest.raises(GuardFailed, match="Living"):  # named on intake's room list
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS and unit.completed_on is None

    _media(session, unit, "Living Room ")  # rooms match regardless of case and spacing
    stage = mark_work_complete(session, unit.id, pm_id=pm.id, today=date(2026, 12, 9))
    assert stage is Stage.COMPLETE
    session.refresh(unit)
    assert unit.completed_on == date(2026, 12, 9)


def test_complete_enqueues_qa_job(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    _media(session, unit, "kitchen")
    _media(session, unit, "living room")
    mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    [job] = session.scalars(select(Job).where(Job.unit_id == unit.id))
    assert job.kind == "qa_unit" and job.status == "queued"


def test_complete_needs_the_units_pm_and_in_progress(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> None:
    _media(session, unit, "kitchen")
    _media(session, unit, "living room")
    with pytest.raises(InvalidTransition):
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    for po in _pos(session, unit):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    other_pm = _user(session, "pm2@example.com", ["pm"])
    with pytest.raises(PermissionError):
        mark_work_complete(session, unit.id, pm_id=other_pm.id, today=TODAY)
    assert list(session.scalars(select(Job))) == []
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS


def test_roadmap_lines_belong_to_the_auto_scope_approval(
    session: Session, unit: Unit, approved: dict[str, ScopeLine]
) -> None:
    # The scope approval this roadmap came from is the auto one written by submit_scope.
    [approval] = session.scalars(select(Approval).where(Approval.unit_id == unit.id))
    assert approval.decision == "auto"
    assert {ln.approval_id for k, ln in approved.items() if k != "spare"} == {approval.id}


# --- review follow-ups ---------------------------------------------------------------------------


def test_scope_with_nothing_to_order_can_start_without_a_po(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = planned["odd"]
    selection = ScopeSelection(
        included_line_ids=frozenset({odd.id}), swaps={}, estimates={odd.id: Decimal("100")}
    )
    submit_scope(
        session, unit.id, selection, actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )
    assert _pos(session, unit) == []
    other_pm = _user(session, "pm2@example.com", ["pm"])
    with pytest.raises(PermissionError):
        start_work(session, unit.id, pm_id=other_pm.id)

    assert start_work(session, unit.id, pm_id=pm.id) is Stage.IN_PROGRESS
    [event] = _stage_events(session, unit, Event.FIRST_PO_SIGNED)
    assert event.note == "started with no PO to sign"
    with pytest.raises(InvalidTransition):
        start_work(session, unit.id, pm_id=pm.id)


def test_start_work_refused_while_a_po_exists(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> None:
    with pytest.raises(ValueError, match="PO"):
        start_work(session, unit.id, pm_id=pm.id)
    session.refresh(unit)
    assert unit.stage == Stage.APPROVED


def test_pending_change_request_blocks_completion_and_decision_validates_first(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    approval = submit_change_request(
        session,
        unit.id,
        [_change(group="FLR-LVP", task="L-FLR-LVP", qty="200")],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    _media(session, unit, "kitchen")
    _media(session, unit, "living room")
    with pytest.raises(ValueError, match="change request"):
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS

    # Even if the unit somehow left in_progress, approving writes nothing before it fails.
    unit.stage = Stage.COMPLETE.value
    session.flush()
    with pytest.raises(ValueError, match="in progress"):
        decide_change_request(
            session,
            approval.id,
            approver_id=am.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=settings,
            ref=ref,
        )
    session.refresh(approval)
    assert approval.decision == "pending" and approval.decided_by is None


def test_reopening_a_done_task_restores_its_hours(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    paint = _tasks(session, unit)[in_progress["paint"].id]
    set_task_status(session, paint.id, "done", actor_id=pm.id, today=TODAY)
    set_task_status(session, paint.id, "in_progress", actor_id=pm.id, today=TODAY)
    assert paint.remaining_hours == paint.hours == Decimal("8.4")
    set_task_status(session, paint.id, "done", actor_id=pm.id, today=TODAY)
    set_task_status(
        session, paint.id, "in_progress", actor_id=pm.id, today=TODAY, remaining_hours=Decimal("2")
    )
    assert paint.remaining_hours == Decimal("2")


def test_remaining_hours_stay_schedulable(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    paint = _tasks(session, unit)[in_progress["paint"].id]
    with pytest.raises(ValueError):
        set_task_status(
            session,
            paint.id,
            "in_progress",
            actor_id=pm.id,
            today=TODAY,
            remaining_hours=Decimal("10000.01"),
        )
    set_task_status(
        session,
        paint.id,
        "in_progress",
        actor_id=pm.id,
        today=TODAY,
        remaining_hours=Decimal("10000"),
    )
    # The largest accepted value still lets a change request re-schedule the work.
    submit_change_request(
        session, unit.id, [_change()], actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )
    assert len(_baselines(session, unit)) == 2


# --- Phase 3 Task 3: actors, stage gates, approved prices, rooms, linking (TD-013, TD-014) ------


def _activity(s: Session, unit: Unit) -> list[Activity]:
    """The unit's activity since the scope was submitted (which logs what it left out)."""
    rows = s.scalars(
        select(Activity).where(
            Activity.unit_id == unit.id, Activity.action != "scope_lines_included"
        )
    )
    return sorted(rows, key=lambda a: (a.at, a.id))


def test_installed_item_needs_unit_pm_and_is_logged(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User, ref: Reference
) -> None:
    paint = in_progress["paint"]
    other_pm = _user(session, "pm2@example.com", ["pm"])
    am = _user(session, "am@example.com", ["asset_manager"])
    for actor in (other_pm.id, am.id, "no-such-user"):
        with pytest.raises(PermissionError):
            set_installed_item(session, paint.id, "PNT-003", actor_id=actor, today=TODAY, ref=ref)
    assert paint.installed_sku is None
    assert _activity(session, unit) == []

    set_installed_item(session, paint.id, "PNT-003", actor_id=pm.id, today=TODAY, ref=ref)
    [row] = _activity(session, unit)
    assert (row.actor_user_id, row.action) == (pm.id, "installed_item_set")
    assert row.detail == {"scope_line_id": paint.id, "sku": "PNT-003", "previous_sku": None}


def test_task_status_needs_unit_pm_and_is_logged(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    task = _tasks(session, unit)[in_progress["paint"].id]
    other_pm = _user(session, "pm2@example.com", ["pm"])
    for actor in (other_pm.id, "no-such-user"):
        with pytest.raises(PermissionError):
            set_task_status(session, task.id, "done", actor_id=actor, today=TODAY)
    assert task.status == "not_started"
    assert _activity(session, unit) == []

    set_task_status(
        session, task.id, "in_progress", actor_id=pm.id, today=TODAY, remaining_hours=Decimal("4")
    )
    set_task_status(session, task.id, "done", actor_id=pm.id, today=TODAY)
    first, second = _activity(session, unit)
    assert (first.actor_user_id, first.action) == (pm.id, "task_status_set")
    assert first.detail == {
        "task_id": task.id,
        "status": "in_progress",
        "previous_status": "not_started",
        "remaining_hours": "4.000000",
    }
    assert second.detail["status"] == "done" and second.detail["previous_status"] == "in_progress"


def test_remaining_hours_over_the_cap_are_refused_not_clamped(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    task = _tasks(session, unit)[in_progress["paint"].id]
    with pytest.raises(ValueError, match="10000"):
        set_task_status(
            session,
            task.id,
            "in_progress",
            actor_id=pm.id,
            today=TODAY,
            remaining_hours=Decimal("10001"),
        )
    assert task.remaining_hours == task.hours and task.status == "not_started"


def test_cost_refused_after_ready_to_lease(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    paint = in_progress["paint"]

    def cost() -> CostEntry:
        return record_cost(
            session, paint.id, kind="labor", amount=Decimal("10"), invoice_ref=None, actor_id=pm.id
        )

    def invoice(ref_text: str) -> list[CostEntry]:
        return record_invoice(
            session,
            invoice_ref=ref_text,
            total=Decimal("10"),
            split={paint.id: Decimal("10")},
            kind="materials",
            actor_id=pm.id,
        )

    for stage in (Stage.READY_TO_LEASE, Stage.QA_REVIEW, Stage.APPROVED):
        unit.stage = stage.value
        session.flush()
        with pytest.raises(ValueError, match=stage.value):
            cost()
        with pytest.raises(ValueError, match=stage.value):
            invoice("INV-LATE")
    assert _costs(session) == []

    # A late invoice while the unit is complete (waiting for QA) is still accepted.
    unit.stage = Stage.COMPLETE.value
    session.flush()
    cost()
    invoice("INV-1")
    assert len(_costs(session)) == 2


def _repriced(ref: Reference, sku: str, unit_cost: str) -> Reference:
    items = [
        item.model_copy(update={"unit_cost": Decimal(unit_cost)}) if item.sku == sku else item
        for item in ref.catalog.active(date.min)
    ]
    return dataclasses.replace(ref, catalog=type(ref.catalog)(items))


def test_po_uses_approved_line_price_after_inventory_price_change(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    strict = settings.model_copy(update={"approval_threshold": Decimal("1000")})
    stage = submit_scope(
        session, unit.id, _selection(planned), actor_id=pm.id, settings=strict, ref=ref, today=TODAY
    )
    assert stage is Stage.AWAITING_AM_APPROVAL
    paint = planned["paint"]
    approved_materials = paint.materials  # 2 gallons x 38.00
    assert approved_materials == Decimal("76.00")

    # PNT-002's price goes up before the asset manager decides.
    later = _repriced(ref, "PNT-002", "99.00")
    decide_am_approval(
        session,
        unit.id,
        approver_id=am.id,
        approve=True,
        note=None,
        today=TODAY,
        settings=strict,
        ref=later,
    )
    acme = next(p for p in _pos(session, unit) if p.supplier == "Acme Supply")
    by_sku = {pl.sku: pl for pl in _po_lines(session, acme)}
    assert by_sku["PNT-002"].amount == approved_materials
    assert by_sku["PNT-002"].unit_cost == Decimal("38.00")
    assert acme.total == approved_materials + planned["trim"].materials


def test_change_line_without_issue_needs_room_and_after_media(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    for bad in (None, "", "   "):
        with pytest.raises(ValueError, match="room"):
            submit_change_request(
                session,
                unit.id,
                [_change(room=bad)],
                actor_id=pm.id,
                settings=settings,
                ref=ref,
                today=TODAY,
            )
    assert _cr_lines(session, unit) == []

    kitchen_issue = in_progress["paint"].issue_id
    submit_change_request(
        session,
        unit.id,
        [  # small enough to apply at once (under 10 % of the baseline)
            _change(room="  bath 1 ", qty="10"),
            _change(issue_id=kitchen_issue, room=None, qty="10"),
        ],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    rooms = sorted(line.room or "" for line in _cr_lines(session, unit))
    assert rooms == ["Bath 1", "Kitchen"]  # normalised; an issue's line takes the issue's room

    _media(session, unit, "Kitchen")
    _media(session, unit, "Living")
    with pytest.raises(GuardFailed, match="Bath 1"):
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    _media(session, unit, "Bath 1")
    assert mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY) is Stage.COMPLETE


def test_link_procurement_line_drafts_po_and_sets_materials_ready(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd, paint = in_progress["odd"], in_progress["paint"]
    assert odd.procurement_needed and odd.pm_estimate == Decimal("500.00")
    other_pm = _user(session, "pm2@example.com", ["pm"])
    with pytest.raises(PermissionError):
        link_procurement_line(
            session, odd.id, "APL-002", actor_id=other_pm.id, today=TODAY, ref=ref,
            settings=settings,
        )  # fmt: skip
    with pytest.raises(ValueError, match="procurement"):
        link_procurement_line(
            session, paint.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    for inactive in ("PNT-004", "NOT-A-SKU"):  # expired before TODAY; unknown
        with pytest.raises(ValueError, match="active"):
            link_procurement_line(
                session, odd.id, inactive, actor_id=pm.id, today=TODAY, ref=ref, settings=settings
            )
    pos_before = {p.id for p in _pos(session, unit)}

    later = TODAY + timedelta(days=3)
    line = link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=later, ref=ref, settings=settings
    )
    assert line is odd
    assert (odd.primary_sku, odd.substitution_group) == ("APL-002", "APPL-DISHWASHER")
    assert odd.procurement_needed is False and odd.fallback_skus == []
    assert (odd.purchase_qty, odd.materials, odd.total) == (1, Decimal("529.00"), Decimal("529.00"))
    assert odd.pm_estimate == Decimal("500.00")  # kept: the flag records the difference
    assert "estimate_changed" in odd.flags

    [po] = [p for p in _pos(session, unit) if p.id not in pos_before]
    assert (po.supplier, po.status, po.total) == ("ApplianceHub", "draft", Decimal("529.00"))
    [po_line] = _po_lines(session, po)
    assert (po_line.scope_line_id, po_line.sku, po_line.qty) == (odd.id, "APL-002", 1)
    assert _tasks(session, unit)[odd.id].materials_ready == later + timedelta(days=7)

    [row] = [a for a in _activity(session, unit) if a.action == "procurement_line_linked"]
    assert row.actor_user_id == pm.id
    assert row.detail["sku"] == "APL-002" and row.detail["difference"] == "29.00"

    with pytest.raises(ValueError, match="procurement"):  # already linked
        link_procurement_line(
            session, odd.id, "APL-001", actor_id=pm.id, today=later, ref=ref, settings=settings
        )


def test_link_procurement_line_before_submission_only_reprices(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = planned["odd"]
    link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
    )
    assert odd.primary_sku == "APL-002" and odd.total == Decimal("529.00")
    assert "estimate_changed" not in odd.flags  # no PM estimate yet
    assert _pos(session, unit) == [] and _tasks(session, unit) == {}
    # It is now priced from inventory: submitting it needs no estimate.
    selection = ScopeSelection(included_line_ids=frozenset({odd.id}), swaps={}, estimates={})
    stage = submit_scope(
        session, unit.id, selection, actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )
    assert stage is Stage.APPROVED
    [po] = _pos(session, unit)
    assert po.supplier == "ApplianceHub"


@pytest.mark.parametrize(
    "typed, expected", [(False, "company rate"), (True, "the line's own rate")]
)
def test_link_before_submission_takes_the_rate_in_force_unless_one_was_typed(
    session: Session,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
    typed: bool,
    expected: str,
) -> None:
    odd = planned["odd"]
    odd.task_code = "L-APPL-INSTALL"
    odd.labor_rate, odd.labor_rate_overridden = Decimal("12"), typed  # stored when planned
    session.flush()
    company = ref.labor["L-APPL-INSTALL"].rate
    assert company != Decimal("12")

    link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
    )

    rate = Decimal("12") if typed else company
    assert (odd.labor_rate, odd.labor_rate_overridden) == (rate, typed), expected
    assert odd.labor == (rate * odd.measured_qty).quantize(Decimal("0.01"))


def test_link_procurement_line_refused_while_awaiting_approval(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    strict = settings.model_copy(update={"approval_threshold": Decimal("1000")})
    submit_scope(
        session, unit.id, _selection(planned), actor_id=pm.id, settings=strict, ref=ref, today=TODAY
    )
    odd = planned["odd"]
    with pytest.raises(ValueError, match="awaiting_am_approval"):
        link_procurement_line(
            session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    assert odd.procurement_needed and odd.total == Decimal("500.00")


def _huge_paint_line(session: Session, unit: Unit, ref: Reference) -> ScopeLine:
    issue = _issue(session, unit, room="Bedroom 1")
    # 2,000 sq ft x 0.02 h = 40 h: 4,000 working days at 0.01 h a day, over the schedule's limit.
    return _line(session, unit, issue, ref, group="PAINT-INT-WALL", task="L-PNT-WALL", qty="2000")


def test_impossible_schedule_refused_before_approval_written(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    huge = _huge_paint_line(session, unit, ref)
    slow = settings.model_copy(update={"hours_per_day": Decimal("0.01")})
    selection = ScopeSelection(included_line_ids=frozenset({huge.id}), swaps={}, estimates={})
    with pytest.raises(ValueError, match="working days"):
        submit_scope(
            session, unit.id, selection, actor_id=pm.id, settings=slow, ref=ref, today=TODAY
        )
    session.refresh(unit)
    assert unit.stage == Stage.PLANNED
    assert list(session.scalars(select(Approval))) == []
    assert _stage_events(session, unit, Event.SCOPE_SUBMITTED) == []
    assert huge.approval_id is None

    # Over the threshold it waits for the asset manager; the schedule is checked again then.
    strict = settings.model_copy(update={"approval_threshold": Decimal("1000")})
    submit_scope(session, unit.id, selection, actor_id=pm.id, settings=strict, ref=ref, today=TODAY)
    [approval] = session.scalars(select(Approval))
    with pytest.raises(ValueError, match="working days"):
        decide_am_approval(
            session,
            unit.id,
            approver_id=am.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=strict.model_copy(update={"hours_per_day": Decimal("0.01")}),
            ref=ref,
        )
    session.refresh(unit)
    assert unit.stage == Stage.AWAITING_AM_APPROVAL
    assert approval.decision == "pending" and approval.decided_by is None
    assert _stage_events(session, unit, Event.AM_APPROVED) == []


def test_impossible_change_request_schedule_refused_before_approval_written(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    slow = settings.model_copy(update={"hours_per_day": Decimal("0.01")})
    with pytest.raises(ValueError, match="working days"):
        submit_change_request(
            session,
            unit.id,
            [_change(group="PAINT-INT-WALL", task="L-PNT-WALL", qty="2000")],
            actor_id=pm.id,
            settings=slow,
            ref=ref,
            today=TODAY,
        )
    kinds = {a.kind for a in session.scalars(select(Approval))}
    assert kinds == {"scope"}
    assert _cr_lines(session, unit) == []
    assert len(_baselines(session, unit)) == 1


# --- Task 3 review follow-ups --------------------------------------------------------------------


def test_link_over_the_change_limit_is_refused(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    # A lowball estimate of 1.00 is auto-approved (baseline 2673.00); the real item costs 529.00.
    # +528.00 is over 10 % of the baseline, so it needs the asset manager like a change request.
    submit_scope(
        session,
        unit.id,
        _selection(planned, odd_estimate="1"),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    odd = planned["odd"]
    pos_before = len(_pos(session, unit))
    with pytest.raises(ValueError, match="asset manager"):
        link_procurement_line(
            session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    assert odd.procurement_needed and odd.total == Decimal("1.00")
    assert len(_baselines(session, unit)) == 1
    assert len(_pos(session, unit)) == pos_before
    assert _activity(session, unit) == []


def test_link_while_approved_at_the_estimate_drafts_a_po_without_the_flag(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    submit_scope(
        session,
        unit.id,
        _selection(planned, odd_estimate="529"),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    session.refresh(unit)
    assert unit.stage == Stage.APPROVED
    odd = planned["odd"]
    link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
    )
    assert "estimate_changed" not in odd.flags
    drafts = [p for p in _pos(session, unit) if p.supplier == "ApplianceHub"]
    assert len(drafts) == 2  # the dishwasher's PO and the linked line's own
    assert _tasks(session, unit)[odd.id].materials_ready == TODAY + timedelta(days=7)


def test_link_refuses_an_item_measured_in_another_unit(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = in_progress["odd"]  # measured "each"; FLR-002 covers sq_ft
    with pytest.raises(ValueError, match="unit"):
        link_procurement_line(
            session, odd.id, "FLR-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    assert odd.procurement_needed


def test_link_refuses_a_total_too_large_to_store(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = planned["odd"]
    odd.measured_qty = Decimal("10000000")
    session.flush()
    pricey = _repriced(ref, "APL-002", "1000000")
    with pytest.raises(ValueError, match="too large"):
        link_procurement_line(
            session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=pricey, settings=settings
        )
    assert odd.procurement_needed and odd.primary_sku is None


def test_impossible_schedule_refused_before_change_decision_written(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    approval = submit_change_request(
        session,
        unit.id,
        [_change(group="PAINT-INT-WALL", task="L-PNT-WALL", qty="2000")],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert approval.decision == "pending"
    with pytest.raises(ValueError, match="working days"):
        decide_change_request(
            session,
            approval.id,
            approver_id=am.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=settings.model_copy(update={"hours_per_day": Decimal("0.01")}),
            ref=ref,
        )
    assert approval.decision == "pending" and approval.decided_by is None
    assert len(_baselines(session, unit)) == 1
    [cr] = _cr_lines(session, unit)
    assert cr.status == "proposed"


def test_change_line_with_no_issue_and_no_room_needs_other_after_media(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    submit_change_request(
        session,
        unit.id,
        [_change(room="Bath 1", qty="10")],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    [cr] = _cr_lines(session, unit)
    cr.room = None  # a change line stored before migration 0003, which back-fills from issues
    session.flush()
    _media(session, unit, "Kitchen")
    _media(session, unit, "Living")
    with pytest.raises(GuardFailed, match="Other"):
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)


def test_task_status_refuses_an_inactive_pm(
    session: Session, unit: Unit, in_progress: dict[str, ScopeLine], pm: User
) -> None:
    task = _tasks(session, unit)[in_progress["paint"].id]
    pm.active = False
    session.flush()
    with pytest.raises(PermissionError):
        set_task_status(session, task.id, "done", actor_id=pm.id, today=TODAY)
    assert task.status == "not_started"


def test_allowed_link_rebaselines_so_a_later_change_request_counts_it(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    submit_scope(
        session,
        unit.id,
        _selection(planned, odd_estimate="300"),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    for po in _pos(session, unit):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    later = TODAY + timedelta(days=1)
    # +229.00 on 2972.00 (7.7 %) is within the limit: allowed, and it becomes baseline v2.
    link_procurement_line(
        session, planned["odd"].id, "APL-002", actor_id=pm.id, today=later, ref=ref,
        settings=settings,
    )  # fmt: skip
    v1, v2 = _baselines(session, unit)
    assert (v1.approved_budget, v2.approved_budget) == (Decimal("2972.00"), Decimal("3201.00"))
    assert (v2.start_on, v2.planned_finish) == (v1.start_on, v1.planned_finish)
    # +204.00 more is 14.6 % over v1 in all: the change request waits for the asset manager.
    approval = submit_change_request(
        session, unit.id, [_change()], actor_id=pm.id, settings=settings, ref=ref, today=later
    )
    assert approval.decision == "pending" and approval.total == Decimal("3405.00")


def test_linking_on_a_planned_unit_keeps_the_lines_rate_and_marks_it_touched(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = planned["odd"]
    odd.labor_rate, odd.labor_rate_overridden = Decimal("40"), True
    session.flush()

    link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
    )

    assert (odd.labor, odd.total) == (Decimal("40"), Decimal("569"))
    assert odd.edited_by == pm.id and odd.edited_at is not None  # a Planner re-run keeps it


# --- supply-and-install lines, own labor rates and the unit budget (batch 3) --------------------


def _si_change(price: str | None = "150") -> ChangeLine:
    return dataclasses.replace(
        _change(group=None, task=None, qty="1", qty_unit="each"),
        supply_install=True,
        si_price=Decimal(price) if price is not None else None,
    )


def test_change_request_si_line_priced_and_no_po(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(MissingPrice):
        submit_change_request(
            session,
            unit.id,
            [_si_change(None)],
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert _cr_lines(session, unit) == []
    orders = len(_pos(session, unit))

    approval = submit_change_request(
        session, unit.id, [_si_change()], actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )

    assert (approval.decision, approval.total) == ("auto", Decimal("3322.00"))
    [line] = _cr_lines(session, unit)
    assert (line.supply_install, line.si_price, line.status) == (True, Decimal("150"), "approved")
    assert (line.materials, line.labor, line.total) == (
        Decimal("150"),
        Decimal("0"),
        Decimal("150"),
    )
    assert (line.primary_sku, line.purchase_qty, line.procurement_needed) == (None, None, False)
    assert len(_pos(session, unit)) == orders


def test_change_request_custom_rate(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    no_task = _change(group=None, task=None, qty="1", qty_unit="each", estimate=Decimal("50"))
    with pytest.raises(MissingLaborRate):
        submit_change_request(
            session, unit.id, [no_task], actor_id=pm.id, settings=settings, ref=ref, today=TODAY
        )
    assert _cr_lines(session, unit) == []

    submit_change_request(
        session,
        unit.id,
        [
            dataclasses.replace(_change(), labor_rate=Decimal("2")),  # 100 sq ft, company 1.60
            dataclasses.replace(no_task, labor_rate=Decimal("0")),  # a typed 0 counts
        ],
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )

    lines = {line.primary_sku: line for line in _cr_lines(session, unit)}
    own = lines["PNT-011"]
    assert (own.labor_rate, own.labor_rate_overridden) == (Decimal("2"), True)
    assert (own.materials, own.labor, own.total) == (Decimal("44"), Decimal("200"), Decimal("244"))
    free = lines[None]
    assert (free.labor_rate, free.labor, free.total) == (Decimal("0"), Decimal("0"), Decimal("50"))


def test_change_request_over_budget_goes_to_am_every_time(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    unit.budget = Decimal("1000")  # the approved 3172.00 is already over it
    session.flush()
    for _ in range(2):  # an approval does not buy the next request a pass
        approval = submit_change_request(
            session,
            unit.id,
            [_si_change("10")],
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
        assert approval.decision == "pending"
        assert approval.budget == Decimal("1000")
        decide_change_request(
            session,
            approval.id,
            approver_id=am.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=settings,
            ref=ref,
        )


def test_si_line_never_on_a_po(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    dish = planned["dish"]
    dish.supply_install, dish.si_price = True, Decimal("900")
    dish.primary_sku = dish.substitution_group = dish.purchase_qty = None
    dish.fallback_skus = []
    dish.materials, dish.labor, dish.total = Decimal("900"), Decimal("0"), Decimal("900")
    session.flush()

    submit_scope(
        session,
        unit.id,
        _selection(planned),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )

    ordered = {item.scope_line_id for po in _pos(session, unit) for item in _po_lines(session, po)}
    assert planned["paint"].id in ordered
    assert dish.id not in ordered
    assert dish.total == Decimal("900")


def test_link_that_would_go_over_the_budget_is_refused(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    unit.budget = Decimal("3180")  # 3172.00 is approved; the item adds 29.00
    session.flush()
    odd = in_progress["odd"]
    with pytest.raises(ValueError, match="approval"):
        link_procurement_line(
            session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    assert odd.procurement_needed and odd.total == Decimal("500")
