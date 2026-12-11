"""Access-matrix rows for ``web/routes/{vendors,commissions}.py`` (user testing batch 4).

The harness assigns the row's user to the unit; "only this unit's PM" and "another unit is 404"
are tested in ``test_commissions_web.py`` and the service tests. The vendor and task have fixed
ids so the rows' form data can name them.
"""

from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal

from access_matrix import Row, World
from access_rows_tracking import _in_progress
from sqlalchemy import select

from reno_agents.db.models import Task, Unit, User, Vendor
from reno_agents.services.commissions import commission_tasks

EDITORS = frozenset({"pm", "admin"})
PM = frozenset({"pm"})
ADMIN = frozenset({"admin"})
SEE_OTHER = frozenset({303})
VENDOR_ID, TASK_ID = "mx-vendor", "mx-task"
VENDOR_FORM = {"name": "Matrix Works", "trades": "paint"}
WORK_FORM = {"vendor_id": VENDOR_ID, "task_id": TASK_ID, "quote": "0"}


def _add_vendor(world: World) -> None:
    with world.factory() as s:
        s.add(Vendor(id=VENDOR_ID, name="Setup Works", name_key="setup works", trades=["paint"]))
        s.commit()


def _vendor(world: World, user: User | None) -> Mapping[str, str]:
    _add_vendor(world)
    return {"vendor_id": VENDOR_ID}


def _work(*, commissioned: bool) -> Callable[[World, User | None], Mapping[str, str]]:
    """A unit in progress, a vendor and one more task; if asked, already given to the vendor."""

    def params(world: World, user: User | None) -> Mapping[str, str]:
        _in_progress(world)
        _add_vendor(world)
        with world.factory() as s:
            unit = s.get(Unit, world.unit_id)
            assert unit is not None and unit.pm_user_id is not None
            line_id = s.scalars(select(Task.scope_line_id).where(Task.unit_id == unit.id)).first()
            assert line_id is not None
            s.add(
                Task(
                    id=TASK_ID,
                    unit_id=unit.id,
                    scope_line_id=line_id,
                    trade="paint",
                    hours=Decimal("1"),
                    remaining_hours=Decimal("1"),
                    planned_start=date(2026, 12, 1),
                    planned_finish=date(2026, 12, 1),
                )
            )
            s.flush()
            values = {"unit_id": unit.id}
            if commissioned:
                given = commission_tasks(
                    s,
                    unit.id,
                    vendor_id=VENDOR_ID,
                    task_ids=[TASK_ID],
                    quote=Decimal("0"),
                    actor_id=unit.pm_user_id,
                    today=date(2026, 12, 1),
                )
                values["commission_id"] = given.id
            s.commit()
        return values

    return params


_BASE = "/units/{unit_id}/commissions"

ROWS: list[Row] = [
    Row("GET", "/vendors", EDITORS, ok=frozenset({200})),
    Row("GET", "/vendors/summary", ADMIN, ok=frozenset({200})),
    Row("GET", "/vendors/{vendor_id}/summary", ADMIN, ok=frozenset({200}), params=_vendor),
    Row("POST", "/vendors", EDITORS, ok=SEE_OTHER, data=VENDOR_FORM),
    Row("POST", "/vendors/{vendor_id}", EDITORS, ok=SEE_OTHER, data=VENDOR_FORM, params=_vendor),
    Row(
        "POST",
        "/vendors/{vendor_id}/active",
        ADMIN,
        ok=SEE_OTHER,
        data={"active": "0"},
        params=_vendor,
    ),
    Row("POST", _BASE, PM, ok=SEE_OTHER, data=WORK_FORM, params=_work(commissioned=False)),
    Row(
        "POST",
        _BASE + "/{commission_id}/revise",
        PM,
        ok=SEE_OTHER,
        data=WORK_FORM,
        params=_work(commissioned=True),
    ),
    Row(
        "POST",
        _BASE + "/{commission_id}/cancel",
        PM,
        ok=SEE_OTHER,
        params=_work(commissioned=True),
    ),
    Row(
        "POST",
        _BASE + "/{commission_id}/invoices",
        PM,
        ok=SEE_OTHER,
        data={"invoice_ref": "MX-1", "total": "1"},
        params=_work(commissioned=True),
    ),
]
