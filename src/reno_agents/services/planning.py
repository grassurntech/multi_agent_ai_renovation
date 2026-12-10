"""Planning: run the Planner, reconcile its lines, then the PM's scope submission and AM decision.

The Planner's answer is untrusted. Reconciliation is the boundary (Review Focus 3): a line for an
issue that is not one of this unit's open issues is dropped; a group that is not in the active
catalog becomes "procurement needed"; unknown task codes and mismatched units are flagged; every
item pick and every cost is done here in code. Stage changes go only through ``apply_event``.

These functions flush but never commit: the caller (or the job worker) owns the transaction.
"""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents.planner import (
    PlannerLineOut,
    PlannerOutput,
    build_planner_agent,
    planner_message,
)
from reno_agents.agents.runtime import run_with_retry
from reno_agents.calc.costing import (
    LineCost,
    MissingEstimate,
    MissingLaborRate,
    MissingPrice,
    approval_limit,
    line_cost_at_rate,
    price_cost,
)
from reno_agents.calc.money import to_money
from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Approval, Issue, Job, ScopeLine, Unit, User
from reno_agents.domain.enums import Event, Stage, Tier
from reno_agents.domain.lifecycle import InvalidTransition, TransitionContext, allowed_events
from reno_agents.domain.tiers import apply_floor
from reno_agents.inventory.schema import InventoryItem, LaborRate
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.media.intake import normalize_room
from reno_agents.reference import Reference
from reno_agents.services.activity import LINE_EDITED, log_activity
from reno_agents.services.units import apply_event

# More lines than this for one issue is model noise; the extra lines are dropped and flagged.
MAX_LINES_PER_ISSUE = 5
# DecimalType holds 12 integer digits; a larger scope total is refused before anything is written.
MAX_SCOPE_TOTAL = Decimal("999999999999.99")
DESCRIPTION_MAX = 300
NOTE_MAX = 300
UNIT_MAX = 32

FLAG_UNIT_MISMATCH = "unit_mismatch"
FLAG_LABOR_MISSING = "labor_rate_missing"
FLAG_FALLBACK_SHORTFALL = "fallback_shortfall"
FLAG_NOT_PLANNED = "not_planned_by_agent"
FLAG_QTY_DIFFERS = "qty_differs_from_issue"
FLAG_LINES_CAPPED = "lines_capped"
FLAG_ISSUE_REMOVED = "issue_removed"  # a line people kept, whose issue is gone

PM_ROLE = "pm"
AM_ROLE = "asset_manager"

LINES_INCLUDED = "scope_lines_included"
BUDGET_CHANGED = "unit_budget_changed"
# While the unit is in these stages its PM may set the budget; while it waits for approval, the
# asset manager deciding it may.
BUDGET_STAGES_PM = (Stage.DRAFT, Stage.ASSESSED, Stage.PLANNED)

# A line the model left out starts in the tier its issue's severity suggests (then the floor).
_PLACEHOLDER_TIER = {"minor": Tier.LOW, "moderate": Tier.MEDIUM, "major": Tier.HIGH}

_QTY_STEP = Decimal("0.000001")  # DecimalType stores at most 6 decimal places
_ZERO_MONEY = to_money(Decimal("0"))


@dataclass(frozen=True)
class ScopeSelection:
    """The PM's choice: which proposed lines to include, item swaps and procurement estimates.

    ``swaps`` maps a line id to a SKU, which must be that line's primary or one of its fallbacks.
    ``estimates`` maps a procurement-needed line id to the PM's materials estimate.
    """

    included_line_ids: frozenset[str]
    swaps: Mapping[str, str]
    estimates: Mapping[str, Decimal]


# --- planning ----------------------------------------------------------------------------------


