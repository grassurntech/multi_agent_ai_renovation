"""Editing the scope one line at a time: edit, add and delete (user testing batch 3).

Who may: the unit's PM while the unit is ``planned``; an asset manager while it is
``awaiting_am_approval``, if they may decide its pending approval. Nobody else, in no other stage.

Every save is checked in full before anything is written, re-priced in code, and logged as one
activity row of old and new values, so an earlier value is never lost. These functions flush but
never commit: the caller owns the transaction.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import (
    MAX_ESTIMATE,
    MAX_MEASURED_QTY,
    LineCost,
    MissingEstimate,
    MissingPrice,
    line_cost_at_rate,
)
from reno_agents.calc.money import to_money
from reno_agents.db.base import utcnow
from reno_agents.db.models import Activity, Approval, Issue, ScopeLine, Unit
from reno_agents.domain.enums import Stage, Tier
from reno_agents.domain.tiers import apply_floor
from reno_agents.inventory.catalog import FALLBACKS_WANTED
from reno_agents.inventory.schema import InventoryItem
from reno_agents.media.intake import normalize_room
from reno_agents.reference import Reference
from reno_agents.services.activity import LINE_EDITED, log_activity
from reno_agents.services.planning import (
    AM_ROLE,
    DESCRIPTION_MAX,
    FLAG_FALLBACK_SHORTFALL,
    FLAG_LABOR_MISSING,
    FLAG_UNIT_MISMATCH,
    MAX_SCOPE_TOTAL,
    PM_ROLE,
    UNIT_MAX,
    active_user_with_role,
    clean_text,
    effective_labor_rate,
    lock_unit,
    missing_pricing,
    norm_unit,
    pending_scope_approval,
    price_line,
    snapshot,
    unit_mismatch,
    with_flag,
)

MAX_MANUAL_LINES = 100

LINE_ADDED = "scope_line_added"
LINE_DELETED = "scope_line_deleted"
LINE_ACTIONS = (LINE_EDITED, LINE_ADDED, LINE_DELETED)

_SIX_PLACES = Decimal("0.000001")  # what the database stores
_ZERO = Decimal("0")

_MISSING_MESSAGES = {
    "si_price": "Enter the supply and install price.",
    "estimate": "Enter a materials estimate.",
    "labor_rate": "Enter a labor rate (0 is fine).",
}

Role = Literal["pm", "asset_manager"]


@dataclass(frozen=True)
class LineEdit:
    """Every field a person can set on a line, as the edit panel sends them.

    Install only: ``sku`` is an approved item, or None for "procurement needed" with the
    materials ``estimate``; ``labor_rate`` None means the company rate. Supply and install:
    only ``si_price``. ``issue_id`` is used by ``add_line`` alone: a line keeps its issue.
    """

    description: str
    room: str
    tier: Tier
    task_code: str | None
    measured_qty: Decimal
    qty_unit: str
    supply_install: bool
    sku: str | None
    estimate: Decimal | None
    labor_rate: Decimal | None
    si_price: Decimal | None
    included: bool
    issue_id: str | None = None


class LineEditError(ValueError):
    """The edit can't be saved. ``errors`` maps a form field name (``_`` for none) to why."""

    def __init__(self, errors: Mapping[str, str]) -> None:
        self.errors = dict(errors)
        super().__init__(" ".join(self.errors.values()))


class StaleLine(Exception):
    """The line changed after the editor read it; nothing was written."""


def editor_role(s: Session, unit_id: str, actor_id: str) -> Role:
    """As whom the actor may edit this unit's scope now, or ``PermissionError``.

    The unit row is locked and re-read, so an edit and a submit or a decision cannot overtake
    each other.
    """
    role = editing_as(s, lock_unit(s, unit_id), actor_id)
    if role is None:
        raise PermissionError("you can't edit this scope now")
    return role


def editing_as(s: Session, unit: Unit, actor_id: str) -> Role | None:
    """As whom the actor may edit ``unit``'s scope, as read (no lock); ``None`` if they may not.

    The unit's PM while it is ``planned``; an asset manager while it is
    ``awaiting_am_approval``, unless they asked for the pending approval themselves.
    """
    stage = Stage(unit.stage)
    if stage is Stage.PLANNED:
        if active_user_with_role(s, actor_id, PM_ROLE) and unit.pm_user_id == actor_id:
            return "pm"
    elif stage is Stage.AWAITING_AM_APPROVAL:
        approval = pending_scope_approval(s, unit.id)
        if (
            active_user_with_role(s, actor_id, AM_ROLE)
            and approval is not None
            and approval.requested_by != actor_id
        ):
            return "asset_manager"
    return None


