"""Builders for the tracking and change-request web tests (Task 12): a unit that is in progress.

Everything goes through the Phase 2 services, so the state is the one a real unit reaches: scope
submitted (the sample plan totals 3172.00, under the approval threshold), POs signed, tasks
created. No model is called.
"""

import hashlib
from datetime import date
from decimal import Decimal

import pytest
from plan_support import (
    TODAY,
    PlannedUnit,
    make_planned_unit,
    reference,
    start_work,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Media, Task, Unit
from reno_agents.services.planning import ScopeSelection, submit_scope

__all__ = [
    "TODAY",
    "PlannedUnit",
    "add_after_media",
    "approved_unit_without_po",
    "in_progress_unit",
    "submit_only_the_procurement_line",
    "submit_through_service",
    "task_ids",
]


@pytest.fixture
def pin_tracking_today(monkeypatch: pytest.MonkeyPatch) -> date:
    """Pin "today" in the tracking and change-request routes (the sample catalog is in date)."""
    for module in ("tracking", "changes"):
        monkeypatch.setattr(
            f"reno_agents.web.routes.{module}.local_today", lambda settings: TODAY, raising=True
        )
    return TODAY


def in_progress_unit(
    factory: sessionmaker[Session], settings: Settings, *, pm_id: str, code: str = "U-TRACK-1"
) -> PlannedUnit:
    """A unit in stage ``in_progress`` (scope approved at once, every PO signed)."""
    planned = make_planned_unit(factory, settings, pm_user_id=pm_id, code=code, label="Track unit")
    submit_through_service(factory, settings, planned, pm_id=pm_id)
    start_work(factory, planned, pm_id=pm_id)
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None and unit.stage == "in_progress", unit.stage if unit else None
        unit.ready_by = date(2027, 6, 30)  # work can't be marked complete without it
        s.commit()
    return planned


def submit_only_the_procurement_line(
    factory: sessionmaker[Session], settings: Settings, planned: PlannedUnit, *, pm_id: str
) -> None:
    """Submit a scope of just the line that needs procurement: no PO is drafted, so it is
    ``approved`` and only ``start_work`` can move it on."""
    selection = ScopeSelection(
        included_line_ids=frozenset({planned.lines["odd"]}),
        swaps={},
        estimates={planned.lines["odd"]: Decimal("500")},
    )
    with factory() as s:
        stage = submit_scope(
            s,
            planned.unit_id,
            selection,
            actor_id=pm_id,
            settings=settings,
            ref=reference(settings),
            today=TODAY,
        )
        s.commit()
    assert stage.value == "approved"


def approved_unit_without_po(
    factory: sessionmaker[Session], settings: Settings, *, pm_id: str, code: str = "U-TRACK-2"
) -> PlannedUnit:
    """An ``approved`` unit whose only line needs procurement, so no PO is drafted."""
    planned = make_planned_unit(factory, settings, pm_user_id=pm_id, code=code, label="No PO unit")
    submit_only_the_procurement_line(factory, settings, planned, pm_id=pm_id)
    return planned


def add_after_media(factory: sessionmaker[Session], unit_id: str, *rooms: str) -> None:
    """One ``after`` photo row per room (``mark_work_complete`` only reads the rows)."""
    with factory() as s:
        for room in rooms:
            media_id = f"after-{room}".replace(" ", "-").lower()
            s.add(
                Media(
                    unit_id=unit_id,
                    phase="after",
                    room=room,
                    kind="photo",
                    mime="image/jpeg",
                    storage_key=f"{unit_id}/{media_id}.jpg",
                    sha256=hashlib.sha256(f"{unit_id}{media_id}".encode()).hexdigest(),
                    bytes=1,
                )
            )
        s.commit()


def task_ids(factory: sessionmaker[Session], unit_id: str) -> list[str]:
    with factory() as s:
        return list(s.scalars(select(Task.id).where(Task.unit_id == unit_id).order_by(Task.id)))