def run_planning(
    s: Session,
    unit_id: str,
    *,
    settings: Settings,
    ref: Reference,
    today: date,
    actor_id: str | None = None,
) -> list[ScopeLine]:
    """Plan the unit's open issues and replace the proposed lines nobody touched. Returns the
    new lines.

    A line a person edited or added is kept, and so are the other lines of its issue; the
    Planner is only asked about the issues with no kept line. A kept line whose issue has been
    removed is flagged.

    Raises ``LookupError`` for an unknown unit and ``InvalidTransition`` if the unit cannot be
    planned in its stage, both before the model is called. With no issue to plan there is no
    model call. The model call happens before the first write (SQLite holds the write lock from
    the first flush until the caller commits).
    """
    unit = _unit(s, unit_id)
    _require_event(unit, Event.PLANNER_RUN)
    held = _held_issues(_proposed_lines(s, unit_id).values())
    issues = [issue for issue in _open_issues(s, unit_id) if issue.id not in held]
    lines: list[ScopeLine] = []
    if issues:
        parts = planner_message(issues, ref, today)
        answer = asyncio.run(
            run_with_retry(
                lambda: build_planner_agent(settings.planner_model), parts, PlannerOutput
            )
        )
        lines = _reconcile(unit_id, issues, answer, settings=settings, ref=ref, today=today)

    # First write: lock the unit and re-check its stage, then replace the proposed lines.
    apply_event(s, unit_id, Event.PLANNER_RUN, actor_id=actor_id)
    # Someone may have edited while the model was answering: decide on what is stored now.
    old = _proposed_lines(s, unit_id)
    held = _held_issues(old.values())
    still_open = {issue.id: issue for issue in _open_issues(s, unit_id)}
    planned = {issue.id for issue in issues}
    for line in old.values():
        if _touched(line) or line.issue_id in held:
            gone = line.issue_id is not None and line.issue_id not in still_open
            line.flags = with_flag(line.flags, FLAG_ISSUE_REMOVED, gone)
            if line.issue_id in still_open:
                _raise_to_floor(s, line, still_open[line.issue_id], ref, actor_id=actor_id)
        elif line.issue_id in planned or line.issue_id not in still_open:
            s.delete(line)
    lines = [line for line in lines if line.issue_id not in held]
    s.add_all(lines)
    s.flush()
    return lines


def _raise_to_floor(
    s: Session, line: ScopeLine, issue: Issue, ref: Reference, *, actor_id: str | None
) -> None:
    """Raise a kept line, and record it, if its issue now asks for a higher tier."""
    floor = _tier(Tier(line.tier), issue, ref).value
    if floor != line.tier:
        log_activity(
            s,
            line.unit_id,
            actor_id=actor_id,
            action=LINE_EDITED,
            detail={"line_id": line.id, "changes": {"tier": [line.tier, floor]}},
        )
        line.tier = floor


def _check_floors(s: Session, unit_id: str, lines: Sequence[ScopeLine], ref: Reference) -> None:
    """``ValueError`` if a line sits below the tier its issue's severity asks for now: the issue
    may have been rated higher after the line's tier was chosen."""
    issues = {issue.id: issue for issue in _open_issues(s, unit_id)}
    for line in lines:
        issue = issues.get(line.issue_id or "")
        if issue is None:
            continue
        floor = _tier(Tier(line.tier), issue, ref).value
        if floor != line.tier:
            raise ValueError(
                f"“{line.description}” has to be {floor} priority, because its issue is rated "
                f"{issue.severity.replace('_', ' ')}. Change it under Edit line."
            )


def _open_issues(s: Session, unit_id: str) -> list[Issue]:
    """The unit's issues that have not been removed, as stored now, oldest first."""
    rows = s.scalars(
        select(Issue)
        .where(Issue.unit_id == unit_id, Issue.removed.is_(False))
        .execution_options(populate_existing=True)
    )
    return sorted(rows, key=lambda i: (i.created_at, i.id))


def _touched(line: ScopeLine) -> bool:
    """A person added or changed this line, so the Planner must not replace it."""
    return line.source == "manual" or line.edited_at is not None


def _held_issues(lines: Iterable[ScopeLine]) -> set[str]:
    """The issues with a touched line: all their lines are kept."""
    return {line.issue_id for line in lines if line.issue_id is not None and _touched(line)}


@register("plan_unit")
def plan_unit(s: Session, job: Job, ctx: WorkerContext) -> None:
    """Job handler: plan ``job.unit_id``. Writes through ``s``; the worker commits."""
    if job.unit_id is None:
        raise ValueError("a plan_unit job needs a unit")
    run_planning(s, job.unit_id, settings=ctx.settings, ref=ctx.reference(s), today=ctx.today())


