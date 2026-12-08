"""Putting test users in a unit's slots, so they may open and work on it."""

from collections.abc import Callable
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Approval, Unit, User
from reno_agents.services.access import can_see

LoginAs = Callable[..., User]  # as in tests/web/conftest.py; tests/qa imports this module too

_SLOTS = {
    "pm": "pm_user_id",
    "field_inspector": "inspector_user_id",
    "qa_reviewer": "qa_user_id",
}


def _decided_approval(unit_id: str, user: User) -> Approval:
    """How an asset manager, who has no slot, is on a unit. It adds nothing to anyone's inbox."""
    return Approval(
        unit_id=unit_id,
        kind="scope",
        total=Decimal("1.00"),
        decision="approved",
        decided_by=user.id,
    )


def assign(factory: sessionmaker[Session], unit_id: str, *users: User) -> None:
    """Each user takes the slot of every working role they hold, replacing whoever was there."""
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        for user in users:
            for role, column in _SLOTS.items():
                if role in user.roles:
                    setattr(unit, column, user.id)
            if "asset_manager" in user.roles:
                s.add(_decided_approval(unit_id, user))
        s.commit()


def put(factory: sessionmaker[Session], unit_id: str, **slots: User | None) -> None:
    """Set exactly the named slots (``pm``, ``inspector``, ``qa``); ``None`` empties one."""
    columns = {"pm": "pm_user_id", "inspector": "inspector_user_id", "qa": "qa_user_id"}
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        for slot, user in slots.items():
            setattr(unit, columns[slot], user.id if user else None)
        s.commit()


def assign_free(factory: sessionmaker[Session], user: User) -> None:
    """On every unit there is, the user takes each empty slot of their roles."""
    with factory() as s:
        for unit in s.scalars(select(Unit)).all():
            for role, column in _SLOTS.items():
                if role in user.roles and getattr(unit, column) is None:
                    setattr(unit, column, user.id)
            s.flush()
            if "asset_manager" in user.roles and not can_see(s, user, unit.id):
                s.add(_decided_approval(unit.id, user))
        s.commit()


def seated(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """``login_as`` that also puts the user on the units which exist when they sign in.

    A test module opts in by overriding the ``login_as`` fixture with this. A unit made later
    needs ``assign``.
    """

    def do(*roles: str, on: TestClient | None = None) -> User:
        user = login_as(*roles, on=on)
        assign_free(factory, user)
        return user

    return do


def unassign_all(factory: sessionmaker[Session], unit_id: str) -> None:
    """Empty every slot and leave no approval an asset manager could see the unit through."""
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.pm_user_id = unit.inspector_user_id = unit.qa_user_id = None
        for approval in s.scalars(select(Approval).where(Approval.unit_id == unit_id)):
            approval.decided_by = None
            if approval.decision == "pending":
                approval.decision = "approved"
        s.commit()
