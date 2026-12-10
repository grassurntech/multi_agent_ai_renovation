"""Editing, adding and deleting scope lines (user testing batch 3).

Every change goes through ``services.scope_edit``: it checks who may edit, refuses a stale save,
re-prices in code and writes one activity row of old and new values.
"""

import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Activity, Approval, Issue, ScopeLine, Unit, User
from reno_agents.domain.enums import Severity, Stage, Tier
from reno_agents.reference import Reference, load_reference
from reno_agents.services import scope_edit
from reno_agents.services.scope_edit import (
    MAX_MANUAL_LINES,
    LineEdit,
    LineEditError,
    StaleLine,
    add_line,
    delete_line,
    edit_line,
    line_history,
    line_version,
)

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 9)


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def ref() -> Reference:
    return load_reference(
        Settings(
            inventory_csv=SAMPLE / "inventory.csv",
            labor_csv=SAMPLE / "labor_rates.csv",
            tier_rules_path=REPO / "config" / "tier_rules.toml",
        )
    )


def _user(s: Session, email: str, roles: list[str]) -> User:
    user = User(email=email, display_name=email.split("@")[0], roles=roles)
    s.add(user)
    s.flush()
    return user


@pytest.fixture
def pm(session: Session, unit: Unit) -> User:
    user = _user(session, "pm@example.com", ["pm"])
    unit.pm_user_id = user.id
    unit.stage = Stage.PLANNED.value
    session.flush()
    return user


@pytest.fixture
def am(session: Session) -> User:
    return _user(session, "am@example.com", ["asset_manager"])


def _issue(s: Session, unit: Unit, *, severity: Severity = Severity.MODERATE) -> Issue:
    issue = Issue(
        unit_id=unit.id,
        room="Kitchen",
        category="paint",
        description="Scuffed wall paint",
        severity=severity.value,
        confidence=0.9,
        source="assessor",
    )
    s.add(issue)
    s.flush()
    return issue


def _line(s: Session, unit: Unit, issue: Issue | None = None, **fields: Any) -> ScopeLine:
    """A paint line as the Planner would have priced it: 420 sq ft, PNT-002, 601.00."""
    values: dict[str, Any] = {
        "unit_id": unit.id,
        "issue_id": issue.id if issue is not None else None,
        "room": "Kitchen",
        "tier": "high",
        "description": "Repaint kitchen walls",
        "task_code": "L-PNT-WALL",
        "substitution_group": "PAINT-INT-WALL",
        "primary_sku": "PNT-002",
        "fallback_skus": ["PNT-001", "PNT-003"],
        "measured_qty": Decimal("420"),
        "qty_unit": "sq_ft",
        "purchase_qty": 2,
        "materials": Decimal("76.00"),
        "labor": Decimal("525.00"),
        "total": Decimal("601.00"),
        "procurement_needed": False,
        "labor_rate": Decimal("1.25"),
        "flags": [],
        "included": True,
        "status": "proposed",
    }
    line = ScopeLine(**{**values, **fields})
    s.add(line)
    s.flush()
    return line


def _edit_of(line: ScopeLine, **changes: Any) -> LineEdit:
    """What the panel would send for ``line`` unchanged, with ``changes`` applied."""
    current = LineEdit(
        description=line.description,
        room=line.room or "Other",
        tier=Tier(line.tier),
        task_code=line.task_code,
        measured_qty=line.measured_qty,
        qty_unit=line.qty_unit,
        supply_install=line.supply_install,
        sku=line.primary_sku,
        estimate=line.pm_estimate,
        labor_rate=line.labor_rate,
        si_price=line.si_price,
        included=line.included,
    )
    return replace(current, **changes)


def _save(s: Session, line: ScopeLine, by: User, ref: Reference, **changes: Any) -> ScopeLine:
    return edit_line(
        s,
        line.id,
        _edit_of(line, **changes),
        actor_id=by.id,
        expected=line_version(line),
        ref=ref,
        today=TODAY,
    )


def _actions(s: Session, unit: Unit) -> list[str]:
    rows = s.scalars(select(Activity).where(Activity.unit_id == unit.id).order_by(Activity.at))
    return [row.action for row in rows]