def _reconcile(
    unit_id: str,
    issues: list[Issue],
    answer: PlannerOutput,
    *,
    settings: Settings,
    ref: Reference,
    today: date,
) -> list[ScopeLine]:
    by_id = {issue.id: issue for issue in issues}
    groups = {name.casefold(): name for name in ref.catalog.groups(today)}
    tasks = {code.casefold(): code for code in ref.labor}
    counts: dict[str, int] = {}
    capped: set[str] = set()
    lines: list[ScopeLine] = []

    for out in answer.lines:
        issue = by_id.get(out.issue_id)
        if issue is None:
            continue  # not one of this unit's open issues: never stored
        if counts.get(issue.id, 0) >= MAX_LINES_PER_ISSUE:
            capped.add(issue.id)
            continue
        qty = out.measured_qty.quantize(_QTY_STEP, rounding=ROUND_HALF_UP)
        if qty <= 0:
            continue
        counts[issue.id] = counts.get(issue.id, 0) + 1
        lines.append(
            _priced_line(
                unit_id, issue, out, qty, groups, tasks, settings=settings, ref=ref, today=today
            )
        )

    for line in lines:
        if line.issue_id in capped:
            line.flags = [*line.flags, FLAG_LINES_CAPPED]
    for issue in issues:
        if issue.id not in counts:
            lines.append(_placeholder(unit_id, issue, ref))
    return lines


def _priced_line(
    unit_id: str,
    issue: Issue,
    out: PlannerLineOut,
    qty: Decimal,
    groups: Mapping[str, str],
    tasks: Mapping[str, str],
    *,
    settings: Settings,
    ref: Reference,
    today: date,
) -> ScopeLine:
    flags: list[str] = []
    group = (
        groups.get(out.substitution_group.strip().casefold()) if out.substitution_group else None
    )
    pick = ref.catalog.pick(group, settings.preferred_grade, today) if group else None
    task_code = tasks.get(out.task_code.strip().casefold()) if out.task_code else None
    labor = ref.labor[task_code] if task_code else None
    qty_unit = norm_unit(out.qty_unit)

    if unit_mismatch(qty_unit, pick.primary if pick else None, labor):
        flags.append(FLAG_UNIT_MISMATCH)
    if labor is None:
        flags.append(FLAG_LABOR_MISSING)
    if pick is not None and pick.fallback_shortfall > 0:
        flags.append(FLAG_FALLBACK_SHORTFALL)
    issue_qty = _issue_qty(issue)
    if (
        issue_qty is not None
        and qty_unit == norm_unit(issue.quantity_unit or "")
        and qty != issue_qty
    ):
        flags.append(FLAG_QTY_DIFFERS)

    rate = labor.rate if labor else None
    if pick is None:
        purchase_qty, materials, labor_cost, total = None, _ZERO_MONEY, _ZERO_MONEY, _ZERO_MONEY
    else:
        cost = line_cost_at_rate(qty, pick.primary, rate)
        purchase_qty, materials, labor_cost, total = (
            cost.purchase_qty,
            cost.materials,
            cost.labor,
            cost.total,
        )

    note = clean_text(out.procurement_note or "")[:NOTE_MAX] or None
    return _as_planned(
        unit_id=unit_id,
        issue_id=issue.id,
        room=issue_room(issue),
        tier=_tier(out.tier, issue, ref).value,
        description=(clean_text(out.description) or issue.description)[:DESCRIPTION_MAX],
        task_code=task_code,
        substitution_group=group if pick is not None else None,
        primary_sku=pick.primary.sku if pick else None,
        fallback_skus=[item.sku for item in pick.fallbacks] if pick else [],
        fallback_shortfall=pick.fallback_shortfall if pick else 0,
        measured_qty=qty,
        qty_unit=qty_unit or "unknown",
        purchase_qty=purchase_qty,
        materials=materials,
        labor=labor_cost,
        total=total,
        procurement_needed=pick is None,
        procurement_note=note if pick is None else None,
        pm_estimate=None,
        flags=flags,
        included=True,
        status="proposed",
        labor_rate=rate,
    )


def _placeholder(unit_id: str, issue: Issue, ref: Reference) -> ScopeLine:
    """A procurement-needed line for an issue the model left out, so the PM sees every issue."""
    qty = _issue_qty(issue)
    if qty is None or not qty.is_finite() or qty <= 0:
        qty = Decimal("1")
    start = _PLACEHOLDER_TIER.get(issue.severity, Tier.HIGH)
    return _as_planned(
        unit_id=unit_id,
        issue_id=issue.id,
        room=issue_room(issue),
        tier=_tier(start, issue, ref).value,
        description=issue.description[:DESCRIPTION_MAX],
        task_code=None,
        substitution_group=None,
        primary_sku=None,
        fallback_skus=[],
        fallback_shortfall=0,
        measured_qty=qty,
        qty_unit=norm_unit(issue.quantity_unit or "") or "each",
        purchase_qty=None,
        materials=_ZERO_MONEY,
        labor=_ZERO_MONEY,
        total=_ZERO_MONEY,
        procurement_needed=True,
        procurement_note=None,
        pm_estimate=None,
        flags=[FLAG_NOT_PLANNED],
        included=True,
        status="proposed",
        labor_rate=None,
    )