def edit_line(
    s: Session,
    line_id: str,
    edit: LineEdit,
    *,
    actor_id: str,
    expected: str,
    ref: Reference,
    today: date,
    unit_id: str | None = None,
) -> ScopeLine:
    """Save an edit of one proposed line. Returns the line; writes nothing if nothing changed.

    ``expected`` is the ``line_version`` the editor saw (``StaleLine`` if it changed since).
    ``PermissionError`` unless the actor may edit; ``LookupError`` for a line that is not a
    proposed line (of ``unit_id``, when given); ``LineEditError`` for a bad value.
    """
    line, role = _open_line(s, line_id, actor_id=actor_id, expected=expected, unit_id=unit_id)
    issue = s.get(Issue, line.issue_id) if line.issue_id is not None else None
    after, cost, item = _checked(edit, current=line, issue=issue, ref=ref, today=today)
    changes = _changes(line, after)
    if not changes:
        return line
    approval, total = _approval_after(
        s, line.unit_id, role, after, cost, replacing=line.id, ref=ref
    )

    # Everything is valid: write.
    flags = _flags(line.flags, after, item, ref)
    for name, value in _stored_fields(after).items():
        setattr(line, name, value)
    _store_cost(line, cost)
    line.flags = flags
    line.edited_by, line.edited_at = actor_id, utcnow()
    if not line.included:
        line.approval_id = None
    elif approval is not None:
        line.approval_id = approval.id
    if approval is not None:
        approval.total = total
    s.flush()
    log_activity(
        s,
        line.unit_id,
        actor_id=actor_id,
        action=LINE_EDITED,
        detail={"line_id": line.id, "changes": changes},
    )
    return line


def add_line(
    s: Session,
    unit_id: str,
    edit: LineEdit,
    *,
    actor_id: str,
    ref: Reference,
    today: date,
) -> ScopeLine:
    """Add a line by hand. It counts as touched, so a Planner re-run keeps it."""
    role = editor_role(s, unit_id, actor_id)
    added = s.scalar(
        select(func.count())
        .select_from(ScopeLine)
        .where(ScopeLine.unit_id == unit_id, ScopeLine.source == "manual")
    )
    if (added or 0) >= MAX_MANUAL_LINES:
        raise LineEditError({"_": f"A unit can have at most {MAX_MANUAL_LINES} hand-added lines."})
    errors: dict[str, str] = {}
    issue = None
    if edit.issue_id:
        issue = s.get(Issue, edit.issue_id)
        if issue is None or issue.unit_id != unit_id or issue.removed:
            errors["issue_id"] = "That isn't an open issue of this unit."
            issue = None
    after, cost, item = _checked(
        edit, current=None, issue=issue, ref=ref, today=today, errors=errors
    )
    approval, total = _approval_after(s, unit_id, role, after, cost, replacing=None, ref=ref)

    line = ScopeLine(
        unit_id=unit_id,
        issue_id=issue.id if issue is not None else None,
        source="manual",
        planner_original=None,
        status="proposed",
        is_change_request=False,
        flags=_flags([], after, item, ref),
        edited_by=actor_id,
        edited_at=utcnow(),
        **_stored_fields(after),
    )
    _store_cost(line, cost)
    if approval is not None:
        line.approval_id = approval.id if line.included else None
        approval.total = total
    s.add(line)
    s.flush()
    log_activity(
        s,
        unit_id,
        actor_id=actor_id,
        action=LINE_ADDED,
        detail={"line_id": line.id, "line": snapshot(line)},
    )
    return line


def delete_line(
    s: Session, line_id: str, *, actor_id: str, expected: str, unit_id: str | None = None
) -> None:
    """Delete a hand-added line. A Planner line can't be deleted (``PermissionError``), only
    left out, so what the Planner proposed stays on record."""
    line, role = _open_line(s, line_id, actor_id=actor_id, expected=expected, unit_id=unit_id)
    if line.source != "manual":
        raise PermissionError("a line the Planner proposed can only be left out, not deleted")
    approval, total = None, _ZERO
    if role == "asset_manager":
        approval = pending_scope_approval(s, line.unit_id)
        assert approval is not None  # editor_role requires it
        total = _approval_total(s, approval, without=line.id)
        if total <= 0:
            raise LineEditError(
                {"_": "The scope total must be more than 0. Send the scope back instead."}
            )
    unit, gone = line.unit_id, snapshot(line)
    s.delete(line)
    if approval is not None:
        approval.total = total
    s.flush()
    log_activity(
        s, unit, actor_id=actor_id, action=LINE_DELETED, detail={"line_id": line_id, "line": gone}
    )


