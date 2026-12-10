"""What the plan page shows for a line: its card and, for someone who may edit it, its panel.

Also the other direction: the panel's posted fields read back into a ``LineEdit``. Nothing here
writes; ``services.scope_edit`` checks every value and owns every rule.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Activity, Issue, ScopeLine, Unit, User
from reno_agents.domain.enums import Tier
from reno_agents.inventory.schema import InventoryItem
from reno_agents.media.intake import ROOMS
from reno_agents.reference import Reference
from reno_agents.services.planning import (
    clean_text,
    effective_labor_rate,
    missing_pricing,
    norm_unit,
    snapshot,
    stored_cost,
)
from reno_agents.services.scope_edit import (
    LINE_ADDED,
    LineEdit,
    Role,
    line_history,
    line_version,
)
from reno_agents.timeutil import local_now
from reno_agents.web.forms import parse_amount

TIERS = (("high", "High"), ("medium", "Medium"), ("low", "Low"))
FLAG_LABELS = {
    "unit_mismatch": "Unit differs from the item or labor rate",
    "labor_rate_missing": "No labor rate",
    "fallback_shortfall": "Fewer than two fallbacks",
    "not_planned_by_agent": "The Planner left this issue out",
    "qty_differs_from_issue": "Quantity differs from the issue",
    "lines_capped": "Extra lines for this issue were dropped",
    "estimate_changed": "Linked item costs more or less than the estimate",
    "item_not_in_inventory": "Item is no longer in the inventory",
    "issue_removed": "Its issue was removed",
}
# What the edit panel posts, besides the CSRF token and ``line_seen``.
PANEL_FIELDS = (
    "description",
    "room",
    "tier",
    "task_code",
    "quantity",
    "qty_unit",
    "supply",
    "sku",
    "estimate",
    "labor_rate",
    "si_price",
    "included",
    "issue_id",
)
_NOT_A_NUMBER = Decimal("NaN")  # what the service refuses, next to every other bad field
# A stored field's name, as the form calls it, and as the history names it.
_FORM_NAMES = {
    "measured_qty": "quantity",
    "primary_sku": "sku",
    "pm_estimate": "estimate",
    "supply_install": "supply",
}
_LABELS = {
    "description": "Description",
    "room": "Room",
    "tier": "Tier",
    "task_code": "Labor task",
    "measured_qty": "Quantity",
    "qty_unit": "Unit",
    "supply_install": "How it's bought",
    "primary_sku": "Item",
    "labor_rate": "Labor rate",
    "si_price": "Supply and install price",
    "pm_estimate": "Materials estimate",
    "included": "In the scope",
    "labor_rate_overridden": "Rate overridden",
}


def budget_form(unit: Unit, back: str, refused: tuple[str, str] | None = None) -> dict[str, str]:
    """What ``plan/_budget_form.html`` shows. ``refused`` is (what was typed, why not)."""
    typed, error = refused or (_amount_text(unit.budget), "")
    return {"unit_id": unit.id, "back": back, "value": typed, "error": error}


# --- text --------------------------------------------------------------------------------------


def money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _amount_text(amount: Decimal | None) -> str:
    """An amount as it goes back into an input: no thousands separators."""
    return "" if amount is None else f"{amount:.2f}"


def _number_text(value: Decimal | None) -> str:
    return "" if value is None else format(value.normalize(), "f")


def short_name(line: ScopeLine) -> str:
    return clean_text(f"{line.room or 'Other'}: {line.description}")[:50]


def item_label(sku: str, items: Mapping[str, InventoryItem]) -> str:
    item = items.get(sku)
    if item is None:
        return f"{sku} (no longer approved)"
    days = f"{item.lead_time_days} day" + ("" if item.lead_time_days == 1 else "s")
    return (
        f"{sku} · {item.grade.value} · {days} lead · "
        f"{money(item.unit_cost)} per {item.unit} · {item.item_name}"
    )


# --- the card ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class LineView:
    id: str
    room: str
    description: str
    tier: str
    quantity: str
    included: bool
    procurement_needed: bool
    procurement_note: str
    estimate: str
    item: str
    materials: str
    labor: str
    total: str
    supply_install: bool
    si_price: str
    needs_price: bool  # included, and something it needs before approval isn't entered
    rate_overridden: bool
    flags: list[str] = field(default_factory=list)
    room_key: str = ""  # the stored room, "" for none: what grouping and sorting go by
    total_value: Decimal = Decimal("0")  # ``total`` as a number
    needs_attention: bool = False  # something is missing, or the line has a flag
    rate_text: str = ""  # the labor rate, or the supply-and-install price, for the list view


def line_view(
    line: ScopeLine, items: Mapping[str, InventoryItem], ref: Reference, *, draft: bool
) -> LineView:
    """The card's text. ``draft``: the scope has not been submitted yet."""
    quantity = f"{_number_text(line.measured_qty)} {line.qty_unit}".replace("_", " ")
    cost = stored_cost(line, ref) if draft and line.status == "proposed" else line
    needs_price = line.status == "proposed" and line.included and bool(missing_pricing(line, ref))
    return LineView(
        id=line.id,
        room=line.room or "Other",
        description=line.description,
        tier=line.tier,
        quantity=quantity,
        included=line.included,
        procurement_needed=line.procurement_needed,
        procurement_note=line.procurement_note or "",
        estimate=_amount_text(line.pm_estimate),
        item=item_label(line.primary_sku, items) if line.primary_sku else "",
        materials=money(cost.materials),
        labor=money(cost.labor),
        total=money(cost.total),
        supply_install=line.supply_install,
        si_price="" if line.si_price is None else money(line.si_price),
        needs_price=needs_price,
        rate_overridden=line.labor_rate_overridden and not line.supply_install,
        flags=[FLAG_LABELS.get(f, clean_text(str(f))) for f in line.flags],
        room_key=line.room or "",
        total_value=cost.total,
        needs_attention=needs_price or bool(line.flags),
        rate_text=_rate_text(line, ref, draft=draft),
    )


