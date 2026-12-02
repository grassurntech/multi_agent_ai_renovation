"""P3 functional QA (core): planning, coordination, assessment and QA services (Tasks 3 and 6).

Real services on an in-memory database with the sample reference data. Tests that pin an open
bug are strict xfail with a ``P3QA-FCORE-<n>`` reason.
"""

import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import line_cost
from reno_agents.config import Settings
from reno_agents.db.models import (
    Activity,
    Baseline,
    CostEntry,
    Issue,
    Media,
    PoLine,
    PurchaseOrder,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Severity, Stage, Tier
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.reference import Reference, load_reference
from reno_agents.services import qa_review
from reno_agents.services.assessment import edit_issue
from reno_agents.services.coordination import (
    ChangeLine,
    link_procurement_line,
    mark_work_complete,
    record_cost,
    set_installed_item,
    set_task_status,
    sign_po,
    submit_change_request,
)
from reno_agents.services.planning import ScopeSelection, submit_scope
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 11, 30)  # a Monday


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _user(s: Session, email: str, roles: list[str]) -> User:
    u = User(email=email, display_name=email.split("@")[0], roles=roles)
    s.add(u)
    s.flush()
    return u


@pytest.fixture
def pm(session: Session) -> User:
    return _user(session, "pm@example.com", ["pm"])


def _issue(s: Session, unit: Unit, room: str, category: str = "paint") -> Issue:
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
    qty_unit: str,
) -> ScopeLine:
    """A proposed line priced as the Planner prices it (procurement lines: all zero)."""
    pick = ref.catalog.pick(group, Settings().preferred_grade, TODAY) if group else None
    labor = ref.labor[task] if task else None
    measured = Decimal(qty)
    cost = line_cost(measured, pick.primary, labor) if pick else None
    line = ScopeLine(
        unit_id=unit.id,
        issue_id=issue.id,
        room=issue.room,
        tier=Tier.HIGH.value,
        description=issue.description,
        task_code=task,
        substitution_group=group if pick else None,
        primary_sku=pick.primary.sku if pick else None,
        fallback_skus=[i.sku for i in pick.fallbacks] if pick else [],
        fallback_shortfall=pick.fallback_shortfall if pick else 0,
        measured_qty=measured,
        qty_unit=qty_unit,
        purchase_qty=cost.purchase_qty if cost else None,
        materials=cost.materials if cost else Decimal("0"),
        labor=cost.labor if cost else Decimal("0"),
        total=cost.total if cost else Decimal("0"),
        procurement_needed=pick is None,
        procurement_note="custom part" if pick is None else None,
        flags=[],
        included=True,
        status="proposed",
    )
    s.add(line)
    s.flush()
    return line


@pytest.fixture
def planned(session: Session, unit: Unit, pm: User, ref: Reference) -> dict[str, ScopeLine]:
    """A planned unit: a priced paint line (Kitchen) and a procurement-needed line with a labor
    rate (Living, task L-APPL-INSTALL at 150.00 each)."""
    unit.pm_user_id = pm.id
    session.flush()
    apply_event(session, unit.id, Event.ASSESSOR_RUN, actor_id=None)
    apply_event(session, unit.id, Event.PLANNER_RUN, actor_id=None)
    kitchen = _issue(session, unit, "Kitchen")
    living = _issue(session, unit, "Living", category="appliance")
    return {
        "paint": _line(
            session, unit, kitchen, ref, group="PAINT-INT-WALL", task="L-PNT-WALL", qty="420",
            qty_unit="sq_ft",
        ),
        "odd": _line(
            session, unit, living, ref, group=None, task="L-APPL-INSTALL", qty="1",
            qty_unit="each",
        ),
    }  # fmt: skip


@pytest.fixture
def approved(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> dict[str, ScopeLine]:
    selection = ScopeSelection(
        included_line_ids=frozenset(ln.id for ln in planned.values()),
        swaps={},
        estimates={planned["odd"].id: Decimal("500")},
    )
    stage = submit_scope(
        session, unit.id, selection, actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )
    assert stage is Stage.APPROVED
    return planned


@pytest.fixture
def in_progress(
    session: Session, unit: Unit, approved: dict[str, ScopeLine], pm: User
) -> dict[str, ScopeLine]:
    for po in session.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    session.refresh(unit)
    assert unit.stage == Stage.IN_PROGRESS
    return approved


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


# --- Task 3: link_procurement_line --------------------------------------------------------------


def test_procurement_line_labor_is_priced_at_submission(approved: dict[str, ScopeLine]) -> None:
    odd = approved["odd"]
    assert (odd.materials, odd.labor, odd.total) == (
        Decimal("500.00"),
        Decimal("150.00"),
        Decimal("650.00"),
    )


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-1: link_procurement_line re-prices the approved line's labor from the "
    "current labor rates (a dropped task code zeroes it), not only its materials",
)
def test_link_keeps_the_approved_labor_after_a_labor_upload(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = in_progress["odd"]
    # An admin uploads a labor file without L-APPL-INSTALL (or with another rate) after approval.
    new_ref = replace(ref, labor={k: v for k, v in ref.labor.items() if k != "L-APPL-INSTALL"})
    link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=new_ref, settings=settings
    )
    # The plan: "sets primary_sku, recomputes materials with line_cost". The approved labor
    # stays what the scope was approved at.
    assert odd.labor == Decimal("150.00")
    assert odd.total == Decimal("679.00")


