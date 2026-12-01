"""``log_activity``: one row per human action that isn't a stage change."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import Activity, Unit, User
from reno_agents.services.activity import log_activity


def test_log_activity_writes_a_row(session: Session, unit: Unit) -> None:
    user = User(email="pm@example.com", display_name="PM", roles=["pm"])
    session.add(user)
    session.flush()
    log_activity(
        session, unit.id, actor_id=user.id, action="installed_item",
        detail={"sku": "PNT-001", "qty": Decimal("2.5"), "on": date(2026, 12, 1), "n": 3},
    )  # fmt: skip
    row = session.scalars(select(Activity)).one()
    assert (row.unit_id, row.actor_user_id, row.action) == (unit.id, user.id, "installed_item")
    # Decimals and dates are stored as strings, so the JSON column round-trips exactly.
    assert row.detail == {"sku": "PNT-001", "qty": "2.5", "on": "2026-12-01", "n": 3}
    assert row.at.tzinfo is not None


def test_log_activity_without_actor(session: Session, unit: Unit) -> None:
    log_activity(session, unit.id, actor_id=None, action="system_note", detail={})
    assert session.scalars(select(Activity)).one().actor_user_id is None


@pytest.mark.parametrize("action", ["", "   ", "x" * 65, "two\nlines"])
def test_log_activity_refuses_bad_action(session: Session, unit: Unit, action: str) -> None:
    with pytest.raises(ValueError, match="action"):
        log_activity(session, unit.id, actor_id=None, action=action, detail={})


def test_log_activity_refuses_unserialisable_detail(session: Session, unit: Unit) -> None:
    with pytest.raises(TypeError):
        log_activity(session, unit.id, actor_id=None, action="x", detail={"obj": object()})


def test_log_activity_unknown_unit(session: Session) -> None:
    with pytest.raises(LookupError):
        log_activity(session, "no-such-unit", actor_id=None, action="x", detail={})
