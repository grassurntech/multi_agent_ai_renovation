"""Who sees which unit, and who holds which slot on it (design: unit-assignment).

The visibility rule is written once, as the SQL condition ``visible``: lists filter with it and
``can_see`` asks it about one unit. A slot counts only while its person is active and still holds
the role. Leasing is not part of it: a ready unit gives leasing its own view, never the unit.
"""

from sqlalchemy import ColumnElement, and_, false, or_, select, true
from sqlalchemy.orm import Session

from reno_agents.db.models import Approval, Unit, User

ADMIN = "admin"
PM = "pm"
INSPECTOR = "field_inspector"
REVIEWER = "qa_reviewer"
ASSET_MANAGER = "asset_manager"
LEASING = "leasing"

# A decision a person made. An automatic approval is not one, although it records who submitted
# the plan as its decider.
_DECIDED_BY_A_PERSON = ("approved", "rejected")


def holds(user: User | None, role: str) -> bool:
    """An active user who has ``role``."""
    return user is not None and user.active and isinstance(user.roles, list) and role in user.roles


def is_pm(unit: Unit, user: User) -> bool:
    return holds(user, PM) and unit.pm_user_id == user.id


def is_inspector(unit: Unit, user: User) -> bool:
    return holds(user, INSPECTOR) and unit.inspector_user_id == user.id


def is_reviewer(unit: Unit, user: User) -> bool:
    return holds(user, REVIEWER) and unit.qa_user_id == user.id


def is_worker(unit: Unit, user: User) -> bool:
    """Who may add photos and review issues: the unit's inspector or its PM."""
    return is_inspector(unit, user) or is_pm(unit, user)


def _any(conditions: list[ColumnElement[bool]]) -> ColumnElement[bool]:
    return or_(*conditions) if conditions else false()


def workable(user: User) -> ColumnElement[bool]:
    """A condition over ``Unit``: the units where ``is_worker``."""
    conditions: list[ColumnElement[bool]] = []
    if holds(user, PM):
        conditions.append(Unit.pm_user_id == user.id)
    if holds(user, INSPECTOR):
        conditions.append(Unit.inspector_user_id == user.id)
    return _any(conditions)


def visible(user: User) -> ColumnElement[bool]:
    """A condition over ``Unit``: the units this user may open."""
    if holds(user, ADMIN):
        return true()
    conditions: list[ColumnElement[bool]] = [workable(user)]
    if holds(user, REVIEWER):
        conditions.append(Unit.qa_user_id == user.id)
    if holds(user, ASSET_MANAGER):
        # Waiting for a decision, or decided by them.
        decided = and_(Approval.decided_by == user.id, Approval.decision.in_(_DECIDED_BY_A_PERSON))
        conditions.append(
            select(Approval.id)
            .where(Approval.unit_id == Unit.id, or_(Approval.decision == "pending", decided))
            .exists()
        )
    return or_(*conditions)


def can_see(s: Session, user: User, unit_id: str) -> bool:
    return s.scalar(select(Unit.id).where(Unit.id == unit_id, visible(user))) is not None


def visible_units(s: Session, user: User) -> list[Unit]:
    return sorted(s.scalars(select(Unit).where(visible(user))), key=lambda u: (u.code, u.id))
