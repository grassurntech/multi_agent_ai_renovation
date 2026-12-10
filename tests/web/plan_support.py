"""Builders for the plan, approvals and PO web tests: a planned unit with priced lines.

Lines are priced the way the Planner prices them (the sample catalog at grade ``better``), then
stored directly, so the tests never call a model.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import csrf
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.calc.costing import line_cost
from reno_agents.config import Settings
from reno_agents.db.models import Issue, PurchaseOrder, ScopeLine, Unit
from reno_agents.domain.enums import Event, Severity, Stage, Tier
from reno_agents.reference import Reference, load_reference
from reno_agents.services.coordination import ChangeLine, sign_po, submit_change_request
from reno_agents.services.planning import ScopeSelection, submit_scope
from reno_agents.services.scope_edit import line_version
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 1)


@dataclass(frozen=True)
class PlannedUnit:
    unit_id: str
    lines: dict[str, str]  # name -> scope line id


def reference(settings: Settings) -> Reference:
    return load_reference(settings)


def make_issue(s: Session, unit_id: str, *, room: str, category: str = "paint") -> Issue:
    issue = Issue(
        unit_id=unit_id,
        room=room,
        category=category,
        description=f"{category} problem in the {room}",
        severity=Severity.MODERATE.value,
        est_quantity=Decimal("1"),
        quantity_unit="each",
        confidence=0.9,
        source="assessor",
    )
    s.add(issue)
    s.flush()
    return issue


def make_line(
    s: Session,
    unit_id: str,
    issue: Issue,
    ref: Reference,
    settings: Settings,
    *,
    group: str | None,
    task: str | None,
    qty: str,
    qty_unit: str = "sq_ft",
    tier: str = "high",
    description: str | None = None,
    included: bool = True,
    line_id: str | None = None,
) -> ScopeLine:
    pick = ref.catalog.pick(group, settings.preferred_grade, TODAY) if group else None
    labor = ref.labor[task] if task else None
    measured = Decimal(qty)
    if pick is None:
        purchase, materials, labor_cost, total = None, Decimal("0"), Decimal("0"), Decimal("0")
    else:
        cost = line_cost(measured, pick.primary, labor)
        purchase, materials, labor_cost, total = (
            cost.purchase_qty,
            cost.materials,
            cost.labor,
            cost.total,
        )
    line = ScopeLine(
        unit_id=unit_id,
        issue_id=issue.id,
        room=issue.room,
        tier=tier,
        description=description or issue.description,
        task_code=task,
        # a line with no task has no company rate: submit needs one typed, and 0 counts
        labor_rate=None if task else Decimal("0"),
        substitution_group=group if pick else None,
        primary_sku=pick.primary.sku if pick else None,
        fallback_skus=[i.sku for i in pick.fallbacks] if pick else [],
        fallback_shortfall=pick.fallback_shortfall if pick else 0,
        measured_qty=measured,
        qty_unit=qty_unit,
        purchase_qty=purchase,
        materials=materials,
        labor=labor_cost,
        total=total,
        procurement_needed=pick is None,
        procurement_note="custom part" if pick is None else None,
        flags=[],
        included=included,
        status="proposed",
    )
    if line_id is not None:
        line.id = line_id
    s.add(line)
    s.flush()
    return line


LINE_NAMES = ("paint", "trim", "dish", "floor", "odd", "spare")


def sample_settings() -> Settings:
    """Settings that read the sample CSVs (the same ones ``web_settings`` uses)."""
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        secret_key="test-secret-key-for-signing-cookies-only",  # type: ignore[arg-type]
    )


def add_plan_lines(
    s: Session, unit_id: str, settings: Settings, *, id_prefix: str | None = None
) -> dict[str, str]:
    """Add the six proposed lines to a unit and return ``{name: line id}``.

    | line  | tier   | item                        | total   |
    |-------|--------|-----------------------------|---------|
    | paint | high   | PNT-002 (PAINT-INT-WALL)    | 601.00  |
    | trim  | medium | PNT-011 (PAINT-TRIM)        | 204.00  |
    | dish  | low    | APL-002 (APPL-DISHWASHER)   | 679.00  |
    | floor | high   | FLR-002 (FLR-LVP)           | 1188.00 |
    | odd   | medium | procurement (needs estimate)| 0.00    |
    | spare | low    | PNT-002, not included       | 601.00  |

    With the estimate for ``odd`` at 500 the included scope is 3172.00. ``id_prefix`` gives the
    lines fixed ids (``<prefix>paint``, ...), for tests whose form data is written ahead.
    """
    ref = reference(settings)
    kitchen = make_issue(s, unit_id, room="Kitchen")
    living = make_issue(s, unit_id, room="Living", category="flooring")

    def line(name: str, issue: Issue, **kw: object) -> ScopeLine:
        line_id = f"{id_prefix}{name}" if id_prefix else None
        return make_line(s, unit_id, issue, ref, settings, line_id=line_id, **kw)  # type: ignore[arg-type]

    lines = {
        "paint": line(
            "paint", kitchen, group="PAINT-INT-WALL", task="L-PNT-WALL", qty="420", tier="high"
        ),
        "trim": line(
            "trim", kitchen, group="PAINT-TRIM", task="L-PNT-TRIM", qty="100", tier="medium"
        ),
        "dish": line(
            "dish",
            kitchen,
            group="APPL-DISHWASHER",
            task="L-APPL-INSTALL",
            qty="1",
            qty_unit="each",
            tier="low",
        ),
        "floor": line("floor", living, group="FLR-LVP", task="L-FLR-LVP", qty="200", tier="high"),
        "odd": line("odd", living, group=None, task=None, qty="1", qty_unit="each", tier="medium"),
        "spare": line(
            "spare",
            living,
            group="PAINT-INT-WALL",
            task="L-PNT-WALL",
            qty="420",
            tier="low",
            included=False,
        ),
    }
    return {name: ln.id for name, ln in lines.items()}


def make_planned_unit(
    factory: sessionmaker[Session],
    settings: Settings,
    *,
    pm_user_id: str | None,
    code: str = "U-PLAN-1",
    label: str = "Plan test unit",
) -> PlannedUnit:
    """A unit in stage ``planned`` with the six proposed lines of ``add_plan_lines``."""
    with factory() as s:
        unit = Unit(code=code, label=label, pm_user_id=pm_user_id)
        s.add(unit)
        s.flush()
        apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
        apply_event(s, unit.id, Event.PLANNER_RUN, actor_id=None)
        lines = add_plan_lines(s, unit.id, settings)
        s.commit()
        return PlannedUnit(unit.id, lines)


_HIDDEN = re.compile(
    r'<input type="hidden" name="(stage_seen|lines_seen|choices_seen)" value="([^"]*)"'
)


def page_tokens(client: TestClient, unit_id: str) -> dict[str, str]:
    """The ``stage_seen``, ``lines_seen`` and ``choices_seen`` hidden fields of the plan page."""
    resp = client.get(f"/units/{unit_id}/plan")
    assert resp.status_code == 200, resp.text[:300]
    found = dict(_HIDDEN.findall(resp.text))
    assert set(found) == {"stage_seen", "lines_seen", "choices_seen"}, (
        "the plan form has no stale-check fields"
    )
    return found


def full_form(
    client: TestClient, planned: PlannedUnit, *, odd_estimate: str = "500"
) -> dict[str, object]:
    """The form a PM submits for the default selection (every line but ``spare``).

    The estimate for ``odd`` is stored first, as saving it in the line's panel does ("" clears
    it). The page is then read as it is, so the form carries valid stale-check fields.
    """
    store_estimate(client.app.state.factory, planned.lines["odd"], odd_estimate)  # type: ignore[attr-defined]
    names = ["paint", "trim", "dish", "floor", "odd"]
    return {
        **page_tokens(client, planned.unit_id),
        "include": [planned.lines[n] for n in names],
    }


def store_estimate(factory: sessionmaker[Session], line_id: str, amount: str) -> None:
    """Put a materials estimate on a proposed line that needs procurement."""
    value = Decimal(amount) if amount else None
    with factory() as s:
        line = s.get(ScopeLine, line_id)
        if line is None or line.status != "proposed" or line.pm_estimate == value:
            return
        line.pm_estimate = value
        line.materials = line.total = value or Decimal("0")
        s.commit()


def panel_fields(factory: sessionmaker[Session], line_id: str, **over: str) -> dict[str, str]:
    """What the edit panel of this line posts when nothing but ``over`` is changed."""
    with factory() as s:
        line = s.get(ScopeLine, line_id)
        assert line is not None

    def amount(value: Decimal | None) -> str:
        return "" if value is None else f"{value:.2f}"

    return {
        "line_seen": line_version(line),
        "description": line.description,
        "room": line.room or "Other",
        "tier": line.tier,
        "task_code": line.task_code or "",
        "quantity": format(line.measured_qty.normalize(), "f"),
        "qty_unit": line.qty_unit,
        "supply": "supply_install" if line.supply_install else "install",
        "sku": line.primary_sku or "",
        "estimate": amount(line.pm_estimate),
        "labor_rate": amount(line.labor_rate),
        "si_price": amount(line.si_price),
        **over,
    }


@pytest.fixture
def pin_today(monkeypatch: pytest.MonkeyPatch) -> date:
    """Pin "today" in the plan's route modules, so the sample catalog is always in date."""
    for module in ("plan", "plan_edit", "approvals", "pos"):
        monkeypatch.setattr(
            f"reno_agents.web.routes.{module}.local_today", lambda settings: TODAY, raising=True
        )
    return TODAY