def _as_planned(**fields: Any) -> ScopeLine:
    """A line as the Planner proposed it, keeping its first values to show beside later edits."""
    line = ScopeLine(source="planner", supply_install=False, labor_rate_overridden=False, **fields)
    line.planner_original = snapshot(line)
    return line


# --- pricing a stored line ---------------------------------------------------------------------


def effective_labor_rate(line: ScopeLine, ref: Reference) -> Decimal | None:
    """The labor rate an install-only line is priced at: its own, else the company rate for its
    task, else None."""
    if line.labor_rate is not None:
        return line.labor_rate
    labor = _labor(line, ref)
    return labor.rate if labor is not None else None


def stored_cost(line: ScopeLine, ref: Reference) -> LineCost:
    """What the line's stored figures come to.

    A line saved while its labor task had no company rate holds no labor. If there is a rate
    now (the task is back in the rates file), the labor is added here, so a scope can't be
    totalled or submitted without it.
    """
    rate = None if line.supply_install else effective_labor_rate(line, ref)
    if line.labor_rate is None and rate and not line.labor:
        labor = to_money(rate * line.measured_qty)
        return LineCost(line.purchase_qty, line.materials, labor, to_money(line.materials + labor))
    return LineCost(line.purchase_qty, line.materials, line.labor, line.total)


def price_line(line: ScopeLine, *, item: InventoryItem | None, ref: Reference) -> LineCost:
    """What ``line`` costs as it is now. ``item`` is its catalog item, if it has one.

    ``MissingPrice`` for a supply-and-install line with no price, ``MissingEstimate`` for a
    procurement-needed line with no estimate. A missing labor rate counts 0 here;
    ``submit_scope`` refuses it.
    """
    if line.supply_install:
        if line.si_price is None:
            raise MissingPrice(f"line {line.id!r} needs a supply and install price")
        return price_cost(line.si_price)
    return line_cost_at_rate(
        line.measured_qty,
        item,
        effective_labor_rate(line, ref),
        estimate=line.pm_estimate if line.procurement_needed else None,
    )


def missing_pricing(line: ScopeLine, ref: Reference) -> list[str]:
    """What an included line still needs before it can be approved, as form field names:
    ``si_price``, or ``estimate`` and/or ``labor_rate``. A rate of 0 counts as entered."""
    if line.supply_install:
        return ["si_price"] if line.si_price is None else []
    missing = []
    if line.procurement_needed and line.pm_estimate is None:
        missing.append("estimate")
    if effective_labor_rate(line, ref) is None:
        missing.append("labor_rate")
    return missing


def snapshot(line: ScopeLine) -> dict[str, str | bool | None]:
    """The fields a person can edit, as strings that read the same before and after storage."""
    return {
        "description": line.description,
        "room": line.room,
        "tier": line.tier,
        "task_code": line.task_code,
        "measured_qty": _plain(line.measured_qty),
        "qty_unit": line.qty_unit,
        "supply_install": bool(line.supply_install),
        "primary_sku": line.primary_sku,
        "labor_rate": _plain(line.labor_rate),
        "si_price": _amount(line.si_price),
        "pm_estimate": _amount(line.pm_estimate),
        "included": bool(line.included),
    }


def _plain(value: Decimal | None) -> str | None:
    """``420.000000`` and ``420`` both become ``"420"``."""
    return None if value is None else format(value.normalize(), "f")


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else str(to_money(value))


def _tier(proposed: Tier, issue: Issue, ref: Reference) -> Tier:
    return apply_floor(proposed, issue.severity, ref.tier_rules)


def issue_room(issue: Issue) -> str:
    """The issue's room on intake's fixed list, so a line's room matches the media rooms."""
    return normalize_room(issue.room) or "Other"


def _issue_qty(issue: Issue) -> Decimal | None:
    """The issue's quantity: the confirmed one when there is one, else the estimate."""
    if issue.confirmed_quantity is not None:
        return issue.confirmed_quantity
    return issue.est_quantity


def clean_text(text: str) -> str:
    """Model text as one line: control and other non-printing characters removed."""
    printable = "".join(ch if ch.isprintable() else (" " if ch.isspace() else "") for ch in text)
    return " ".join(printable.split())


def norm_unit(unit: str) -> str:
    """``"Sq Ft"``, ``"sq-ft"`` and ``"sq_ft"`` all become ``"sq_ft"``."""
    words = clean_text(unit).casefold().replace("-", " ").replace("_", " ").split()
    return "_".join(words)[:UNIT_MAX]