def _rate_text(line: ScopeLine, ref: Reference, *, draft: bool) -> str:
    if line.supply_install:
        return "No price yet" if line.si_price is None else f"price {money(line.si_price)}"
    # A submitted line shows the rate it was priced at, not today's company rate.
    rate = effective_labor_rate(line, ref) if draft else line.labor_rate
    if rate is None:
        return "No labor rate" if draft else "—"
    amount = money(rate) if rate == rate.quantize(Decimal("0.01")) else _number_text(rate)
    own = " (own rate)" if line.labor_rate_overridden else ""
    return f"labor {amount} per {line.qty_unit.replace('_', ' ')}{own}"


# --- the edit panel ----------------------------------------------------------------------------


@dataclass(frozen=True)
class FailedEdit:
    """A save that was refused: what was typed, and why. ``line_id`` is "" for "Add line"."""

    line_id: str
    values: Mapping[str, str]
    errors: Mapping[str, str]


@dataclass(frozen=True)
class HistoryEntry:
    who: str
    when: str
    changes: list[tuple[str, str, str]]  # (field, old, new)
    what: str  # for an entry with no changes to list


@dataclass(frozen=True)
class PanelView:
    form_id: str
    line_id: str
    version: str
    values: Mapping[str, str]
    errors: Mapping[str, str]
    planner: Mapping[str, str]  # form field -> what the Planner proposed, where it differs
    open: bool
    line_options: list[tuple[str, str]]
    line_skus: frozenset[str]
    needs_estimate: bool
    rate_overridden: bool
    company_rate: str
    show_included: bool
    deletable: bool
    history: list[HistoryEntry]


@dataclass(frozen=True)
class Choices:
    """What the panel's lists offer: the same for every line of the page."""

    rooms: Sequence[str]
    tiers: Sequence[tuple[str, str]]
    issues: list[tuple[str, str]]
    items: list[tuple[str, list[tuple[str, str]]]]  # (group, [(sku, label)])
    tasks: list[tuple[str, str]]
    task_codes: frozenset[str]
    units: list[str]


def panel_choices(
    s: Session, unit_id: str, items: Mapping[str, InventoryItem], ref: Reference
) -> Choices:
    issues = s.scalars(
        select(Issue)
        .where(Issue.unit_id == unit_id, Issue.removed.is_(False))
        .order_by(Issue.created_at, Issue.id)
    )
    groups: dict[str, list[tuple[str, str]]] = {}
    for sku in sorted(items):
        groups.setdefault(items[sku].substitution_group, []).append((sku, item_label(sku, items)))
    tasks = sorted(ref.labor.values(), key=lambda rate: (rate.task_name, rate.task_code))
    units = {norm_unit(item.coverage_unit) for item in items.values()}
    units |= {norm_unit(rate.unit) for rate in tasks}
    return Choices(
        rooms=ROOMS,
        tiers=TIERS,
        issues=[
            (issue.id, clean_text(f"{issue.room}: {issue.description}")[:70]) for issue in issues
        ],
        items=sorted(groups.items()),
        tasks=[
            (r.task_code, f"{r.task_name} · {money(r.rate)} per {r.unit} · {r.task_code}")
            for r in tasks
        ],
        task_codes=frozenset(ref.labor),
        units=sorted(units | {"each"}),
    )


def _form_values(line: ScopeLine, ref: Reference) -> dict[str, str]:
    """The stored line as the panel's fields. A line on the company rate shows that rate."""
    rate = None if line.supply_install else effective_labor_rate(line, ref)
    return {
        "description": line.description,
        "room": line.room or "Other",
        "tier": line.tier,
        "task_code": line.task_code or "",
        "quantity": _number_text(line.measured_qty),
        "qty_unit": line.qty_unit,
        "supply": "supply_install" if line.supply_install else "install",
        "sku": line.primary_sku or "",
        "estimate": _amount_text(line.pm_estimate),
        "labor_rate": _number_text(rate),
        "si_price": _amount_text(line.si_price),
        "included": "yes" if line.included else "no",
        "issue_id": "",
    }