def post_form(client: TestClient, path: str, data: dict[str, object]) -> Response:
    """POST ``data`` with the session's CSRF token."""
    return client.post(path, data={**data, "csrf_token": csrf(client)})  # type: ignore[arg-type]


def submit_through_service(
    factory: sessionmaker[Session],
    settings: Settings,
    planned: PlannedUnit,
    *,
    pm_id: str,
    odd_estimate: str = "500",
) -> Stage:
    """Submit the default selection with the service (no web request). Returns the new stage."""
    names = ["paint", "trim", "dish", "floor", "odd"]
    selection = ScopeSelection(
        included_line_ids=frozenset(planned.lines[n] for n in names),
        swaps={},
        estimates={planned.lines["odd"]: Decimal(odd_estimate)},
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
        return stage


def start_work(factory: sessionmaker[Session], planned: PlannedUnit, *, pm_id: str) -> None:
    """Sign every draft PO of the unit (an approved unit becomes ``in_progress``)."""
    with factory() as s:
        for po in s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == planned.unit_id)):
            sign_po(s, po.id, pm_id=pm_id, expected_delivery=None)
        s.commit()


def pending_change_request(
    factory: sessionmaker[Session], settings: Settings, planned: PlannedUnit, *, pm_id: str
) -> str:
    """An in-progress unit with a change request waiting for the asset manager. Returns its id."""
    submit_through_service(factory, settings, planned, pm_id=pm_id)
    start_work(factory, planned, pm_id=pm_id)
    line = ChangeLine(
        issue_id=None,
        description="Water damage behind the wall",
        substitution_group=None,
        task_code=None,
        measured_qty=Decimal("1"),
        qty_unit="each",
        tier=Tier.HIGH,
        estimate=Decimal("9000"),
        room="Kitchen",
        labor_rate=Decimal("0"),
    )
    with factory() as s:
        approval = submit_change_request(
            s,
            planned.unit_id,
            [line],
            actor_id=pm_id,
            settings=settings,
            ref=reference(settings),
            today=TODAY,
        )
        assert approval.decision == "pending"
        s.commit()
        return approval.id