def unit_mismatch(qty_unit: str, item: InventoryItem | None, labor: LaborRate | None) -> bool:
    """The quantity's unit differs from the item's coverage unit or the labor rate's unit."""
    return (item is not None and qty_unit != norm_unit(item.coverage_unit)) or (
        labor is not None and qty_unit != norm_unit(labor.unit)
    )


# --- scope submission and the asset manager's decision -----------------------------------------


def submit_scope(
    s: Session,
    unit_id: str,
    selection: ScopeSelection,
    *,
    actor_id: str,
    settings: Settings,
    ref: Reference,
    today: date,
) -> Stage:
    """Apply the PM's selection, price it in code and submit it. Returns the new stage.

    Everything is validated before anything is written: ids must be this unit's proposed lines,
    swaps must be the line's primary or a fallback and still approved on ``today``, every
    included procurement-needed line needs an estimate (``MissingEstimate``), and estimates are
    only for procurement-needed lines.
    ``actor_id`` must be the unit's own PM, active and still a PM (``PermissionError``).
    A scope QA could never check is refused: ``ValueError("scope is empty")`` when no line is
    included, ``ValueError("scope total must be greater than 0")`` for a $0 total (TD-017). So is
    a scope whose roadmap cannot be scheduled from ``today`` (TD-014).
    Every included line must be fully priced: a supply-and-install line needs its price
    (``MissingPrice``), an install-only one a labor rate, 0 included (``MissingLaborRate``).
    A total strictly over the approval limit (``settings.approval_threshold``, or the unit's
    budget if that is lower) waits for the asset manager.
    """
    unit = _require_scope_pm(s, unit_id, actor_id)
    lines = _proposed_lines(s, unit_id)
    included = set(selection.included_line_ids)
    _check_ids(lines, selection)
    if not included:
        raise ValueError("scope is empty")

    approved_items = {item.sku: item for item in ref.catalog.active(today)}
    costs = _checked_choices(lines, selection, approved_items, ref)
    for line_id in sorted(included):
        if lines[line_id].procurement_needed and line_id not in selection.estimates:
            raise MissingEstimate(f"line {line_id!r} needs a PM cost estimate to be included")
    for line_id in sorted(included):
        line = lines[line_id]
        missing = missing_pricing(line, ref)
        if "si_price" in missing:
            raise MissingPrice(f"Add a supply and install price for “{line.description}”.")
        if "labor_rate" in missing:
            raise MissingLaborRate(f"Add a labor rate for “{line.description}” (0 is fine).")
    _check_floors(s, unit_id, [lines[i] for i in sorted(included)], ref)
    labor_added = []
    for line_id in sorted(included - costs.keys()):
        cost = stored_cost(lines[line_id], ref)
        if cost.total != lines[line_id].total:
            costs[line_id] = cost
            labor_added.append(lines[line_id])
    total = to_money(
        sum((costs[i].total if i in costs else lines[i].total for i in included), Decimal("0"))
    )
    if total <= 0:
        raise ValueError("scope total must be greater than 0")
    if total > MAX_SCOPE_TOTAL:
        raise ValueError(f"scope total {total} is too large to store")
    _check_roadmap(
        [lines[i] for i in sorted(included)],
        start=today,
        settings=settings,
        ref=ref,
        skus=selection.swaps,
    )

    # Everything is valid: write.
    before = _snapshots(lines)
    _write_choices(lines, selection, costs, approved_items, ref)
    for line in labor_added:
        line.flags = with_flag(line.flags, FLAG_LABOR_MISSING, False)
    _mark_touched(s, unit_id, lines, before, actor_id=actor_id)
    s.flush()
    budget = unit.budget
    limit = approval_limit(settings.approval_threshold, budget)
    stage = apply_event(
        s,
        unit_id,
        Event.SCOPE_SUBMITTED,
        actor_id=actor_id,
        ctx=TransitionContext(scope_total=total, approval_threshold=limit),
    )
    auto = stage is Stage.APPROVED
    approval = Approval(
        unit_id=unit_id,
        kind="scope",
        total=total,
        requested_by=actor_id,
        decision="auto" if auto else "pending",
        decided_by=actor_id if auto else None,
        decided_at=utcnow() if auto else None,
        budget=budget,
    )
    s.add(approval)
    s.flush()
    for line_id in included:
        lines[line_id].approval_id = approval.id
    s.flush()
    if auto:
        _build_roadmap(s, unit_id, approved_on=today, settings=settings, ref=ref)
    return stage


