"""Access-matrix rows for ``web/routes/{plan,approvals,pos}.py`` (Task 10).

Each row's ``params`` hook moves the matrix unit to the stage the route needs (planned, awaiting
approval, approved) and creates the objects the path names, so an allowed role gets a real
success and any other role a 403. The matrix unit has no PM, so any user holding ``pm`` counts
as its PM; the unit-PM rule itself is tested in ``test_pos.py`` and ``test_plan.py``.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from access_matrix import Row, World
from plan_support import add_plan_lines, sample_settings

from reno_agents.db.models import Approval, PoLine, PurchaseOrder, ScopeLine, Unit, User
from reno_agents.domain.enums import Event
from reno_agents.services.units import apply_event
from reno_agents.services.users import create_user
from reno_agents.web.routes.plan import choices_digest, lines_digest

PM_OR_VIEWER = frozenset({"pm", "asset_manager", "admin"})
PM = frozenset({"pm"})
AM = frozenset({"asset_manager"})
PREFIX = "matrix-"
LINE_IDS = [f"{PREFIX}{n}" for n in ("paint", "trim", "dish", "floor", "odd", "spare")]
# What ``add_plan_lines`` stores, for the draft save's stale check.
STORED_CHOICES = [
    SimpleNamespace(
        id=f"{PREFIX}{name}", included=name != "spare", primary_sku=sku, pm_estimate=None
    )
    for name, sku in (
        ("paint", "PNT-002"), ("trim", "PNT-011"), ("dish", "APL-002"), ("floor", "FLR-002"),
        ("odd", None), ("spare", "PNT-002"),
    )
]  # fmt: skip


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
            "choices_seen": choices_digest(STORED_CHOICES),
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
            "choices_seen": choices_digest(STORED_CHOICES),
        },
        params=_unit_params,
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