def _refused(s: Session, line: ScopeLine, by: User, ref: Reference, **changes: Any) -> dict:
    before = scope_edit.snapshot(line)
    with pytest.raises(LineEditError) as caught:
        _save(s, line, by, ref, **changes)
    s.refresh(line)
    assert scope_edit.snapshot(line) == before
    assert line.edited_at is None
    return caught.value.errors


def _awaiting(s: Session, unit: Unit, pm: User, *lines: ScopeLine) -> Approval:
    approval = Approval(
        unit_id=unit.id,
        kind="scope",
        total=sum((ln.total for ln in lines), Decimal("0")),
        requested_by=pm.id,
    )
    s.add(approval)
    s.flush()
    for line in lines:
        line.approval_id = approval.id
    unit.stage = Stage.AWAITING_AM_APPROVAL.value
    s.flush()
    return approval


# --- what can change ----------------------------------------------------------------------------


def test_pm_edits_every_field_and_history_records_old_new(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    _save(
        session,
        line,
        pm,
        ref,
        description="  Patch the\nliving room wall ",
        room="living room",
        tier=Tier.MEDIUM,
        task_code="L-DRYWALL",
        measured_qty=Decimal("12"),
        qty_unit="Sq Ft",
        sku=None,
        estimate=Decimal("72"),
        labor_rate=Decimal("6"),
        included=False,
    )

    session.refresh(line)
    assert line.description == "Patch the living room wall"
    assert (line.room, line.tier, line.task_code) == ("Living", "medium", "L-DRYWALL")
    assert (line.measured_qty, line.qty_unit) == (Decimal("12"), "sq_ft")
    assert line.procurement_needed and line.primary_sku is None and line.fallback_skus == []
    assert line.pm_estimate == Decimal("72.00")
    assert (line.labor_rate, line.labor_rate_overridden) == (Decimal("6"), True)
    assert (line.materials, line.labor, line.total) == (
        Decimal("72.00"),
        Decimal("72.00"),
        Decimal("144.00"),
    )
    assert line.included is False
    assert line.edited_by == pm.id and line.edited_at is not None
    [entry] = line_history(session, line.id)
    assert entry.action == "scope_line_edited"
    assert entry.actor_user_id == pm.id
    changes = entry.detail["changes"]
    assert changes["measured_qty"] == ["420", "12"]
    assert changes["primary_sku"] == ["PNT-002", None]
    assert changes["tier"] == ["high", "medium"]
    assert changes["included"] == [True, False]
    assert "qty_unit" not in changes  # "Sq Ft" is the same unit: only changes are listed


def test_saving_without_a_change_writes_nothing(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    _save(session, line, pm, ref)

    assert line.edited_at is None and line.edited_by is None
    assert _actions(session, unit) == []


def test_history_is_newest_first(session: Session, unit: Unit, pm: User, ref: Reference) -> None:
    line = _line(session, unit)
    _save(session, line, pm, ref, measured_qty=Decimal("100"))
    _save(session, line, pm, ref, measured_qty=Decimal("200"))

    history = line_history(session, line.id)

    assert [h.detail["changes"]["measured_qty"] for h in history] == [
        ["100", "200"],
        ["420", "100"],
    ]


def test_tier_below_floor_refused(session: Session, unit: Unit, pm: User, ref: Reference) -> None:
    line = _line(session, unit, _issue(session, unit, severity=Severity.SAFETY))

    errors = _refused(session, line, pm, ref, tier=Tier.LOW)

    assert "tier" in errors


def test_item_outside_group_moves_group_and_fallbacks(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    _save(session, line, pm, ref, sku="PNT-011")

    assert line.primary_sku == "PNT-011"
    assert line.substitution_group == "PAINT-TRIM"
    assert sorted(line.fallback_skus) == ["PNT-010", "PNT-012"]
    assert line.purchase_qty is not None
    assert line.total == line.materials + line.labor


def test_a_fallback_becomes_primary(session: Session, unit: Unit, pm: User, ref: Reference) -> None:
    line = _line(session, unit)

    _save(session, line, pm, ref, sku="PNT-001")

    assert line.primary_sku == "PNT-001"
    assert line.fallback_skus == ["PNT-002", "PNT-003"]
    assert line.materials == Decimal("56.00")


@pytest.mark.parametrize("sku", ["PNT-004", "FLR-004", "NOPE-1"])  # expired, unapproved, unknown
def test_inactive_item_refused(
    session: Session, unit: Unit, pm: User, ref: Reference, sku: str
) -> None:
    line = _line(session, unit)

    errors = _refused(session, line, pm, ref, sku=sku)

    assert sku in errors["sku"]


def test_supply_install_clears_item_and_rate(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit, flags=["unit_mismatch"])

    _save(session, line, pm, ref, supply_install=True, si_price=Decimal("780"))

    assert line.supply_install is True
    assert line.si_price == Decimal("780.00")
    assert (line.primary_sku, line.fallback_skus, line.pm_estimate) == (None, [], None)
    assert (line.purchase_qty, line.labor_rate, line.labor_rate_overridden) == (None, None, False)
    assert line.procurement_needed is False
    assert (line.materials, line.labor, line.total) == (
        Decimal("780.00"),
        Decimal("0.00"),
        Decimal("780.00"),
    )
    assert line.task_code == "L-PNT-WALL"  # kept for the schedule
    assert line.flags == []


def test_supply_install_without_a_price_is_a_draft(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    _save(session, line, pm, ref, supply_install=True, si_price=None)

    assert line.supply_install is True and line.si_price is None
    assert line.total == Decimal("0.00")


def test_back_to_install_only_clears_price_and_needs_item(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)
    _save(session, line, pm, ref, supply_install=True, si_price=Decimal("780"))

    # The panel still holds the old price; the item field is empty.
    _save(session, line, pm, ref, supply_install=False)

    assert line.si_price is None
    assert line.procurement_needed is True and line.pm_estimate is None
    assert line.labor_rate == Decimal("1.25")  # blank rate: the company rate for the task
    assert (line.materials, line.total) == (Decimal("0.00"), Decimal("525.00"))


def test_blank_rate_reverts_to_company_rate(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)
    _save(session, line, pm, ref, labor_rate=Decimal("4.50"))
    assert (line.labor, line.labor_rate_overridden) == (Decimal("1890.00"), True)

    _save(session, line, pm, ref, labor_rate=None)

    assert (line.labor_rate, line.labor_rate_overridden) == (Decimal("1.25"), False)
    assert line.labor == Decimal("525.00")


def test_changing_the_task_takes_its_rate_unless_one_was_typed(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    _save(session, line, pm, ref, task_code="L-DRYWALL")  # the panel still shows 1.25

    assert (line.labor_rate, line.labor_rate_overridden) == (Decimal("4.50"), False)
    _save(session, line, pm, ref, labor_rate=Decimal("7"))
    _save(session, line, pm, ref, task_code="L-PNT-TRIM")
    assert (line.labor_rate, line.labor_rate_overridden) == (Decimal("7"), True)


def test_no_task_and_no_rate_is_flagged_until_a_rate_is_typed(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    _save(session, line, pm, ref, task_code=None)

    assert line.labor_rate is None and "labor_rate_missing" in line.flags
    _save(session, line, pm, ref, labor_rate=Decimal("0"))
    assert (line.labor_rate, line.labor) == (Decimal("0"), Decimal("0.00"))
    assert "labor_rate_missing" not in line.flags


@pytest.mark.parametrize(
    "field,changes",
    [
        ("description", {"description": "x" * 301}),
        ("description", {"description": " \n\t "}),
        ("room", {"room": "   "}),
        ("quantity", {"measured_qty": Decimal("0")}),
        ("quantity", {"measured_qty": Decimal("-1")}),
        ("quantity", {"measured_qty": Decimal("NaN")}),
        ("quantity", {"measured_qty": Decimal("1E+9")}),
        ("quantity", {"measured_qty": Decimal("0.0000001")}),
        ("qty_unit", {"qty_unit": "  "}),
        ("qty_unit", {"qty_unit": "u" * 33}),
        ("task_code", {"task_code": "L-NOPE"}),
        ("estimate", {"sku": None, "estimate": Decimal("-1")}),
        ("estimate", {"sku": None, "estimate": Decimal("1E+12")}),
        ("labor_rate", {"labor_rate": Decimal("-0.01")}),
        ("labor_rate", {"labor_rate": Decimal("Infinity")}),
        ("labor_rate", {"labor_rate": Decimal("1000000")}),  # x 420 is over the line limit
        ("si_price", {"supply_install": True, "si_price": Decimal("-5")}),
        ("si_price", {"supply_install": True, "si_price": Decimal("1E+9")}),
        ("tier", {"tier": "urgent"}),
    ],
)
def test_bad_value_refused_with_its_field(
    session: Session,
    unit: Unit,
    pm: User,
    ref: Reference,
    field: str,
    changes: dict[str, Any],
) -> None:
    line = _line(session, unit)

    errors = _refused(session, line, pm, ref, **changes)

    assert field in errors
    assert _actions(session, unit) == []


def test_every_bad_field_is_reported_at_once(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    errors = _refused(
        session, line, pm, ref, description="", measured_qty=Decimal("0"), sku="PNT-004"
    )

    assert {"description", "quantity", "sku"} <= set(errors)


# --- who, when, and which line ------------------------------------------------------------------


def test_stale_version_refused_and_nothing_written(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)
    seen = line_version(line)
    _save(session, line, pm, ref, measured_qty=Decimal("100"))

    with pytest.raises(StaleLine):
        edit_line(
            session,
            line.id,
            _edit_of(line, measured_qty=Decimal("300")),
            actor_id=pm.id,
            expected=seen,
            ref=ref,
            today=TODAY,
        )
    with pytest.raises(StaleLine):
        delete_line(session, line.id, actor_id=pm.id, expected=seen)

    session.refresh(line)
    assert line.measured_qty == Decimal("100")
    assert len(line_history(session, line.id)) == 1


def test_version_survives_a_reload(session: Session, unit: Unit, pm: User, ref: Reference) -> None:
    line = _line(session, unit)
    _save(session, line, pm, ref, measured_qty=Decimal("100"))
    before = line_version(line)
    session.commit()
    session.expire_all()

    assert line_version(session.get_one(ScopeLine, line.id)) == before


def test_other_units_line_is_lookup_error(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    other = Unit(code="U-OTHER", label="Other", stage=Stage.PLANNED.value, pm_user_id=pm.id)
    session.add(other)
    session.flush()
    theirs = _line(session, other)

    with pytest.raises(LookupError):
        edit_line(
            session,
            theirs.id,
            _edit_of(theirs, measured_qty=Decimal("1")),
            actor_id=pm.id,
            expected=line_version(theirs),
            ref=ref,
            today=TODAY,
            unit_id=unit.id,
        )
    with pytest.raises(LookupError):
        delete_line(
            session, theirs.id, actor_id=pm.id, expected=line_version(theirs), unit_id=unit.id
        )
    assert theirs.measured_qty == Decimal("420")


@pytest.mark.parametrize(
    "fields", [{"status": "approved"}, {"status": "done"}, {"is_change_request": True}]
)
def test_only_proposed_scope_lines_can_be_edited(
    session: Session, unit: Unit, pm: User, ref: Reference, fields: dict[str, Any]
) -> None:
    line = _line(session, unit, **fields)

    with pytest.raises(LookupError):
        _save(session, line, pm, ref, measured_qty=Decimal("1"))


@pytest.mark.parametrize(
    "roles", [["pm"], ["asset_manager"], ["admin"], ["field"], ["qa"], ["leasing"]]
)
def test_someone_else_cannot_edit_a_planned_unit(
    session: Session, unit: Unit, pm: User, ref: Reference, roles: list[str]
) -> None:
    line = _line(session, unit)
    other = _user(session, "other@example.com", roles)

    with pytest.raises(PermissionError):
        _save(session, line, other, ref, measured_qty=Decimal("1"))
    with pytest.raises(PermissionError):
        add_line(session, unit.id, _edit_of(line), actor_id=other.id, ref=ref, today=TODAY)


def test_deactivated_pm_cannot_edit(session: Session, unit: Unit, pm: User, ref: Reference) -> None:
    line = _line(session, unit)
    pm.active = False
    session.flush()

    with pytest.raises(PermissionError):
        _save(session, line, pm, ref, measured_qty=Decimal("1"))


@pytest.mark.parametrize(
    "stage",
    [s for s in Stage if s not in (Stage.PLANNED, Stage.AWAITING_AM_APPROVAL)],
)
def test_nobody_edits_in_any_other_stage(
    session: Session, unit: Unit, pm: User, am: User, ref: Reference, stage: Stage
) -> None:
    line = _line(session, unit)
    unit.stage = stage.value
    session.flush()

    for actor in (pm, am):
        with pytest.raises(PermissionError):
            _save(session, line, actor, ref, measured_qty=Decimal("1"))


def test_pm_cannot_edit_while_awaiting(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)
    _awaiting(session, unit, pm, line)

    with pytest.raises(PermissionError):
        _save(session, line, pm, ref, measured_qty=Decimal("1"))


# --- the asset manager ---------------------------------------------------------------------------


def test_am_edits_pending_scope_and_approval_total_follows(
    session: Session, unit: Unit, pm: User, am: User, ref: Reference
) -> None:
    paint = _line(session, unit)
    other = _line(session, unit, description="Repaint hall")
    approval = _awaiting(session, unit, pm, paint, other)

    _save(session, paint, am, ref, labor_rate=Decimal("2"))

    assert paint.total == Decimal("916.00")
    assert approval.total == Decimal("1517.00")
    assert paint.approval_id == approval.id
    assert paint.edited_by == am.id
    assert line_history(session, paint.id)[0].actor_user_id == am.id

    _save(session, other, am, ref, included=False)
    assert other.approval_id is None
    assert approval.total == Decimal("916.00")

    _save(session, other, am, ref, included=True)
    assert other.approval_id == approval.id
    assert approval.total == Decimal("1517.00")


def test_am_adds_and_deletes_and_the_total_follows(
    session: Session, unit: Unit, pm: User, am: User, ref: Reference
) -> None:
    paint = _line(session, unit)
    approval = _awaiting(session, unit, pm, paint)

    added = add_line(
        session,
        unit.id,
        _edit_of(paint, description="Extra coat"),
        actor_id=am.id,
        ref=ref,
        today=TODAY,
    )
    assert added.approval_id == approval.id
    assert approval.total == Decimal("1202.00")

    delete_line(session, added.id, actor_id=am.id, expected=line_version(added))
    assert approval.total == Decimal("601.00")


def test_am_cannot_leave_the_scope_at_zero(
    session: Session, unit: Unit, pm: User, am: User, ref: Reference
) -> None:
    line = _line(session, unit)
    approval = _awaiting(session, unit, pm, line)

    errors = _refused(session, line, am, ref, included=False)

    assert "included" in errors
    assert approval.total == Decimal("601.00")


@pytest.mark.parametrize(
    "field,changes",
    [
        ("si_price", {"supply_install": True, "si_price": None}),
        ("estimate", {"sku": None, "estimate": None}),
        ("labor_rate", {"task_code": None, "labor_rate": None}),
    ],
)
def test_am_cannot_leave_an_included_line_without_its_price(
    session: Session,
    unit: Unit,
    pm: User,
    am: User,
    ref: Reference,
    field: str,
    changes: dict[str, Any],
) -> None:
    line = _line(session, unit, labor_rate=None)
    other = _line(session, unit, description="Repaint hall")
    _awaiting(session, unit, pm, line, other)

    errors = _refused(session, line, am, ref, **changes)

    assert field in errors


def test_am_who_requested_cannot_edit(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    both = _user(session, "both@example.com", ["pm", "asset_manager"])
    unit.pm_user_id = both.id
    line = _line(session, unit)
    _awaiting(session, unit, both, line)

    with pytest.raises(PermissionError):
        _save(session, line, both, ref, measured_qty=Decimal("1"))


@pytest.mark.parametrize(
    "decision,stage", [("approved", Stage.APPROVED), ("rejected", Stage.PLANNED)]
)
def test_am_cannot_edit_after_decision(
    session: Session,
    unit: Unit,
    pm: User,
    am: User,
    ref: Reference,
    decision: str,
    stage: Stage,
) -> None:
    line = _line(session, unit)
    approval = _awaiting(session, unit, pm, line)
    approval.decision = decision
    unit.stage = stage.value
    session.flush()

    with pytest.raises(PermissionError):
        _save(session, line, am, ref, measured_qty=Decimal("1"))
    assert line.measured_qty == Decimal("420")


# --- adding and deleting -------------------------------------------------------------------------


def _new(**changes: Any) -> LineEdit:
    base = LineEdit(
        description="Hang a mirror",
        room="Bath 1",
        tier=Tier.LOW,
        task_code=None,
        measured_qty=Decimal("1"),
        qty_unit="each",
        supply_install=True,
        sku=None,
        estimate=None,
        labor_rate=None,
        si_price=Decimal("90"),
        included=True,
    )
    return replace(base, **changes)


def _add(s: Session, unit: Unit, by: User, ref: Reference, **changes: Any) -> ScopeLine:
    return add_line(s, unit.id, _new(**changes), actor_id=by.id, ref=ref, today=TODAY)


def test_add_line_is_manual_touched_and_logged(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _add(session, unit, pm, ref)

    assert (line.source, line.planner_original, line.status) == ("manual", None, "proposed")
    assert line.edited_by == pm.id and line.edited_at is not None
    assert line.total == Decimal("90.00") and line.is_change_request is False
    [entry] = line_history(session, line.id)
    assert entry.action == "scope_line_added"
    assert entry.detail["line"]["description"] == "Hang a mirror"


def test_add_line_needs_room_and_description(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    with pytest.raises(LineEditError) as caught:
        _add(session, unit, pm, ref, description="", room="")

    assert {"description", "room"} <= set(caught.value.errors)
    assert session.scalars(select(ScopeLine)).all() == []


def test_add_line_issue_floor_applies(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    issue = _issue(session, unit, severity=Severity.SYSTEM_LEVEL)

    with pytest.raises(LineEditError) as caught:
        _add(session, unit, pm, ref, issue_id=issue.id)
    assert "tier" in caught.value.errors

    line = _add(session, unit, pm, ref, issue_id=issue.id, tier=Tier.HIGH)
    assert line.issue_id == issue.id


@pytest.mark.parametrize("which", ["unknown", "removed", "another_unit"])
def test_add_line_issue_must_be_an_open_issue_of_the_unit(
    session: Session, unit: Unit, pm: User, ref: Reference, which: str
) -> None:
    if which == "unknown":
        issue_id = "nope"
    elif which == "removed":
        issue = _issue(session, unit)
        issue.removed = True
        issue_id = issue.id
    else:
        other = Unit(code="U-OTHER", label="Other")
        session.add(other)
        session.flush()
        issue_id = _issue(session, other).id
    session.flush()

    with pytest.raises(LineEditError) as caught:
        _add(session, unit, pm, ref, issue_id=issue_id)

    assert "issue_id" in caught.value.errors


def test_add_line_cap_100(session: Session, unit: Unit, pm: User, ref: Reference) -> None:
    for n in range(MAX_MANUAL_LINES):
        _line(session, unit, source="manual", description=f"Manual {n}")

    with pytest.raises(LineEditError) as caught:
        _add(session, unit, pm, ref)

    assert "100" in caught.value.errors["_"]
    assert MAX_MANUAL_LINES == 100


def test_delete_planner_line_refused(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _line(session, unit)

    with pytest.raises(PermissionError):
        delete_line(session, line.id, actor_id=pm.id, expected=line_version(line))

    assert session.get(ScopeLine, line.id) is not None


def test_delete_manual_line_logs_snapshot(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    line = _add(session, unit, pm, ref)
    line_id = line.id

    delete_line(session, line_id, actor_id=pm.id, expected=line_version(line))

    assert session.get(ScopeLine, line_id) is None
    last = session.scalars(select(Activity).where(Activity.action == "scope_line_deleted")).one()
    assert last.detail["line_id"] == line_id
    assert last.detail["line"]["si_price"] == "90.00"
