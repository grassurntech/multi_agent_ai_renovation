"""The ready-to-lease and move-in dates, and the leased mark (delivery and oversight §1)."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from reno_agents.db.models import Activity, Job, ScopeLine, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services.coordination import mark_work_complete
from reno_agents.services.unit_dates import (
    MAX_AHEAD_DAYS,
    mark_leased,
    set_move_in,
    set_ready_by,
    undo_leased,
)

TODAY = date(2026, 12, 11)
NEXT_MONTH = date(2027, 1, 23)


def _user(s: Session, email: str, roles: list[str], *, active: bool = True) -> User:
    user = User(email=email, display_name=email.split("@")[0], roles=roles, active=active)
    s.add(user)
    s.flush()
    return user


@pytest.fixture
def pm(session: Session, unit: Unit) -> User:
    user = _user(session, "pm@example.com", ["pm"])
    unit.pm_user_id = user.id
    unit.stage = Stage.IN_PROGRESS.value
    session.flush()
    return user


@pytest.fixture
def leasing(session: Session) -> User:
    return _user(session, "leasing@example.com", ["leasing"])


@pytest.fixture
def admin(session: Session) -> User:
    return _user(session, "admin@example.com", ["admin"])


def _stage(s: Session, unit: Unit, stage: Stage) -> None:
    unit.stage = stage.value
    s.flush()


def _log(s: Session, action: str) -> list[Activity]:
    return list(s.scalars(select(Activity).where(Activity.action == action)))


# --- ready-to-lease date -----------------------------------------------------------------------


def test_pm_sets_ready_by_and_it_is_logged(session: Session, unit: Unit, pm: User) -> None:
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)
    later = NEXT_MONTH + timedelta(days=4)
    set_ready_by(session, unit.id, later, actor_id=pm.id, today=TODAY)

    assert unit.ready_by == later
    assert [(a.actor_user_id, a.detail) for a in _log(session, "ready_by_changed")] == [
        (pm.id, {"old": None, "new": "2027-01-23"}),
        (pm.id, {"old": "2027-01-23", "new": "2027-01-27"}),
    ]


def test_saving_the_same_date_again_is_not_logged(session: Session, unit: Unit, pm: User) -> None:
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)
    # A month later the stored date has passed: saving the page unchanged is still fine.
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=NEXT_MONTH + timedelta(days=9))

    assert len(_log(session, "ready_by_changed")) == 1


def test_ready_by_today_is_allowed(session: Session, unit: Unit, pm: User) -> None:
    set_ready_by(session, unit.id, TODAY, actor_id=pm.id, today=TODAY)

    assert unit.ready_by == TODAY


def test_ready_by_in_the_past_is_refused_and_unchanged(
    session: Session, unit: Unit, pm: User
) -> None:
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)

    with pytest.raises(ValueError, match="The ready-to-lease date can't be in the past"):
        set_ready_by(session, unit.id, TODAY - timedelta(days=1), actor_id=pm.id, today=TODAY)

    assert unit.ready_by == NEXT_MONTH


def test_ready_by_more_than_two_years_ahead_is_refused(
    session: Session, unit: Unit, pm: User
) -> None:
    limit = TODAY + timedelta(days=MAX_AHEAD_DAYS)
    set_ready_by(session, unit.id, limit, actor_id=pm.id, today=TODAY)

    with pytest.raises(ValueError, match="at most 730 days ahead"):
        set_ready_by(session, unit.id, limit + timedelta(days=1), actor_id=pm.id, today=TODAY)

    assert unit.ready_by == limit


@pytest.mark.parametrize("stage", [Stage.DRAFT, Stage.IN_PROGRESS])
def test_ready_by_can_be_cleared_before_the_work_is_complete(
    session: Session, unit: Unit, pm: User, stage: Stage
) -> None:
    _stage(session, unit, stage)
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)

    set_ready_by(session, unit.id, None, actor_id=pm.id, today=TODAY)

    assert unit.ready_by is None


@pytest.mark.parametrize("stage", [Stage.COMPLETE, Stage.QA_REVIEW])
def test_clearing_ready_by_after_complete_is_refused(
    session: Session, unit: Unit, pm: User, stage: Stage
) -> None:
    unit.ready_by = NEXT_MONTH
    _stage(session, unit, stage)

    with pytest.raises(ValueError, match="can't be cleared"):
        set_ready_by(session, unit.id, None, actor_id=pm.id, today=TODAY)

    assert unit.ready_by == NEXT_MONTH


@pytest.mark.parametrize("stage", [Stage.COMPLETE, Stage.QA_REVIEW])
def test_ready_by_can_still_be_moved_during_qa(
    session: Session, unit: Unit, pm: User, stage: Stage
) -> None:
    _stage(session, unit, stage)

    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)

    assert unit.ready_by == NEXT_MONTH


@pytest.mark.parametrize("when", [NEXT_MONTH, None])
def test_ready_by_is_fixed_once_ready_to_lease(
    session: Session, unit: Unit, pm: User, when: date | None
) -> None:
    unit.ready_by = TODAY
    _stage(session, unit, Stage.READY_TO_LEASE)

    with pytest.raises(ValueError, match="ready to lease"):
        set_ready_by(session, unit.id, when, actor_id=pm.id, today=TODAY)

    assert unit.ready_by == TODAY


def test_other_pm_cannot_set_ready_by(session: Session, unit: Unit, pm: User, admin: User) -> None:
    other = _user(session, "other.pm@example.com", ["pm"])

    for user in (other, admin):
        with pytest.raises(PermissionError):
            set_ready_by(session, unit.id, NEXT_MONTH, actor_id=user.id, today=TODAY)

    assert unit.ready_by is None


def test_unknown_unit_is_lookup_error(session: Session, pm: User) -> None:
    with pytest.raises(LookupError):
        set_ready_by(session, "no-such-unit", NEXT_MONTH, actor_id=pm.id, today=TODAY)


# --- move-in date ------------------------------------------------------------------------------


def test_pm_sets_move_in_at_any_stage_even_in_the_past(
    session: Session, unit: Unit, pm: User
) -> None:
    _stage(session, unit, Stage.DRAFT)
    past = TODAY - timedelta(days=40)  # a tenant already in

    set_move_in(session, unit.id, past, actor_id=pm.id, today=TODAY)

    assert unit.move_in_on == past
    assert [a.detail for a in _log(session, "move_in_changed")] == [
        {"old": None, "new": past.isoformat()}
    ]


def test_move_in_more_than_two_years_ahead_is_refused(
    session: Session, unit: Unit, pm: User
) -> None:
    with pytest.raises(ValueError, match="at most 730 days ahead"):
        set_move_in(
            session,
            unit.id,
            TODAY + timedelta(days=MAX_AHEAD_DAYS + 1),
            actor_id=pm.id,
            today=TODAY,
        )

    assert unit.move_in_on is None


@pytest.mark.parametrize("role", ["leasing", "admin"])
def test_leasing_sets_move_in_only_when_ready(
    session: Session, unit: Unit, pm: User, role: str
) -> None:
    user = _user(session, f"{role}.1@example.com", [role])

    with pytest.raises(PermissionError):
        set_move_in(session, unit.id, NEXT_MONTH, actor_id=user.id, today=TODAY)
    assert unit.move_in_on is None

    _stage(session, unit, Stage.READY_TO_LEASE)
    set_move_in(session, unit.id, NEXT_MONTH, actor_id=user.id, today=TODAY)
    assert unit.move_in_on == NEXT_MONTH


def test_an_inactive_leasing_user_cannot_set_move_in(
    session: Session, unit: Unit, pm: User
) -> None:
    gone = _user(session, "gone@example.com", ["leasing"], active=False)
    _stage(session, unit, Stage.READY_TO_LEASE)

    with pytest.raises(PermissionError):
        set_move_in(session, unit.id, NEXT_MONTH, actor_id=gone.id, today=TODAY)


# --- leased ------------------------------------------------------------------------------------


def test_mark_leased_then_undo(session: Session, unit: Unit, pm: User, leasing: User) -> None:
    _stage(session, unit, Stage.READY_TO_LEASE)

    mark_leased(
        session, unit.id, actor_id=leasing.id, leased_on=TODAY, move_in_on=NEXT_MONTH, today=TODAY
    )

    assert (unit.leased_on, unit.move_in_on, unit.stage) == (TODAY, NEXT_MONTH, "ready_to_lease")
    assert [a.detail for a in _log(session, "unit_leased")] == [
        {"old": None, "new": TODAY.isoformat()}
    ]
    assert len(_log(session, "move_in_changed")) == 1

    undo_leased(session, unit.id, actor_id=leasing.id)

    assert (unit.leased_on, unit.move_in_on) == (None, NEXT_MONTH)
    assert [a.detail for a in _log(session, "unit_lease_undone")] == [
        {"old": TODAY.isoformat(), "new": None}
    ]


def test_mark_leased_without_a_move_in_date_keeps_the_one_there(
    session: Session, unit: Unit, pm: User, admin: User
) -> None:
    unit.move_in_on = NEXT_MONTH
    _stage(session, unit, Stage.READY_TO_LEASE)

    mark_leased(session, unit.id, actor_id=admin.id, leased_on=TODAY, move_in_on=None, today=TODAY)

    assert (unit.leased_on, unit.move_in_on) == (TODAY, NEXT_MONTH)
    assert _log(session, "move_in_changed") == []


def test_mark_leased_twice_is_refused(
    session: Session, unit: Unit, pm: User, leasing: User
) -> None:
    _stage(session, unit, Stage.READY_TO_LEASE)
    first = TODAY - timedelta(days=1)
    mark_leased(
        session, unit.id, actor_id=leasing.id, leased_on=first, move_in_on=None, today=TODAY
    )

    with pytest.raises(ValueError, match="already marked leased"):
        mark_leased(
            session, unit.id, actor_id=leasing.id, leased_on=TODAY, move_in_on=None, today=TODAY
        )

    assert unit.leased_on == first


@pytest.mark.parametrize("stage", [Stage.QA_REVIEW, Stage.IN_PROGRESS])
def test_only_a_ready_unit_can_be_leased(
    session: Session, unit: Unit, pm: User, leasing: User, stage: Stage
) -> None:
    _stage(session, unit, stage)

    with pytest.raises(ValueError, match="ready to lease"):
        mark_leased(
            session, unit.id, actor_id=leasing.id, leased_on=TODAY, move_in_on=None, today=TODAY
        )

    assert unit.leased_on is None


def test_leased_date_cannot_be_in_the_future(
    session: Session, unit: Unit, pm: User, leasing: User
) -> None:
    _stage(session, unit, Stage.READY_TO_LEASE)

    with pytest.raises(ValueError, match="can't be in the future"):
        mark_leased(
            session,
            unit.id,
            actor_id=leasing.id,
            leased_on=TODAY + timedelta(days=1),
            move_in_on=None,
            today=TODAY,
        )

    assert unit.leased_on is None


def test_a_bad_move_in_date_leaves_the_unit_unleased(
    session: Session, unit: Unit, pm: User, leasing: User
) -> None:
    _stage(session, unit, Stage.READY_TO_LEASE)

    with pytest.raises(ValueError, match="at most 730 days ahead"):
        mark_leased(
            session,
            unit.id,
            actor_id=leasing.id,
            leased_on=TODAY,
            move_in_on=TODAY + timedelta(days=MAX_AHEAD_DAYS + 1),
            today=TODAY,
        )

    assert (unit.leased_on, unit.move_in_on) == (None, None)


def test_the_units_pm_cannot_mark_it_leased(session: Session, unit: Unit, pm: User) -> None:
    _stage(session, unit, Stage.READY_TO_LEASE)

    with pytest.raises(PermissionError):
        mark_leased(session, unit.id, actor_id=pm.id, leased_on=TODAY, move_in_on=None, today=TODAY)
    with pytest.raises(PermissionError):
        undo_leased(session, unit.id, actor_id=pm.id)


def test_undo_without_a_lease_is_refused(
    session: Session, unit: Unit, pm: User, leasing: User
) -> None:
    _stage(session, unit, Stage.READY_TO_LEASE)

    with pytest.raises(ValueError, match="isn't marked leased"):
        undo_leased(session, unit.id, actor_id=leasing.id)


# --- work complete needs the date --------------------------------------------------------------


def _line_in(s: Session, unit: Unit, room: str) -> None:
    s.add(
        ScopeLine(
            unit_id=unit.id,
            room=room,
            tier="mid",
            description="Paint the walls",
            qty_unit="each",
            measured_qty=Decimal("1"),
            materials=Decimal("100"),
            labor=Decimal("0"),
            total=Decimal("100"),
            procurement_needed=False,
            included=True,
            status="approved",
        )
    )
    s.flush()


def test_work_complete_without_ready_by_names_both_reasons(
    session: Session, unit: Unit, pm: User
) -> None:
    _line_in(session, unit, "Kitchen")  # no after photo there

    with pytest.raises(GuardFailed) as caught:
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)

    assert caught.value.reasons == [
        "no 'after' media yet for rooms with approved scope: Kitchen",
        "Set the ready-to-lease date first",
    ]
    assert unit.stage == Stage.IN_PROGRESS.value


def test_work_complete_with_the_date_goes_through(session: Session, unit: Unit, pm: User) -> None:
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)

    mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)

    assert unit.stage == Stage.COMPLETE.value
    assert session.scalars(select(Job.kind)).all() == ["qa_unit"]


def test_work_complete_locks_the_unit_before_reading_its_date(
    session: Session, unit: Unit, pm: User
) -> None:
    """On PostgreSQL a clear of the date in another tab must wait for this request (SQLite takes
    the write lock at BEGIN, so only the locking read can be checked here)."""
    set_ready_by(session, unit.id, NEXT_MONTH, actor_id=pm.id, today=TODAY)
    seen: list[tuple[str, bool]] = []

    def record(state: Any) -> None:
        if state.is_select:
            locked = getattr(state.statement, "_for_update_arg", None) is not None
            froms = state.statement.get_final_froms()
            seen.extend((getattr(f, "name", ""), locked) for f in froms)

    event.listen(session, "do_orm_execute", record)
    try:
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    finally:
        event.remove(session, "do_orm_execute", record)

    assert seen[0] == ("units", True)
