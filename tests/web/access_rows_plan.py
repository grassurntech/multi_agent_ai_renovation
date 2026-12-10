"""Access-matrix rows for ``web/routes/{plan,approvals,pos}.py`` (Task 10).

Each row's ``params`` hook moves the matrix unit to the stage the route needs (planned, awaiting
approval, approved) and creates the objects the path names, so an allowed role gets a real
success and any other role a 403. The matrix unit has no PM, so any user holding ``pm`` counts
as its PM; the unit-PM rule itself is tested in ``test_pos.py`` and ``test_plan.py``.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

from access_matrix import Row, World
from plan_support import add_plan_lines, sample_settings
from sqlalchemy import select

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Approval, PoLine, PurchaseOrder, ScopeLine, Unit, User
from reno_agents.domain.enums import Event
from reno_agents.services.access import holds
from reno_agents.services.scope_edit import line_version
from reno_agents.services.units import apply_event
from reno_agents.services.users import create_user
from reno_agents.web.routes.plan import choices_digest, lines_digest

PM_OR_VIEWER = frozenset({"pm", "asset_manager", "admin"})
PM = frozenset({"pm"})
AM = frozenset({"asset_manager"})
PREFIX = "matrix-"
LINE_IDS = [f"{PREFIX}{n}" for n in ("paint", "trim", "dish", "floor", "odd", "spare")]
MANUAL_ID = f"{PREFIX}manual"


def _stored_lines() -> dict[str, ScopeLine]:
    """What ``add_plan_lines`` stores, for the stale checks in the forms written below."""
    engine = make_engine("sqlite://")
    Base.metadata.create_all(engine)
    with make_session_factory(engine)() as db:
        unit = Unit(code="U-ROWS", label="Rows")
        db.add(unit)
        db.flush()
        add_plan_lines(db, unit.id, sample_settings(), id_prefix=PREFIX)
        return {line.id: line for line in db.scalars(select(ScopeLine))}


STORED = _stored_lines()


def _manual_line(unit_id: str) -> ScopeLine:
    """A hand-added line, the only kind that can be deleted."""
    return ScopeLine(
        id=MANUAL_ID, unit_id=unit_id, source="manual", room="Kitchen", tier="low",
        description="Deep clean the oven", measured_qty=Decimal("1"), qty_unit="each",
        supply_install=True, si_price=Decimal("120.00"), materials=Decimal("120.00"),
        labor=Decimal("0"), total=Decimal("120.00"), procurement_needed=False,
        fallback_skus=[], fallback_shortfall=0, flags=[], included=True, status="proposed",
    )  # fmt: skip


def _plan(world: World) -> None:
    """Make the matrix unit ``planned`` with proposed lines (once)."""
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        if s.get(ScopeLine, f"{PREFIX}paint") is None:
            apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
            apply_event(s, unit.id, Event.PLANNER_RUN, actor_id=None)
            add_plan_lines(s, unit.id, sample_settings(), id_prefix=PREFIX)
            s.commit()


def _unit_params(world: World, user: User | None) -> Mapping[str, str]:
    _plan(world)
    return {"unit_id": world.unit_id}


def _awaiting_approval(world: World, user: User | None) -> Mapping[str, str]:
    _plan(world)
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        requester = create_user(
            s, email="requester-matrix@example.com", display_name="Requester", roles=["pm"],
            password=None,
        )  # fmt: skip
        approval = Approval(
            unit_id=unit.id,
            kind="scope",
            total=Decimal("20000.00"),
            requested_by=requester.id,
            decision="pending",
        )
        s.add(approval)
        s.flush()
        for line in s.query(ScopeLine).filter(ScopeLine.unit_id == unit.id):
            line.approval_id = approval.id
        unit.stage = "awaiting_am_approval"
        s.commit()
        return {"approval_id": approval.id}


def _as_editor(world: World, user: User | None) -> Mapping[str, str]:
    """The stage in which this user's role may edit lines: the plan for the PM, waiting for
    the asset manager. Anyone else gets the planned unit and must be refused."""
    if user is not None and holds(user, "asset_manager"):
        _awaiting_approval(world, user)
    else:
        _plan(world)
    return {"unit_id": world.unit_id}


def _edit_target(world: World, user: User | None) -> Mapping[str, str]:
    return {**_as_editor(world, user), "line_id": f"{PREFIX}paint"}


def _delete_target(world: World, user: User | None) -> Mapping[str, str]:
    values = _as_editor(world, user)
    with world.factory() as s:
        if s.get(ScopeLine, MANUAL_ID) is None:
            s.add(_manual_line(world.unit_id))
            s.commit()
    return {**values, "line_id": MANUAL_ID}


LINE_FIELDS = {
    "description": "Paint the walls twice",
    "room": "Kitchen",
    "tier": "high",
    "task_code": "L-PNT-WALL",
    "quantity": "420",
    "qty_unit": "sq_ft",
    "supply": "install",
    "sku": "PNT-002",
}


def _po(world: World, *, status: str) -> Mapping[str, str]:
    _plan(world)
    with world.factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.stage = "approved" if status == "draft" else "in_progress"
        po = PurchaseOrder(
            unit_id=unit.id, supplier="Acme Supply", status=status, total=Decimal("152.00")
        )
        s.add(po)
        s.flush()
        s.add(
            PoLine(
                po_id=po.id, scope_line_id=f"{PREFIX}paint", sku="PNT-002", qty=4,
                unit_cost=Decimal("38.00"), amount=Decimal("152.00"),
            )
        )  # fmt: skip
        s.commit()
        return {"unit_id": unit.id, "po_id": po.id}


def _draft_po(world: World, user: User | None) -> Mapping[str, str]:
    return _po(world, status="draft")


def _issued_po(world: World, user: User | None) -> Mapping[str, str]:
    return _po(world, status="issued")


ROWS: list[Row] = [
    Row("GET", "/units/{unit_id}/plan", PM_OR_VIEWER, ok=frozenset({200}), params=_unit_params),
    Row(
        "POST",
        "/units/{unit_id}/plan/_total",
        PM,
        ok=frozenset({200}),
        data={
            "include": f"{PREFIX}paint",
            "stage_seen": "planned",
            "lines_seen": lines_digest(LINE_IDS),
            "choices_seen": choices_digest(STORED.values()),
        },
        params=_unit_params,
    ),
    Row(
        "POST",
        "/units/{unit_id}/plan/submit",
        PM,
        ok=frozenset({303}),
        data={
            "include": f"{PREFIX}paint",
            "stage_seen": "planned",
            "lines_seen": lines_digest(LINE_IDS),
            "choices_seen": choices_digest(STORED.values()),
        },
        params=_unit_params,
    ),
    Row(
        "POST",
        "/units/{unit_id}/plan/lines",
        PM | AM,
        ok=frozenset({303}),
        data=LINE_FIELDS,
        params=_as_editor,
    ),
    Row(
        "POST",
        "/units/{unit_id}/plan/lines/{line_id}",
        PM | AM,
        ok=frozenset({303}),
        data={**LINE_FIELDS, "line_seen": line_version(STORED[f"{PREFIX}paint"])},
        params=_edit_target,
    ),
    Row(
        "POST",
        "/units/{unit_id}/plan/lines/{line_id}/delete",
        PM | AM,
        ok=frozenset({303}),
        data={"line_seen": line_version(_manual_line(""))},
        params=_delete_target,
    ),
    Row(
        "POST",
        "/units/{unit_id}/budget",
        PM | AM,
        ok=frozenset({303}),
        data={"budget": "9000"},
        params=_as_editor,
    ),
    Row("GET", "/approvals", PM | AM, ok=frozenset({200})),
    Row(
        "POST",
        "/approvals/{approval_id}/decide",
        AM,
        ok=frozenset({303}),
        data={"decision": "reject", "note": "matrix"},
        params=_awaiting_approval,
    ),
    Row("GET", "/units/{unit_id}/pos/{po_id}", PM_OR_VIEWER, ok=frozenset({200}), params=_draft_po),
    Row(
        "GET",
        "/units/{unit_id}/pos/{po_id}/pdf",
        PM_OR_VIEWER,
        ok=frozenset({200}),
        params=_draft_po,
    ),
    Row("POST", "/units/{unit_id}/pos/{po_id}/sign", PM, ok=frozenset({303}), params=_draft_po),
    Row(
        "POST",
        "/units/{unit_id}/pos/{po_id}/delivery",
        PM,
        ok=frozenset({303}),
        data={"expected_delivery": date.today().isoformat()},
        params=_issued_po,
    ),
]
