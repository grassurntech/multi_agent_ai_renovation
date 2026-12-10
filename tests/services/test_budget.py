"""The unit budget and what submit needs (user testing batch 3).

The budget can only tighten approval: a scope is approved automatically only if it is at or under
both the budget and the company limit.
"""

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import MissingLaborRate, MissingPrice
from reno_agents.config import Settings
from reno_agents.db.models import Activity, Approval, ScopeLine, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.reference import Reference, load_reference
from reno_agents.services.planning import (
    BUDGET_STAGES_PM,
    BudgetLocked,
    ScopeSelection,
    decide_am_approval,
    save_scope_draft,
    set_budget,
    submit_scope,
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


def _line(s: Session, unit: Unit, price: str | None = "1000", **fields: Any) -> ScopeLine:
    """A supply-and-install line: its total is simply its price."""
    amount = Decimal(price) if price is not None else None
    values: dict[str, Any] = {
        "unit_id": unit.id,
        "room": "Kitchen",
        "tier": "high",
        "description": "Replace the counters",
        "measured_qty": Decimal("1"),
        "qty_unit": "each",
        "materials": amount or Decimal("0"),
        "labor": Decimal("0"),
        "total": amount or Decimal("0"),
        "procurement_needed": False,
        "supply_install": True,
        "si_price": amount,
        "included": True,
        "status": "proposed",
    }
    line = ScopeLine(**{**values, **fields})
    s.add(line)
    s.flush()
    return line


def _all_in(*lines: ScopeLine) -> ScopeSelection:
    return ScopeSelection(frozenset(ln.id for ln in lines), {}, {})


def _submit(
    s: Session, unit: Unit, pm: User, settings: Settings, ref: Reference, *lines: ScopeLine
) -> Stage:
    return submit_scope(
        s, unit.id, _all_in(*lines), actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )


def _approval(s: Session, unit: Unit) -> Approval:
    rows = s.scalars(select(Approval).where(Approval.unit_id == unit.id)).all()
    return max(rows, key=lambda a: (a.created_at, a.id))


def _decide(
    s: Session, unit: Unit, am: User, settings: Settings, ref: Reference, *, approve: bool
) -> Stage:
    return decide_am_approval(
        s,
        unit.id,
        approver_id=am.id,
        approve=approve,
        note=None,
        today=TODAY,
        settings=settings,
        ref=ref,
    )


# --- what submit needs ----------------------------------------------------------------------------


def test_submit_refuses_si_line_without_price(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    priced = _line(session, unit)
    unpriced = _line(session, unit, None, description="Retile the shower")

    with pytest.raises(MissingPrice, match="Retile the shower"):
        _submit(session, unit, pm, settings, ref, priced, unpriced)

    assert unit.stage == Stage.PLANNED
    assert session.scalars(select(Approval)).all() == []
    # Left out, it doesn't block.
    assert _submit(session, unit, pm, settings, ref, priced) is Stage.APPROVED


def _install_line(s: Session, unit: Unit, **fields: Any) -> ScopeLine:
    return _line(
        s,
        unit,
        "100",
        supply_install=False,
        si_price=None,
        procurement_needed=True,
        pm_estimate=Decimal("100"),
        description="Fit a shelf",
        **fields,
    )


def _submit_estimated(
    s: Session, unit: Unit, pm: User, settings: Settings, ref: Reference, line: ScopeLine
) -> Stage:
    selection = ScopeSelection(frozenset({line.id}), {}, {line.id: Decimal("100")})
    return submit_scope(
        s, unit.id, selection, actor_id=pm.id, settings=settings, ref=ref, today=TODAY
    )


def test_submit_refuses_missing_labor_rate(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    line = _install_line(session, unit)

    with pytest.raises(MissingLaborRate, match="Fit a shelf"):
        _submit_estimated(session, unit, pm, settings, ref, line)

    assert unit.stage == Stage.PLANNED
    assert session.scalars(select(Approval)).all() == []


def test_submit_accepts_rate_typed_as_zero(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    line = _install_line(session, unit, labor_rate=Decimal("0"), labor_rate_overridden=True)

    assert _submit_estimated(session, unit, pm, settings, ref, line) is Stage.APPROVED
    assert _approval(session, unit).total == Decimal("100.00")


def test_submit_accepts_the_company_rate_of_the_task(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    line = _install_line(session, unit, task_code="L-CLEAN")  # stored before rates were kept

    assert _submit_estimated(session, unit, pm, settings, ref, line) is Stage.APPROVED


# --- the budget and approval ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "budget,total,expected",
    [
        ("10000", "12000", Stage.AWAITING_AM_APPROVAL),  # over the budget
        ("10000", "10000", Stage.APPROVED),  # at it
        ("60000", "20000", Stage.AWAITING_AM_APPROVAL),  # a big budget does not loosen
        (None, "15000", Stage.APPROVED),  # no budget: the company limit
        (None, "15000.01", Stage.AWAITING_AM_APPROVAL),
    ],
)
def test_budget_only_tightens_auto_approval(
    session: Session,
    unit: Unit,
    pm: User,
    settings: Settings,
    ref: Reference,
    budget: str | None,
    total: str,
    expected: Stage,
) -> None:
    unit.budget = Decimal(budget) if budget else None
    line = _line(session, unit, total)

    assert _submit(session, unit, pm, settings, ref, line) is expected

    approval = _approval(session, unit)
    assert approval.budget == (Decimal(budget) if budget else None)
    assert approval.decision == ("auto" if expected is Stage.APPROVED else "pending")


# --- who may set it -------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", BUDGET_STAGES_PM)
def test_pm_sets_changes_and_clears_it_before_the_first_submit(
    session: Session, unit: Unit, pm: User, stage: Stage
) -> None:
    unit.stage = stage.value

    for value in (Decimal("12000"), Decimal("20000.005"), None):
        set_budget(session, unit.id, value, actor_id=pm.id)
    assert unit.budget is None
    set_budget(session, unit.id, None, actor_id=pm.id)  # no change: nothing logged

    rows = session.scalars(select(Activity).order_by(Activity.at)).all()
    assert [r.action for r in rows] == ["unit_budget_changed"] * 3
    assert rows[0].detail == {"old": None, "new": "12000.00"}
    assert rows[1].detail == {"old": "12000.00", "new": "20000.01"}
    assert rows[2].detail == {"old": "20000.01", "new": None}


@pytest.mark.parametrize("bad", ["0", "-1", "NaN", "Infinity", "1000000000000", "0.001"])
def test_budget_must_be_positive_and_storable(
    session: Session, unit: Unit, pm: User, bad: str
) -> None:
    with pytest.raises(ValueError):
        set_budget(session, unit.id, Decimal(bad), actor_id=pm.id)

    assert unit.budget is None


def test_pm_can_lower_not_raise_or_clear_after_submit(
    session: Session, unit: Unit, pm: User, am: User, settings: Settings, ref: Reference
) -> None:
    set_budget(session, unit.id, Decimal("10000"), actor_id=pm.id)
    line = _line(session, unit, "12000")
    _submit(session, unit, pm, settings, ref, line)
    _decide(session, unit, am, settings, ref, approve=False)
    assert unit.stage == Stage.PLANNED  # sent back

    for refused in (Decimal("20000"), Decimal("10000.01"), None):
        with pytest.raises(BudgetLocked):
            set_budget(session, unit.id, refused, actor_id=pm.id)
    assert unit.budget == Decimal("10000")

    set_budget(session, unit.id, Decimal("9000"), actor_id=pm.id)
    assert unit.budget == Decimal("9000")
    # The scope turned down for being over budget can't come back approved automatically.
    assert _submit(session, unit, pm, settings, ref, line) is Stage.AWAITING_AM_APPROVAL


def test_pm_may_set_budget_where_none_after_submit(
    session: Session, unit: Unit, pm: User, am: User, settings: Settings, ref: Reference
) -> None:
    line = _line(session, unit, "20000")
    _submit(session, unit, pm, settings, ref, line)
    _decide(session, unit, am, settings, ref, approve=False)

    set_budget(session, unit.id, Decimal("50000"), actor_id=pm.id)

    assert unit.budget == Decimal("50000")


def test_am_deciding_may_raise_or_clear(
    session: Session, unit: Unit, pm: User, am: User, settings: Settings, ref: Reference
) -> None:
    set_budget(session, unit.id, Decimal("10000"), actor_id=pm.id)
    _submit(session, unit, pm, settings, ref, _line(session, unit, "12000"))

    set_budget(session, unit.id, Decimal("30000"), actor_id=am.id)
    assert unit.budget == Decimal("30000")
    set_budget(session, unit.id, None, actor_id=am.id)
    assert unit.budget is None
    assert _approval(session, unit).budget == Decimal("10000")  # as submitted


@pytest.mark.parametrize(
    "roles", [["pm"], ["admin"], ["field"], ["qa"], ["leasing"], ["asset_manager"]]
)
def test_nobody_else_sets_the_budget_while_planned(
    session: Session, unit: Unit, pm: User, roles: list[str]
) -> None:
    other = _user(session, "other@example.com", roles)

    with pytest.raises(PermissionError):
        set_budget(session, unit.id, Decimal("1"), actor_id=other.id)


def test_pm_cannot_set_the_budget_while_awaiting(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    _submit(session, unit, pm, settings, ref, _line(session, unit, "20000"))

    with pytest.raises(PermissionError):
        set_budget(session, unit.id, Decimal("1"), actor_id=pm.id)


def test_am_who_requested_cannot_set_the_budget(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    pm.roles = ["pm", "asset_manager"]
    session.flush()
    _submit(session, unit, pm, settings, ref, _line(session, unit, "20000"))

    with pytest.raises(PermissionError):
        set_budget(session, unit.id, None, actor_id=pm.id)


@pytest.mark.parametrize(
    "stage",
    [s for s in Stage if s not in (*BUDGET_STAGES_PM, Stage.AWAITING_AM_APPROVAL)],
)
def test_budget_is_fixed_once_the_work_is_approved(
    session: Session, unit: Unit, pm: User, am: User, stage: Stage
) -> None:
    unit.stage = stage.value
    session.flush()

    for actor in (pm, am):
        with pytest.raises(ValueError):
            set_budget(session, unit.id, Decimal("1"), actor_id=actor.id)
    assert unit.budget is None


# --- including and leaving out counts as touching ------------------------------------------------


def test_draft_include_change_marks_touched_and_logs_once(
    session: Session, unit: Unit, pm: User, ref: Reference
) -> None:
    first, second, third = (_line(session, unit) for _ in range(3))

    save_scope_draft(session, unit.id, _all_in(third), actor_id=pm.id, ref=ref, today=TODAY)

    assert first.edited_by == pm.id and first.edited_at is not None
    assert second.edited_at is not None
    assert third.edited_at is None  # unchanged
    [row] = session.scalars(select(Activity)).all()
    assert row.action == "scope_lines_included"
    assert row.detail == {"changes": {first.id: [True, False], second.id: [True, False]}}

    save_scope_draft(session, unit.id, _all_in(third), actor_id=pm.id, ref=ref, today=TODAY)
    assert len(session.scalars(select(Activity)).all()) == 1  # nothing changed


def test_submit_that_leaves_a_line_out_marks_it_touched(
    session: Session, unit: Unit, pm: User, settings: Settings, ref: Reference
) -> None:
    kept, dropped = _line(session, unit), _line(session, unit)

    _submit(session, unit, pm, settings, ref, kept)

    assert dropped.edited_by == pm.id
    assert kept.edited_at is None
    actions = [r.action for r in session.scalars(select(Activity))]
    assert actions.count("scope_lines_included") == 1