_NEW_LINE = {
    **{name: "" for name in PANEL_FIELDS},
    "room": ROOMS[0],
    "tier": Tier.MEDIUM.value,
    "quantity": "1",
    "qty_unit": "each",
    "supply": "install",
    "included": "yes",
}


def panel_view(
    s: Session,
    line: ScopeLine | None,
    *,
    items: Mapping[str, InventoryItem],
    ref: Reference,
    settings: Settings,
    role: Role,
    failed: FailedEdit | None = None,
) -> PanelView:
    """The panel of ``line``, or the empty "Add line" one; ``failed`` refills what was typed."""
    line_id = line.id if line is not None else ""
    mine = failed if failed is not None and failed.line_id == line_id else None
    values = dict(_NEW_LINE) if line is None else _form_values(line, ref)
    if mine is not None:
        values.update(mine.values)

    skus = [line.primary_sku, *line.fallback_skus] if line and line.primary_sku else []
    if values["sku"] and values["sku"] not in skus and values["sku"] not in items:
        skus.append(values["sku"])  # retired since: still shown, so the message makes sense
    labor = ref.labor.get(values["task_code"])
    return PanelView(
        form_id=f"edit-{line_id}" if line is not None else "add-line",
        line_id=line_id,
        version=line_version(line) if line is not None else "",
        values=values,
        errors=mine.errors if mine is not None else {},
        planner=_planner_notes(line) if line is not None else {},
        open=mine is not None,
        line_options=[(sku, item_label(sku, items)) for sku in skus if sku is not None],
        line_skus=frozenset(sku for sku in skus if sku is not None),
        needs_estimate=line is not None and line.procurement_needed,
        rate_overridden=line is not None and line.labor_rate_overridden and not line.supply_install,
        company_rate=money(labor.rate) if labor is not None else "",
        show_included=role == "asset_manager",
        deletable=line is not None and line.source == "manual",
        history=_history(s, line_id, settings) if line is not None else [],
    )


def _shown(name: str, value: Any) -> str:
    if name == "supply_install":
        return "Supply and install" if value else "Install only"
    if name == "included":
        return "Included" if value else "Left out"
    if name == "labor_rate_overridden":
        return "yes" if value else "no"
    if value is None or value == "":
        return "needs procurement" if name == "primary_sku" else "none"
    return str(value).capitalize() if name == "tier" else str(value)


def _planner_notes(line: ScopeLine) -> dict[str, str]:
    original = line.planner_original or {}
    now = snapshot(line)
    return {
        _FORM_NAMES.get(name, name): _shown(name, value)
        for name, value in original.items()
        if name in now and now[name] != value
    }


def _history(s: Session, line_id: str, settings: Settings) -> list[HistoryEntry]:
    rows: list[Activity] = line_history(s, line_id)
    actors = {row.actor_user_id for row in rows if row.actor_user_id}
    names = {u.id: u.display_name for u in s.scalars(select(User).where(User.id.in_(actors)))}
    entries = []
    for row in rows:
        changes = row.detail.get("changes") or {}
        entries.append(
            HistoryEntry(
                who=names.get(row.actor_user_id or "", "Someone"),
                when=local_now(settings, now=row.at).strftime("%Y-%m-%d %H:%M"),
                changes=[
                    (_LABELS.get(name, name), _shown(name, old), _shown(name, new))
                    for name, (old, new) in changes.items()
                ],
                what="added this line" if row.action == LINE_ADDED else "changed this line",
            )
        )
    return entries


# --- reading the panel back --------------------------------------------------------------------


def _money_field(raw: str, *, places: int = 2) -> Decimal | None:
    try:
        return parse_amount(raw, places=places)
    except ValueError:
        return _NOT_A_NUMBER


def edit_from_form(posted: Mapping[str, str], current: ScopeLine | None) -> LineEdit:
    """The panel's fields as a ``LineEdit``. Nothing is judged here: an unreadable number
    becomes NaN, so the service reports it together with every other bad field.

    A PM's panel has no ``included`` field (the card's checkbox is theirs): the line keeps what
    it has, and a new line is included.
    """
    included = posted.get("included", "")
    quantity = _money_field(posted.get("quantity", ""), places=6)
    return LineEdit(
        description=posted.get("description", ""),
        room=posted.get("room", ""),
        tier=cast(Tier, posted.get("tier", "")),  # the service checks it
        task_code=posted.get("task_code", "").strip() or None,
        measured_qty=_NOT_A_NUMBER if quantity is None else quantity,
        qty_unit=posted.get("qty_unit", ""),
        supply_install=posted.get("supply") == "supply_install",
        sku=posted.get("sku", "").strip() or None,
        estimate=_money_field(posted.get("estimate", "")),
        labor_rate=_money_field(posted.get("labor_rate", ""), places=6),
        si_price=_money_field(posted.get("si_price", "")),
        included=included == "yes" if included else (current is None or current.included),
        issue_id=(posted.get("issue_id", "").strip() or None) if current is None else None,
    )


def items_today(ref: Reference, today: date) -> dict[str, InventoryItem]:
    return {item.sku: item for item in ref.catalog.active(today)}