def save_scope_draft(
    s: Session,
    unit_id: str,
    selection: ScopeSelection,
    *,
    actor_id: str,
    ref: Reference,
    today: date,
) -> None:
    """Keep the PM's choices on the proposed lines, without submitting the scope.

    The same actor, stage, id, swap and estimate checks as ``submit_scope``, and nothing is
    written when one fails. A draft may be incomplete: no line need be included and estimates
    may be missing. A procurement-needed line with no estimate in ``selection`` loses its saved
    one. No approval, stage event or roadmap is written.
    """
    _require_scope_pm(s, unit_id, actor_id)
    lines = _proposed_lines(s, unit_id)
    _check_ids(lines, selection)
    approved_items = {item.sku: item for item in ref.catalog.active(today)}
    costs = _checked_choices(lines, selection, approved_items, ref)
    before = _snapshots(lines)
    _write_choices(lines, selection, costs, approved_items, ref)
    for line in lines.values():  # blanked on a line the PM left out (included ones: done above)
        if not line.included and line.id not in selection.estimates:
            _clear_estimate(line)
    _mark_touched(s, unit_id, lines, before, actor_id=actor_id)
    s.flush()


def _snapshots(lines: Mapping[str, ScopeLine]) -> dict[str, dict[str, str | bool | None]]:
    return {line_id: snapshot(line) for line_id, line in lines.items()}


def _mark_touched(
    s: Session,
    unit_id: str,
    lines: Mapping[str, ScopeLine],
    before: Mapping[str, Mapping[str, str | bool | None]],
    *,
    actor_id: str,
) -> None:
    """Mark every line the choices changed as touched, and log what was included or left out."""
    now = utcnow()
    included: dict[str, list[bool]] = {}
    for line_id, line in lines.items():
        was = before[line_id]
        if snapshot(line) == was:
            continue
        line.edited_by, line.edited_at = actor_id, now
        if line.included != was["included"]:
            included[line_id] = [bool(was["included"]), line.included]
    if included:
        log_activity(
            s, unit_id, actor_id=actor_id, action=LINES_INCLUDED, detail={"changes": included}
        )


def _require_scope_pm(s: Session, unit_id: str, actor_id: str) -> Unit:
    """The actor may change the unit's scope now: its PM, while the unit can be submitted.

    The unit row is locked and re-read, so a draft save and a submit cannot overtake each other:
    whichever comes second sees what the first one stored.
    """
    unit = lock_unit(s, unit_id)
    actor = active_user_with_role(s, actor_id, PM_ROLE)
    if actor is None or unit.pm_user_id != actor.id:
        raise PermissionError("only the unit's PM can submit its scope")
    _require_event(unit, Event.SCOPE_SUBMITTED)
    return unit


def _proposed_lines(s: Session, unit_id: str) -> dict[str, ScopeLine]:
    rows = s.scalars(
        select(ScopeLine)
        .where(
            ScopeLine.unit_id == unit_id,
            ScopeLine.status == "proposed",
            ScopeLine.is_change_request.is_(False),
        )
        .execution_options(populate_existing=True)  # as stored, not as read before the lock
    )
    return {line.id: line for line in rows}


def _check_ids(lines: Mapping[str, ScopeLine], selection: ScopeSelection) -> None:
    for line_id in (*selection.included_line_ids, *selection.swaps, *selection.estimates):
        if not isinstance(line_id, str) or line_id not in lines:
            raise ValueError(f"{line_id!r} is not a proposed line of this unit")


def _checked_choices(
    lines: Mapping[str, ScopeLine],
    selection: ScopeSelection,
    approved_items: Mapping[str, InventoryItem],
    ref: Reference,
) -> dict[str, LineCost]:
    """The new cost of every line the selection re-prices. Raises ``ValueError``; writes nothing.

    ``selection``'s ids must already be known to be in ``lines`` (``_check_ids``).
    """
    costs: dict[str, LineCost] = {}
    for line_id, sku in selection.swaps.items():
        line = lines[line_id]
        options = [line.primary_sku, *line.fallback_skus] if line.primary_sku else []
        if sku not in options:
            raise ValueError(
                f"swap to {sku!r} is not the primary or a fallback of line {line_id!r}"
            )
        if sku not in approved_items:
            raise ValueError(f"swap to {sku!r} is no longer an approved item")
        costs[line_id] = line_cost_at_rate(
            line.measured_qty, approved_items[sku], effective_labor_rate(line, ref)
        )
    for line_id, estimate in selection.estimates.items():
        line = lines[line_id]
        if not line.procurement_needed:
            raise ValueError(f"line {line_id!r} is priced from inventory and takes no estimate")
        costs[line_id] = line_cost_at_rate(
            line.measured_qty, None, effective_labor_rate(line, ref), estimate=estimate
        )
    return costs