def line_version(line: ScopeLine) -> str:
    """A short fingerprint of the line as shown, to refuse a save made from an older page."""
    stamp = line.edited_at.isoformat() if line.edited_at is not None else ""
    data = json.dumps(snapshot(line), sort_keys=True)
    return hashlib.sha256(f"{data}|{stamp}".encode()).hexdigest()[:16]


def approval_version(s: Session, approval: Approval) -> str:
    """A short fingerprint of a waiting scope as an asset manager is shown it: the total asked
    for and every line. A decision from a page showing something else is refused."""
    lines = s.scalars(
        select(ScopeLine)
        .where(ScopeLine.unit_id == approval.unit_id, ScopeLine.is_change_request.is_(False))
        .order_by(ScopeLine.id)
    )
    rows = [[line.id, snapshot(line)] for line in lines]
    data = json.dumps([approval.id, str(to_money(approval.total)), rows], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def edited_since_requested(s: Session, approval: Approval) -> bool:
    """Someone added, changed or deleted a line after this approval was asked for."""
    found = s.scalar(
        select(Activity.id)
        .where(
            Activity.unit_id == approval.unit_id,
            Activity.action.in_(LINE_ACTIONS),
            Activity.at > approval.created_at,
        )
        .limit(1)
    )
    return found is not None


def line_history(s: Session, line_id: str) -> list[Activity]:
    """The line's ``scope_line_*`` activity rows, newest first."""
    line = s.get(ScopeLine, line_id)
    if line is None:
        return []
    rows = s.scalars(
        select(Activity)
        .where(Activity.unit_id == line.unit_id, Activity.action.in_(LINE_ACTIONS))
        .order_by(Activity.at.desc(), Activity.id.desc())
    )
    return [row for row in rows if row.detail.get("line_id") == line_id]


# --- helpers -----------------------------------------------------------------------------------


def _open_line(
    s: Session, line_id: str, *, actor_id: str, expected: str, unit_id: str | None
) -> tuple[ScopeLine, Role]:
    """The line, locked through its unit, once the actor may edit it and saw it as it is."""
    found = s.get(ScopeLine, line_id)
    if found is None or (unit_id is not None and found.unit_id != unit_id):
        raise LookupError(f"scope line {line_id!r} not found")
    role = editor_role(s, found.unit_id, actor_id)
    line = s.scalars(
        select(ScopeLine)
        .where(ScopeLine.id == line_id)
        .execution_options(populate_existing=True)  # as stored, not as read before the lock
    ).one_or_none()
    if line is None or line.status != "proposed" or line.is_change_request:
        raise LookupError(f"scope line {line_id!r} is not a proposed line")
    if line_version(line) != expected:
        raise StaleLine(f"scope line {line_id!r} changed since it was read")
    return line, role


def _checked(
    edit: LineEdit,
    *,
    current: ScopeLine | None,
    issue: Issue | None,
    ref: Reference,
    today: date,
    errors: dict[str, str] | None = None,
) -> tuple[ScopeLine, LineCost, InventoryItem | None]:
    """The line as the edit would leave it (not in the session), its cost and its item.

    ``LineEditError`` listing every bad field.
    """
    errors = dict(errors or {})
    description = clean_text(edit.description or "")
    if not description:
        errors["description"] = "Describe the work."
    elif len(description) > DESCRIPTION_MAX:
        errors["description"] = f"Keep the description to {DESCRIPTION_MAX} characters."
    room = normalize_room(edit.room)
    if room is None:
        errors["room"] = "Choose a room."
    tier = _checked_tier(edit.tier, issue, ref, errors)

    task_code = edit.task_code or None
    # A task that has since left the rates file may stay on its line, but not be newly picked.
    kept = current is not None and task_code == current.task_code
    if task_code is not None and task_code not in ref.labor and not kept:
        errors["task_code"] = "That labor task isn't in the current rates."

    qty = _checked_qty(edit.measured_qty, errors)
    unit_text = clean_text(edit.qty_unit or "")
    qty_unit = norm_unit(unit_text)
    if not qty_unit or len(unit_text) > UNIT_MAX:
        errors["qty_unit"] = f"Enter a unit of 1 to {UNIT_MAX} characters."

    after = ScopeLine(
        description=description,
        room=room,
        tier=tier,
        task_code=task_code,
        measured_qty=qty,
        qty_unit=qty_unit,
        supply_install=bool(edit.supply_install),
        included=bool(edit.included),
        si_price=None,
        substitution_group=None,
        primary_sku=None,
        fallback_skus=[],
        fallback_shortfall=0,
        procurement_needed=False,
        pm_estimate=None,
        labor_rate=None,
        labor_rate_overridden=False,
    )
    item = None
    if edit.supply_install:
        after.si_price = _checked_money(edit.si_price, "si_price", errors)
    else:
        item = _supply_item(after, edit, current, ref, today, errors)
        after.labor_rate, after.labor_rate_overridden = _rate(edit, current, task_code, ref, errors)
    if errors:
        raise LineEditError(errors)

    cost = _cost(after, item, ref)
    if cost.labor > MAX_ESTIMATE:
        raise LineEditError({"labor_rate": f"The labor on one line can't exceed {MAX_ESTIMATE}."})
    if cost.total > MAX_ESTIMATE:
        field = "si_price" if after.supply_install else "quantity"
        raise LineEditError({field: f"One line can't cost more than {MAX_ESTIMATE}."})
    after.purchase_qty = cost.purchase_qty
    return after, cost, item


def _checked_tier(value: Tier, issue: Issue | None, ref: Reference, errors: dict[str, str]) -> str:
    try:
        tier = Tier(value)
    except ValueError:
        errors["tier"] = "Choose a tier."
        return ""
    if issue is not None and apply_floor(tier, issue.severity, ref.tier_rules) is not tier:
        floor = apply_floor(Tier.LOW, issue.severity, ref.tier_rules)
        severity = issue.severity.replace("_", "-")
        errors["tier"] = (
            f"This line fixes a {severity} issue, so it can't be below {floor.value.capitalize()}."
        )
    return tier.value


def _checked_qty(value: Decimal, errors: dict[str, str]) -> Decimal:
    if isinstance(value, Decimal) and value.is_finite() and 0 < value <= MAX_MEASURED_QTY:
        qty = value.quantize(_SIX_PLACES, rounding=ROUND_HALF_UP)
        if qty > 0:
            return qty
    errors["quantity"] = f"Enter a quantity above 0 and at most {MAX_MEASURED_QTY}."
    return _ZERO


def _in_range(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and 0 <= value <= MAX_ESTIMATE


def _checked_money(value: Decimal | None, field: str, errors: dict[str, str]) -> Decimal | None:
    if value is None:
        return None
    if not _in_range(value):
        errors[field] = f"Enter an amount from 0 to {MAX_ESTIMATE}."
        return None
    return to_money(value)


def _supply_item(
    after: ScopeLine,
    edit: LineEdit,
    current: ScopeLine | None,
    ref: Reference,
    today: date,
    errors: dict[str, str],
) -> InventoryItem | None:
    """Set an install-only line's item (or its estimate) on ``after``. Only approved items."""
    if not edit.sku:
        after.procurement_needed = True
        after.pm_estimate = _checked_money(edit.estimate, "estimate", errors)
        return None
    item = next((i for i in ref.catalog.active(today) if i.sku == edit.sku), None)
    if item is None:
        errors["sku"] = (
            f"{clean_text(edit.sku)[:64]} is no longer an approved item. Choose another."
        )
        return None
    after.primary_sku = item.sku
    options = (
        [current.primary_sku, *current.fallback_skus]
        if current is not None and current.primary_sku is not None
        else []
    )
    if current is not None and item.sku in options:
        # The same item, or one of the line's fallbacks: swap, keep the group.
        after.substitution_group = current.substitution_group
        after.fallback_skus = (
            list(current.fallback_skus)
            if item.sku == current.primary_sku
            else [sku for sku in options if sku is not None and sku != item.sku]
        )
        after.fallback_shortfall = current.fallback_shortfall
    else:
        # Outside the line's group: the line moves to the item's group.
        after.substitution_group = item.substitution_group
        group = ref.catalog.search(today, substitution_group=item.substitution_group)
        after.fallback_skus = [other.sku for other in group if other.sku != item.sku]
        after.fallback_shortfall = max(0, FALLBACKS_WANTED - len(after.fallback_skus))
    return item


def _rate(
    edit: LineEdit,
    current: ScopeLine | None,
    task_code: str | None,
    ref: Reference,
    errors: dict[str, str],
) -> tuple[Decimal | None, bool]:
    """The line's labor rate and whether a person typed it. Blank means the company rate."""
    labor = ref.labor.get(task_code) if task_code else None
    company = labor.rate if labor is not None else None
    typed = edit.labor_rate
    if typed is None:
        return company, False
    if not _in_range(typed):
        errors["labor_rate"] = f"Enter a rate from 0 to {MAX_ESTIMATE}."
        return None, False
    typed = typed.quantize(_SIX_PLACES, rounding=ROUND_HALF_UP)
    if (
        current is not None
        and not current.supply_install
        and not current.labor_rate_overridden
        and typed == effective_labor_rate(current, ref)
    ):
        # The panel shows the company rate; sent back untouched, it is not a typed rate.
        return (current.labor_rate if task_code == current.task_code else company), False
    return typed, True


def _cost(line: ScopeLine, item: InventoryItem | None, ref: Reference) -> LineCost:
    """The line's cost, counting 0 for a price or estimate not entered yet (a draft)."""
    try:
        return price_line(line, item=item, ref=ref)
    except MissingPrice:
        return LineCost(None, to_money(_ZERO), to_money(_ZERO), to_money(_ZERO))
    except MissingEstimate:
        rate = effective_labor_rate(line, ref)
        return line_cost_at_rate(line.measured_qty, None, rate, estimate=_ZERO)


def _stored_fields(line: ScopeLine) -> dict[str, Any]:
    names = (
        "description",
        "room",
        "tier",
        "task_code",
        "measured_qty",
        "qty_unit",
        "supply_install",
        "included",
        "si_price",
        "substitution_group",
        "primary_sku",
        "fallback_skus",
        "fallback_shortfall",
        "procurement_needed",
        "pm_estimate",
        "labor_rate",
        "labor_rate_overridden",
    )
    return {name: getattr(line, name) for name in names}


def _store_cost(line: ScopeLine, cost: LineCost) -> None:
    line.purchase_qty = cost.purchase_qty
    line.materials, line.labor, line.total = cost.materials, cost.labor, cost.total


def _flags(
    flags: list[str], line: ScopeLine, item: InventoryItem | None, ref: Reference
) -> list[str]:
    installing = not line.supply_install
    labor = ref.labor.get(line.task_code) if line.task_code else None
    mismatch = installing and unit_mismatch(line.qty_unit, item, labor)
    out = with_flag(flags, FLAG_UNIT_MISMATCH, mismatch)
    missing = installing and effective_labor_rate(line, ref) is None
    out = with_flag(out, FLAG_LABOR_MISSING, missing)
    short = item is not None and line.fallback_shortfall > 0
    return with_flag(out, FLAG_FALLBACK_SHORTFALL, short)


def _changes(line: ScopeLine, after: ScopeLine) -> dict[str, list[Any]]:
    """``{field: [old, new]}`` for the editable fields that differ."""
    old, new = snapshot(line), snapshot(after)
    changes = {name: [old[name], new[name]] for name in old if old[name] != new[name]}
    if bool(line.labor_rate_overridden) != bool(after.labor_rate_overridden):
        changes["labor_rate_overridden"] = [
            bool(line.labor_rate_overridden),
            bool(after.labor_rate_overridden),
        ]
    return changes


def _approval_after(
    s: Session,
    unit_id: str,
    role: Role,
    after: ScopeLine,
    cost: LineCost,
    *,
    replacing: str | None,
    ref: Reference,
) -> tuple[Approval | None, Decimal]:
    """For an asset manager: the pending approval and its total with this line as ``after``.

    A waiting scope is not a draft, so an included line must be fully priced, and the total must
    stay above 0 (``LineEditError``).
    """
    if role != "asset_manager":
        return None, _ZERO
    if after.included and (missing := missing_pricing(after, ref)):
        raise LineEditError({field: _MISSING_MESSAGES[field] for field in missing})
    approval = pending_scope_approval(s, unit_id)
    assert approval is not None  # editor_role requires it
    total = _approval_total(s, approval, without=replacing)
    if after.included:
        total = to_money(total + cost.total)
    if total <= 0:
        raise LineEditError(
            {"included": "The scope total must be more than 0. Send the scope back instead."}
        )
    if total > MAX_SCOPE_TOTAL:
        raise LineEditError({"_": f"The scope total {total} is too large to store."})
    return approval, total


def _approval_total(s: Session, approval: Approval, *, without: str | None) -> Decimal:
    """The total of the approval's included lines, leaving out line ``without``."""
    lines = s.scalars(
        select(ScopeLine).where(
            ScopeLine.unit_id == approval.unit_id,
            ScopeLine.approval_id == approval.id,
            ScopeLine.included.is_(True),
            ScopeLine.is_change_request.is_(False),
        )
    )
    return to_money(sum((line.total for line in lines if line.id != without), _ZERO))
