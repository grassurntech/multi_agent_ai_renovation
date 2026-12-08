"""Route dependencies: unit lookup, ownership through the unit, roles, and the request session."""

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from reno_agents.db.models import (
    Issue,
    Media,
    MediaFrame,
    PoLine,
    PurchaseOrder,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.services.users import create_user
from reno_agents.web.deps import has_role, owned, unit_for


def _unit(s: Session, code: str) -> Unit:
    u = Unit(code=code, label=code)
    s.add(u)
    s.flush()
    return u


def _line(s: Session, unit: Unit) -> ScopeLine:
    line = ScopeLine(
        unit_id=unit.id, tier="high", description="d", measured_qty=Decimal(1), qty_unit="ea",
        materials=Decimal(0), labor=Decimal(0), total=Decimal(0), procurement_needed=False,
    )  # fmt: skip
    s.add(line)
    s.flush()
    return line


def test_unit_for(session: Session) -> None:
    u = _unit(session, "U-1")
    pm, other = (
        create_user(
            session, email=f"{name}@example.com", display_name=name, roles=["pm"], password=None
        )
        for name in ("mine", "theirs")
    )
    u.pm_user_id = pm.id
    session.flush()
    assert unit_for(u.id, pm, session) is u
    for unit_id, user in (("missing", pm), (u.id, other)):
        with pytest.raises(HTTPException) as exc:
            unit_for(unit_id, user, session)
        assert (exc.value.status_code, exc.value.detail) == (404, "Not found")


def test_owned_direct_and_through_joins(session: Session) -> None:
    mine, other = _unit(session, "U-1"), _unit(session, "U-2")
    issue = Issue(unit_id=other.id, room="Kitchen", category="c", description="d",
                  severity="minor", confidence=0.9, source="manual")  # fmt: skip
    media = Media(unit_id=other.id, phase="before", kind="photo", mime="image/jpeg",
                  storage_key="k", sha256="f" * 64, bytes=1)  # fmt: skip
    session.add_all([issue, media])
    session.flush()
    frame = MediaFrame(media_id=media.id, ts_s=Decimal("1.0"), storage_key="kf")
    line = _line(session, other)
    po = PurchaseOrder(unit_id=other.id, supplier="Sample Supply", total=Decimal(0))
    session.add_all([frame, po])
    session.flush()
    po_line = PoLine(po_id=po.id, scope_line_id=line.id, sku="X", qty=1, unit_cost=Decimal(0),
                     amount=Decimal(0))  # fmt: skip
    task = Task(unit_id=other.id, scope_line_id=line.id, trade="paint", hours=Decimal(1),
                remaining_hours=Decimal(1), planned_start=date(2026, 12, 1),
                planned_finish=date(2026, 12, 1))  # fmt: skip
    session.add_all([po_line, task])
    session.flush()

    for model, obj in [(Issue, issue), (Media, media), (MediaFrame, frame), (ScopeLine, line),
                       (PurchaseOrder, po), (PoLine, po_line), (Task, task)]:  # fmt: skip
        assert owned(session, model, obj.id, other.id) is obj
        with pytest.raises(HTTPException) as exc:
            owned(session, model, obj.id, mine.id)  # an id from another unit
        assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        owned(session, Issue, "no-such-id", other.id)


def test_has_role_admin_does_not_imply_others() -> None:
    admin = User(email="a@example.com", display_name="A", roles=["admin"])
    assert has_role(admin, "admin")
    assert not has_role(admin, "pm")
    assert not has_role(User(email="b@example.com", display_name="B", roles=None), "pm")


def test_require_roles_dependency() -> None:
    # Covered route by route in test_access_matrix; here only the dependency's own contract.
    from reno_agents.web.deps import require_roles

    dep = require_roles("pm", "admin")
    pm = User(email="p@example.com", display_name="P", roles=["pm"])
    leasing = User(email="l@example.com", display_name="L", roles=["leasing"])
    assert dep(pm) is pm
    with pytest.raises(HTTPException) as exc:
        dep(leasing)
    assert exc.value.status_code == 403


def test_require_roles_refuses_unknown_role_names() -> None:
    from reno_agents.web.deps import require_roles

    with pytest.raises(ValueError):
        require_roles("pm", "superuser")