def _write_choices(
    lines: Mapping[str, ScopeLine],
    selection: ScopeSelection,
    costs: Mapping[str, LineCost],
    approved_items: Mapping[str, InventoryItem],
    ref: Reference,
) -> None:
    """Store a checked selection on the lines: costs, estimates, swaps and what is included."""
    for line_id, cost in costs.items():
        line = lines[line_id]
        line.purchase_qty = cost.purchase_qty
        line.materials, line.labor, line.total = cost.materials, cost.labor, cost.total
        if line_id in selection.estimates:
            line.pm_estimate = cost.materials
    for line_id, sku in selection.swaps.items():
        line = lines[line_id]
        assert line.primary_sku is not None
        options = [line.primary_sku, *line.fallback_skus]
        line.primary_sku = sku
        line.fallback_skus = [other for other in options if other != sku]  # new list: JSON column
        mismatch = unit_mismatch(line.qty_unit, approved_items[sku], _labor(line, ref))
        line.flags = with_flag(line.flags, FLAG_UNIT_MISMATCH, mismatch)
    for line in lines.values():
        line.included = line.id in selection.included_line_ids
        if not line.included:
            line.approval_id = None  # it is not part of the approval a submission writes
        elif line.id not in selection.estimates:
            _clear_estimate(line)


def _clear_estimate(line: ScopeLine) -> None:
    """Drop a procurement-needed line's saved estimate; its labor cost stays."""
    if line.procurement_needed and line.pm_estimate is not None:
        line.pm_estimate = None
        line.materials = to_money(Decimal("0"))
        line.total = line.labor


def decide_am_approval(
    s: Session,
    unit_id: str,
    *,
    approver_id: str,
    approve: bool,
    note: str | None,
    today: date,
    settings: Settings,
    ref: Reference,
) -> Stage:
    """The asset manager approves or rejects the unit's pending scope. Returns the new stage.

    Raises ``PermissionError`` unless the approver is an active user with the ``asset_manager``
    role who did not request this approval, and ``LookupError`` if the unit has no pending scope
    approval. An approval builds the roadmap (tasks, schedule, baseline, draft POs) from ``today``;
    a roadmap that cannot be scheduled raises ``ValueError`` before the decision is written.
    """
    if active_user_with_role(s, approver_id, AM_ROLE) is None:
        raise PermissionError("only an active asset manager can decide a scope approval")
    approval = pending_scope_approval(s, unit_id)
    if approval is None:
        raise LookupError(f"unit {unit_id!r} has no pending scope approval")
    if approval.requested_by == approver_id:
        raise PermissionError("an asset manager cannot decide their own scope submission")

    if approve:
        approved_lines = s.scalars(
            select(ScopeLine).where(
                ScopeLine.unit_id == unit_id,
                ScopeLine.approval_id == approval.id,
                ScopeLine.included.is_(True),
                ScopeLine.is_change_request.is_(False),
            )
        ).all()
        _check_roadmap(approved_lines, start=today, settings=settings, ref=ref)

    event = Event.AM_APPROVED if approve else Event.AM_REJECTED
    stage = apply_event(s, unit_id, event, actor_id=approver_id, note=note)
    approval.decision = "approved" if approve else "rejected"
    approval.decided_by = approver_id
    approval.decided_at = utcnow()
    approval.note = note
    s.flush()
    if approve:
        _build_roadmap(s, unit_id, approved_on=today, settings=settings, ref=ref)
    return stage


def pending_scope_approval(s: Session, unit_id: str) -> Approval | None:
    """The unit's scope waiting for an asset manager, if any."""
    pending = s.scalars(
        select(Approval).where(
            Approval.unit_id == unit_id, Approval.kind == "scope", Approval.decision == "pending"
        )
    ).all()
    return max(pending, key=lambda a: (a.created_at, a.id), default=None)


def _build_roadmap(
    s: Session, unit_id: str, *, approved_on: date, settings: Settings, ref: Reference
) -> None:
    # Imported here, not at module level: coordination imports this module's pricing helpers,
    # so the module-level dependency runs one way only (coordination -> planning).
    from reno_agents.services.coordination import on_scope_approved

    on_scope_approved(s, unit_id, approved_on=approved_on, settings=settings, ref=ref)


