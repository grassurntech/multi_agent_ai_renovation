"""Who sees which unit (design: docs/design-docs/unit-assignment.md)."""

from decimal import Decimal
from itertools import count

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import Approval, Unit, User
from reno_agents.services.access import (
    can_see,
    holds,
    is_inspector,
    is_pm,
    is_reviewer,
    is_worker,
    visible_units,
    workable,
)

_seq = count(1)


def _user(s: Session, *roles: str, active: bool = True) -> User:
    n = next(_seq)
    user = User(email=f"a{n}@example.com", display_name=f"A {n}", roles=list(roles), active=active)
    s.add(user)
    s.flush()
    return user


def _unit(s: Session, code: str, stage: str = "draft", **people: str | None) -> Unit:
    unit = Unit(code=code, label=code, stage=stage, **people)
    s.add(unit)
    s.flush()
    return unit


def _approval(s: Session, unit: Unit, decision: str = "pending", by: User | None = None) -> None:
    s.add(
        Approval(
            unit_id=unit.id,
            kind="scope",
            total=Decimal("1.00"),
            decision=decision,
            decided_by=by.id if by else None,
        )
    )
    s.flush()


def _codes(s: Session, user: User) -> list[str]:
    return [u.code for u in visible_units(s, user)]


def test_an_admin_sees_every_unit(session: Session) -> None:
    _unit(session, "B")
    _unit(session, "A", stage="ready_to_lease")
    assert _codes(session, _user(session, "admin")) == ["A", "B"]


@pytest.mark.parametrize(
    ("role", "column"),
    [("pm", "pm_user_id"), ("field_inspector", "inspector_user_id"), ("qa_reviewer", "qa_user_id")],
)
def test_a_working_role_sees_the_units_where_it_holds_the_slot(
    session: Session, role: str, column: str
) -> None:
    user = _user(session, role)
    mine = _unit(session, "MINE", **{column: user.id})
    _unit(session, "THEIRS", **{column: _user(session, role).id})
    _unit(session, "NOBODY")
    assert _codes(session, user) == ["MINE"]
    assert can_see(session, user, mine.id)


def test_a_slot_does_not_count_through_another_role(session: Session) -> None:
    user = _user(session, "field_inspector")
    _unit(session, "AS-PM", pm_user_id=user.id)
    _unit(session, "AS-QA", qa_user_id=user.id)
    assert _codes(session, user) == []


def test_several_roles_see_the_union(session: Session) -> None:
    user = _user(session, "pm", "qa_reviewer")
    _unit(session, "A", pm_user_id=user.id)
    _unit(session, "B", qa_user_id=user.id)
    _unit(session, "C")
    assert _codes(session, user) == ["A", "B"]


def test_a_slot_counts_only_with_the_role_and_active(session: Session) -> None:
    user = _user(session, "pm", "field_inspector", "qa_reviewer")
    unit = _unit(session, "A", pm_user_id=user.id, inspector_user_id=user.id, qa_user_id=user.id)
    checks = (is_pm, is_inspector, is_reviewer, is_worker)
    assert all(check(unit, user) for check in checks)

    user.roles = []
    session.flush()
    assert not any(check(unit, user) for check in checks)
    assert not can_see(session, user, unit.id) and _codes(session, user) == []

    user.roles = ["pm", "field_inspector", "qa_reviewer"]
    user.active = False
    session.flush()
    assert not any(check(unit, user) for check in checks)
    assert not holds(user, "pm") and not holds(None, "pm")
    assert not can_see(session, user, unit.id) and _codes(session, user) == []


def test_asset_manager_sees_pending_or_own_decision_only(session: Session) -> None:
    am = _user(session, "asset_manager")
    _approval(session, _unit(session, "PENDING"))
    _approval(session, _unit(session, "MINE"), "approved", am)
    _approval(session, _unit(session, "REJECTED-BY-ME"), "rejected", am)
    _approval(session, _unit(session, "THEIRS"), "approved", _user(session, "asset_manager"))
    # As production writes it: an automatic approval records who submitted it as the decider.
    _approval(session, _unit(session, "AUTO"), "auto", am)
    _unit(session, "NONE")
    assert _codes(session, am) == ["MINE", "PENDING", "REJECTED-BY-ME"]


@pytest.mark.parametrize("roles", [("leasing",), ()])
def test_leasing_or_no_role_gives_no_unit_visibility(
    session: Session, roles: tuple[str, ...]
) -> None:
    unit = _unit(session, "READY", stage="ready_to_lease")
    user = _user(session, *roles)
    assert _codes(session, user) == []
    assert not can_see(session, user, unit.id)


def test_nobody_assigned_is_admin_only(session: Session) -> None:
    unit = _unit(session, "EMPTY")
    for role in ("pm", "field_inspector", "qa_reviewer", "asset_manager", "leasing"):
        assert not can_see(session, _user(session, role), unit.id), role
    assert can_see(session, _user(session, "admin"), unit.id)


def test_can_see_an_unknown_unit_is_false_even_for_an_admin(session: Session) -> None:
    assert not can_see(session, _user(session, "admin"), "no-such-unit")


def test_workable_units_are_those_inspected_or_managed(session: Session) -> None:
    user = _user(session, "pm", "field_inspector", "qa_reviewer", "admin")
    _unit(session, "PM", pm_user_id=user.id)
    _unit(session, "INS", inspector_user_id=user.id)
    _unit(session, "QA", qa_user_id=user.id)
    _unit(session, "NONE")
    found = session.scalars(select(Unit.code).where(workable(user)).order_by(Unit.code))
    assert list(found) == ["INS", "PM"]