def test_link_on_in_progress_unit_rebaselines_drafts_po_and_logs(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    odd = in_progress["odd"]
    before = sorted(
        session.scalars(select(Baseline).where(Baseline.unit_id == unit.id)),
        key=lambda b: b.version,
    )
    line = link_procurement_line(
        session, odd.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
    )
    assert line.procurement_needed is False and line.primary_sku == "APL-002"
    after = sorted(
        session.scalars(select(Baseline).where(Baseline.unit_id == unit.id)),
        key=lambda b: b.version,
    )
    assert len(after) == len(before) + 1
    live = sum(
        (
            ln.total
            for ln in session.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id))
            if ln.included and ln.status in ("approved", "done")
        ),
        Decimal("0"),
    )
    assert after[-1].approved_budget == live
    assert after[-1].planned_finish == before[-1].planned_finish
    po_lines = list(session.scalars(select(PoLine).where(PoLine.scope_line_id == odd.id)))
    assert len(po_lines) == 1 and po_lines[0].amount == odd.materials
    [act] = [
        a
        for a in session.scalars(select(Activity).where(Activity.unit_id == unit.id))
        if a.action == "procurement_line_linked"
    ]
    assert act.actor_user_id == pm.id


def test_link_refused_once_qa_or_lease_stage(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    _media(session, unit, "Kitchen")
    _media(session, unit, "Living")
    assert mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY) is Stage.COMPLETE
    with pytest.raises(ValueError, match="cannot be linked while the unit is complete"):
        link_procurement_line(
            session, in_progress["odd"].id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref,
            settings=settings,
        )  # fmt: skip


