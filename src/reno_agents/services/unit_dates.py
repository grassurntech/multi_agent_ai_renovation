"""A unit's ready-to-lease and move-in dates, and the leased mark (delivery and oversight §1).

Leased is a date, not a stage: the unit stays ready to lease. Every change is one ``activity``
row holding the old and new date. These functions flush but never commit.
"""

from datetime import date, timedelta

from sqlalchemy.orm import Session

from reno_agents.db.models import Unit
from reno_agents.domain.enums import Stage
from reno_agents.services.access import ADMIN, LEASING, PM
from reno_agents.services.activity import log_activity
from reno_agents.services.planning import active_user_with_role, lock_unit

MAX_AHEAD_DAYS = 730

READY_BY_CHANGED = "ready_by_changed"
MOVE_IN_CHANGED = "move_in_changed"
UNIT_LEASED = "unit_leased"
UNIT_LEASE_UNDONE = "unit_lease_undone"

# Once the work is complete the date is needed (QA has started against it), so it can be moved
# but not cleared.
_NEEDS_READY_BY = (Stage.COMPLETE, Stage.QA_REVIEW)


def set_ready_by(
    s: Session, unit_id: str, when: date | None, *, actor_id: str, today: date
) -> Unit:
    """The unit's PM sets, moves or clears (None) the date the unit should reach leasing.

    ``PermissionError`` for anyone else. ``ValueError`` for a new date in the past or too far
    ahead, for clearing it once the work is complete, and once the unit is ready to lease.
    """
    unit = lock_unit(s, unit_id)
    if not _is_unit_pm(s, unit, actor_id):
        raise PermissionError("only the unit's PM can set the ready-to-lease date")
    stage = Stage(unit.stage)
    if stage is Stage.READY_TO_LEASE:
        raise ValueError("The unit is already ready to lease, so the date can't be changed")
    if when == unit.ready_by:
        return unit
    if when is None:
        if stage in _NEEDS_READY_BY:
            raise ValueError("The ready-to-lease date can't be cleared once the work is complete")
    else:
        if when < today:
            raise ValueError("The ready-to-lease date can't be in the past")
        _require_not_too_far(when, today, "ready-to-lease date")
    old, unit.ready_by = unit.ready_by, when
    _log(s, unit, actor_id, READY_BY_CHANGED, old, when)
    return unit


def set_move_in(s: Session, unit_id: str, when: date | None, *, actor_id: str, today: date) -> Unit:
    """Set or clear the tenant's move-in date.

    The unit's PM may at any stage; a leasing user or an admin while it is ready to lease. The date
    may be in the past (a tenant already in).
    """
    unit = lock_unit(s, unit_id)
    leasing = Stage(unit.stage) is Stage.READY_TO_LEASE and _is_leasing(s, actor_id)
    if not leasing and not _is_unit_pm(s, unit, actor_id):
        raise PermissionError("only the unit's PM, or leasing once it is ready, can set this date")
    if when is not None:
        _require_not_too_far(when, today, "move-in date")
    _change_move_in(s, unit, when, actor_id)
    return unit


def mark_leased(
    s: Session,
    unit_id: str,
    *,
    actor_id: str,
    leased_on: date,
    move_in_on: date | None,
    today: date,
) -> Unit:
    """A leasing user or admin marks a ready unit leased, optionally with a move-in date.

    A ``move_in_on`` of None leaves any date already there.
    """
    unit = lock_unit(s, unit_id)
    _require_ready_for_leasing(s, unit, actor_id)
    if unit.leased_on is not None:
        raise ValueError("The unit is already marked leased")
    if leased_on > today:
        raise ValueError("The leased date can't be in the future")
    if move_in_on is not None:
        _require_not_too_far(move_in_on, today, "move-in date")
    unit.leased_on = leased_on
    _log(s, unit, actor_id, UNIT_LEASED, None, leased_on)
    if move_in_on is not None:
        _change_move_in(s, unit, move_in_on, actor_id)
    return unit


def undo_leased(s: Session, unit_id: str, *, actor_id: str) -> Unit:
    """Take the leased mark off again. The move-in date stays."""
    unit = lock_unit(s, unit_id)
    _require_ready_for_leasing(s, unit, actor_id)
    if unit.leased_on is None:
        raise ValueError("The unit isn't marked leased")
    old, unit.leased_on = unit.leased_on, None
    _log(s, unit, actor_id, UNIT_LEASE_UNDONE, old, None)
    return unit


def _is_unit_pm(s: Session, unit: Unit, user_id: str) -> bool:
    return active_user_with_role(s, user_id, PM) is not None and unit.pm_user_id == user_id


def _is_leasing(s: Session, user_id: str) -> bool:
    return any(active_user_with_role(s, user_id, role) is not None for role in (LEASING, ADMIN))


def _require_ready_for_leasing(s: Session, unit: Unit, user_id: str) -> None:
    if not _is_leasing(s, user_id):
        raise PermissionError("only leasing or an admin can do this")
    if Stage(unit.stage) is not Stage.READY_TO_LEASE:
        raise ValueError("The unit isn't ready to lease")


def _require_not_too_far(when: date, today: date, what: str) -> None:
    if when > today + timedelta(days=MAX_AHEAD_DAYS):
        raise ValueError(f"The {what} can be at most {MAX_AHEAD_DAYS} days ahead")


def _change_move_in(s: Session, unit: Unit, when: date | None, actor_id: str) -> None:
    if when == unit.move_in_on:
        return
    old, unit.move_in_on = unit.move_in_on, when
    _log(s, unit, actor_id, MOVE_IN_CHANGED, old, when)


def _log(
    s: Session, unit: Unit, actor_id: str, action: str, old: date | None, new: date | None
) -> None:
    s.flush()
    log_activity(s, unit.id, actor_id=actor_id, action=action, detail={"old": old, "new": new})
