"""Access-matrix rows for ``web/routes/{tracking,changes}.py`` (Task 12).

Each row's ``params`` hook moves the matrix unit to the state the route needs (approved with no
PO, in progress, in progress with after photos) and creates the objects the path names. The
harness assigns the row's user to the unit afterwards; the unit-PM rule itself is tested in
``test_slot_actions.py``. Line ids are fixed (``trk-<name>``) so the rows' form data can name
them.
"""

from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal

from access_matrix import Row, World
from plan_support import PlannedUnit, add_plan_lines, sample_settings, start_work
from tracking_support import (
    add_after_media,
    submit_only_the_procurement_line,
    submit_through_service,
)

from reno_agents.db.models import Task, TaskLink, Unit, User
from reno_agents.domain.enums import Event
from reno_agents.services.units import apply_event
from reno_agents.services.users import create_user

PREFIX = "trk-"
NAMES = ("paint", "trim", "dish", "floor", "odd", "spare")
READERS = frozenset({"field_inspector", "pm", "asset_manager", "qa_reviewer", "admin"})
PM = frozenset({"pm"})
SEE_OTHER = frozenset({303})


def _planned(world: World) -> PlannedUnit:
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
        apply_event(s, unit.id, Event.PLANNER_RUN, actor_id=None)
        add_plan_lines(s, unit.id, sample_settings(), id_prefix=PREFIX)
        s.commit()
    return PlannedUnit(world.unit_id, {name: f"{PREFIX}{name}" for name in NAMES})


def _setup_pm(world: World) -> str:
    """A PM to build the state with, named as the unit's PM (the harness replaces them)."""
    with world.factory() as s:
        user = create_user(
            s, email="setup-pm-tracking@example.com", display_name="Setup PM", roles=["pm"],
            password=None,
        )  # fmt: skip
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.pm_user_id = user.id
        s.commit()
        return user.id


def _in_progress(world: World) -> PlannedUnit:
    planned = _planned(world)
    pm_id = _setup_pm(world)
    submit_through_service(world.factory, sample_settings(), planned, pm_id=pm_id)
    start_work(world.factory, planned, pm_id=pm_id)
    return planned


def _unit(world: World, user: User | None) -> Mapping[str, str]:
    _in_progress(world)
    return {"unit_id": world.unit_id}


def _task(world: World, user: User | None) -> Mapping[str, str]:
    _in_progress(world)
    with world.factory() as s:
        task = s.query(Task).filter(Task.unit_id == world.unit_id).first()
        assert task is not None
        return {"unit_id": world.unit_id, "task_id": task.id}


def _line(name: str) -> Callable[[World, User | None], Mapping[str, str]]:
    def params(world: World, user: User | None) -> Mapping[str, str]:
        _in_progress(world)
        return {"unit_id": world.unit_id, "line_id": f"{PREFIX}{name}"}

    return params


def _completable(world: World, user: User | None) -> Mapping[str, str]:
    _in_progress(world)
    add_after_media(world.factory, world.unit_id, "Kitchen", "Living")
    with world.factory() as s:  # and a ready-to-lease date, which work complete needs
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.ready_by = date(2027, 6, 30)
        s.commit()
    return {"unit_id": world.unit_id}


def _no_po(world: World, user: User | None) -> Mapping[str, str]:
    planned = _planned(world)
    submit_only_the_procurement_line(
        world.factory, sample_settings(), planned, pm_id=_setup_pm(world)
    )
    return {"unit_id": world.unit_id}


def _linked(*, with_link: bool) -> Callable[[World, User | None], Mapping[str, str]]:
    """In progress, with two more tasks of fixed ids (and, if asked, a link between them)."""

    def params(world: World, user: User | None) -> Mapping[str, str]:
        _in_progress(world)
        with world.factory() as s:
            unit = s.get(Unit, world.unit_id)
            assert unit is not None
            line_id = s.query(Task.scope_line_id).filter(Task.unit_id == unit.id).first()
            assert line_id is not None
            for task_id in ("ln-before", "ln-after"):
                s.add(
                    Task(
                        id=task_id,
                        unit_id=unit.id,
                        scope_line_id=line_id[0],
                        trade="clean",
                        hours=Decimal("1"),
                        remaining_hours=Decimal("1"),
                        planned_start=date(2026, 12, 1),
                        planned_finish=date(2026, 12, 1),
                    )
                )
            s.flush()
            values = {"unit_id": unit.id, "task_id": "ln-after"}
            if with_link:
                link = TaskLink(
                    unit_id=unit.id, before_task_id="ln-before", after_task_id="ln-after"
                )
                s.add(link)
                s.flush()
                values["link_id"] = link.id
            s.commit()
        return values

    return params


ROWS: list[Row] = [
    Row("GET", "/units/{unit_id}/tracking", READERS, ok=frozenset({200}), params=_unit),
    Row(
        "POST",
        "/units/{unit_id}/tasks/{task_id}/status",
        PM,
        ok=SEE_OTHER,
        data={"status": "in_progress", "remaining_hours": "2"},
        params=_task,
    ),
    Row(
        "POST",
        "/units/{unit_id}/lines/{line_id}/cost",
        PM,
        ok=SEE_OTHER,
        data={"kind": "materials", "amount": "10.00", "invoice_ref": "M-1"},
        params=_line("paint"),
    ),
    Row(
        "POST",
        "/units/{unit_id}/invoices",
        PM,
        ok=SEE_OTHER,
        data={
            "invoice_ref": "M-INV",
            "kind": "labor",
            "total": "30.00",
            f"split_{PREFIX}paint": "10.00",
            f"split_{PREFIX}trim": "20.00",
        },
        params=_unit,
    ),
    Row(
        "POST",
        "/units/{unit_id}/lines/{line_id}/installed",
        PM,
        ok=SEE_OTHER,
        data={"sku": "PNT-001"},
        params=_line("paint"),
    ),
    Row(
        "POST",
        "/units/{unit_id}/lines/{line_id}/link",
        PM,
        ok=SEE_OTHER,
        data={"sku": "APL-002"},
        params=_line("odd"),
    ),
    Row("POST", "/units/{unit_id}/start", PM, ok=SEE_OTHER, params=_no_po),
    Row("POST", "/units/{unit_id}/complete", PM, ok=SEE_OTHER, params=_completable),
    Row("GET", "/units/{unit_id}/changes/new", PM, ok=frozenset({200}), params=_unit),
    Row(
        "POST",
        "/units/{unit_id}/changes",
        PM,
        ok=SEE_OTHER,
        data={
            "issue_id": "",
            "room": "Kitchen",
            "description": "Extra repair found during the work",
            "group": "",
            "task_code": "",
            "qty": "1",
            "qty_unit": "each",
            "tier": "medium",
            "estimate": "100",
            "labor_rate": "0",
        },
        params=_unit,
    ),
    Row(
        "POST",
        "/units/{unit_id}/tasks/{task_id}/links",
        PM,
        ok=SEE_OTHER,
        data={"before_task_id": "ln-before"},
        params=_linked(with_link=False),
    ),
    Row(
        "POST",
        "/units/{unit_id}/links/{link_id}/delete",
        PM,
        ok=SEE_OTHER,
        params=_linked(with_link=True),
    ),
]