def test_link_unknown_line_and_non_string_sku(
    session: Session,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(LookupError):
        link_procurement_line(
            session, "nope", "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    with pytest.raises(ValueError, match="active approved item"):
        link_procurement_line(
            session, in_progress["odd"].id, None,  # type: ignore[arg-type]
            actor_id=pm.id, today=TODAY, ref=ref, settings=settings,
        )  # fmt: skip


def test_link_unit_mismatch_refused(
    session: Session,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    with pytest.raises(ValueError, match="covers"):
        link_procurement_line(
            session, in_progress["odd"].id, "PNT-002", actor_id=pm.id, today=TODAY, ref=ref,
            settings=settings,
        )  # fmt: skip


def test_link_line_status_must_match_the_stage(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    living = session.get(Issue, in_progress["odd"].issue_id)
    assert living is not None
    stray = _line(
        session, unit, living, ref, group=None, task=None, qty="1", qty_unit="each"
    )  # proposed, never approved
    with pytest.raises(ValueError, match="not an approved line"):
        link_procurement_line(
            session, stray.id, "APL-002", actor_id=pm.id, today=TODAY, ref=ref, settings=settings
        )
    assert stray.procurement_needed and stray.primary_sku is None


# --- Task 3: stage gates, PM-only actions, activity rows -------------------------------------


@pytest.mark.parametrize(
    ("stage", "ok"),
    [
        (Stage.APPROVED, False),
        (Stage.IN_PROGRESS, True),
        (Stage.COMPLETE, True),
        (Stage.QA_REVIEW, False),
        (Stage.READY_TO_LEASE, False),
    ],
)
def test_record_cost_stage_gate(
    session: Session,
    unit: Unit,
    approved: dict[str, ScopeLine],
    pm: User,
    stage: Stage,
    ok: bool,
) -> None:
    unit.stage = stage.value  # test set-up only: the gate reads the stored stage
    session.flush()
    call = lambda: record_cost(  # noqa: E731
        session, approved["paint"].id, kind="materials", amount=Decimal("10"),
        invoice_ref=None, actor_id=pm.id,
    )  # fmt: skip
    if ok:
        call()
        assert session.scalars(select(CostEntry)).first() is not None
    else:
        with pytest.raises(ValueError, match="costs cannot be recorded"):
            call()
        assert session.scalars(select(CostEntry)).first() is None


def test_installed_item_and_task_status_need_the_units_pm(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    ref: Reference,
) -> None:
    other = _user(session, "pm2@example.com", ["pm"])
    paint = in_progress["paint"]
    task = session.scalars(select(Task).where(Task.scope_line_id == paint.id)).one()
    with pytest.raises(PermissionError):
        set_installed_item(session, paint.id, "PNT-001", actor_id=other.id, today=TODAY, ref=ref)
    with pytest.raises(PermissionError):
        set_task_status(session, task.id, "in_progress", actor_id=other.id, today=TODAY)
    assert session.scalars(select(Activity)).all() == []
    set_task_status(
        session, task.id, "in_progress", actor_id=pm.id, today=TODAY, remaining_hours=Decimal("0")
    )
    with pytest.raises(ValueError, match="cannot be more than"):
        set_task_status(
            session, task.id, "in_progress", actor_id=pm.id, today=TODAY,
            remaining_hours=Decimal("10000.000001"),
        )  # fmt: skip
    set_task_status(
        session, task.id, "in_progress", actor_id=pm.id, today=TODAY,
        remaining_hours=Decimal("10000"),
    )  # fmt: skip
    actions = [a.action for a in session.scalars(select(Activity).order_by(Activity.at))]
    assert actions == ["task_status_set", "task_status_set"]


def test_change_line_with_blank_room_refused_and_unknown_room_is_other(
    session: Session,
    unit: Unit,
    in_progress: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    def change(room: str | None) -> ChangeLine:
        return ChangeLine(
            issue_id=None,
            description="extra outlet",
            substitution_group=None,
            task_code=None,
            measured_qty=Decimal("1"),
            qty_unit="each",
            tier=Tier.HIGH,
            estimate=Decimal("10"),
            room=room,
        )

    for blank in (None, "", "   "):
        with pytest.raises(ValueError, match="needs a room"):
            submit_change_request(
                session, unit.id, [change(blank)], actor_id=pm.id,
                settings=settings, ref=ref, today=TODAY,
            )  # fmt: skip
    submit_change_request(
        session, unit.id, [change("garage")], actor_id=pm.id,
        settings=settings, ref=ref, today=TODAY,
    )  # fmt: skip
    [cr] = list(session.scalars(select(ScopeLine).where(ScopeLine.is_change_request.is_(True))))
    assert cr.room == "Other"
    _media(session, unit, "Kitchen")
    _media(session, unit, "Living")
    with pytest.raises(GuardFailed, match="Other"):
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    _media(session, unit, "Other")
    assert mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY) is Stage.COMPLETE


# --- Task 6 / TD-014: a line's room must follow its issue --------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-2: editing an issue's room on a planned unit leaves scope_lines.room "
    "stale, so QA batches the line under the old room while mark_work_complete uses the new one",
)
def test_line_room_follows_issue_room_edit_in_planned(
    session: Session,
    unit: Unit,
    planned: dict[str, ScopeLine],
    pm: User,
    settings: Settings,
    ref: Reference,
) -> None:
    paint = planned["paint"]
    issue = session.get(Issue, paint.issue_id)
    assert issue is not None and paint.room == "Kitchen"
    # Allowed: issues are editable while the unit is planned (lines already exist).
    edit_issue(session, issue.id, actor_id=pm.id, room="Bath 1")
    assert issue.room == "Bath 1"

    selection = ScopeSelection(
        included_line_ids=frozenset(ln.id for ln in planned.values()),
        swaps={},
        estimates={planned["odd"].id: Decimal("500")},
    )
    submit_scope(
        session, unit.id, selection, actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )
    for po in session.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)):
        sign_po(session, po.id, pm_id=pm.id, expected_delivery=None)
    # The completion guard asks for after media in the issue's (new) room...
    _media(session, unit, "Living")
    with pytest.raises(GuardFailed, match="Bath 1"):
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    _media(session, unit, "Bath 1")
    assert mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY) is Stage.COMPLETE
    # ...but QA groups the line by the stale scope_lines.room (Kitchen: no media at all there),
    # apart from its own issue, which it groups under Bath 1.
    rec = qa_review._records(session, unit.id)
    [line] = [ln for ln in rec.lines if ln.id == paint.id]
    assert rec.line_room(line) == issue.room


# --- TD-017: room normalisation keeps common room words --------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-5: normalize_room maps common room words (Bathroom, Bedroom, Bath) to "
    "Other, while the demo's room_hint maps them to Bath 1 / Bedroom 1; the Assessor prompt never "
    "lists the fixed rooms, so an inferred room on untagged media is lost",
)
@pytest.mark.parametrize("word", ["Bathroom", "bedroom", "Bath"])
def test_common_room_words_are_not_collapsed_into_other(word: str) -> None:
    from reno_agents.cli.demo import room_hint
    from reno_agents.media.intake import normalize_room

    hint = room_hint(Path(f"/x/{word}.jpg"), Path("/x"))
    assert hint not in (None, "Other")
    assert normalize_room(word) == hint