def _check_roadmap(
    lines: Sequence[ScopeLine],
    *,
    start: date,
    settings: Settings,
    ref: Reference,
    skus: Mapping[str, str] | None = None,
) -> None:
    """``ValueError`` now, before anything is written, if these lines can't be scheduled."""
    from reno_agents.services.coordination import check_schedule  # see _build_roadmap

    check_schedule(lines, start=start, settings=settings, ref=ref, skus=skus)


# --- the unit budget ---------------------------------------------------------------------------


class BudgetLocked(ValueError):
    """The PM tried to raise or clear the budget after the scope was first submitted."""


def set_budget(s: Session, unit_id: str, budget: Decimal | None, *, actor_id: str) -> None:
    """Set or clear the unit's budget (None clears it).

    The unit's PM may in ``BUDGET_STAGES_PM``; once the scope has been submitted they may only
    lower it, or set one where there was none (``BudgetLocked``), so a scope turned down for
    being over budget can't come back approved automatically. An asset manager who may decide
    the pending approval may change it either way. ``PermissionError`` for anyone else,
    ``ValueError`` in any other stage or for a value that isn't above 0.
    """
    unit = lock_unit(s, unit_id)
    stage = Stage(unit.stage)
    is_pm = active_user_with_role(s, actor_id, PM_ROLE) is not None and unit.pm_user_id == actor_id
    if not is_pm and active_user_with_role(s, actor_id, AM_ROLE) is None:
        raise PermissionError("only the unit's PM or an asset manager can set its budget")
    if stage is Stage.AWAITING_AM_APPROVAL:
        # Imported here: scope_edit imports this module (see _build_roadmap).
        from reno_agents.services.scope_edit import editor_role

        editor_role(s, unit_id, actor_id)  # the rule for editing a waiting scope
    elif stage not in BUDGET_STAGES_PM:
        name = stage.value.replace("_", " ")
        raise ValueError(f"the budget can't be changed while the unit is {name}")
    elif not is_pm:
        raise PermissionError("only the unit's PM can set its budget now")

    if budget is not None:
        if not isinstance(budget, Decimal) or not budget.is_finite() or budget > MAX_SCOPE_TOTAL:
            raise ValueError(f"the budget must be an amount up to {MAX_SCOPE_TOTAL}")
        budget = to_money(budget)
        if budget <= 0:
            raise ValueError("the budget must be more than 0")
    if budget == unit.budget:
        return
    if stage in BUDGET_STAGES_PM and _was_submitted(s, unit_id):
        raised = budget is None or (unit.budget is not None and budget > unit.budget)
        if raised:
            raise BudgetLocked(
                "After the scope has been submitted, the budget can only be lowered."
            )
    old, unit.budget = unit.budget, budget
    s.flush()
    log_activity(
        s,
        unit_id,
        actor_id=actor_id,
        action=BUDGET_CHANGED,
        detail={"old": _amount(old), "new": _amount(budget)},
    )


def _was_submitted(s: Session, unit_id: str) -> bool:
    first = s.scalars(
        select(Approval.id).where(Approval.unit_id == unit_id, Approval.kind == "scope")
    ).first()
    return first is not None


# --- helpers -----------------------------------------------------------------------------------


def _unit(s: Session, unit_id: str) -> Unit:
    unit = s.get(Unit, unit_id)
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    return unit


def lock_unit(s: Session, unit_id: str) -> Unit:
    """The unit as stored, with its row locked until commit (``LookupError`` if unknown)."""
    unit = s.scalars(
        select(Unit)
        .where(Unit.id == unit_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    return unit


def active_user_with_role(s: Session, user_id: str, role: str) -> User | None:
    """The user, if they exist, are active and hold ``role``."""
    user = s.get(User, user_id) if isinstance(user_id, str) else None
    if user is None or not user.active:
        return None
    roles = user.roles
    return user if isinstance(roles, list) and role in roles else None


def _require_event(unit: Unit, event: Event) -> None:
    """Refuse up front, before any model call or write, an event the stage does not allow."""
    stage = Stage(unit.stage)
    if event not in allowed_events(stage):
        raise InvalidTransition(stage, event)


def _labor(line: ScopeLine, ref: Reference) -> LaborRate | None:
    return ref.labor.get(line.task_code) if line.task_code else None


def with_flag(flags: Iterable[str], flag: str, present: bool) -> list[str]:
    """``flags`` with ``flag`` present or absent (a new list: the column is JSON)."""
    rest = [f for f in flags if f != flag]
    return [*rest, flag] if present else rest
