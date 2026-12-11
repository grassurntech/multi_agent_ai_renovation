"""Coordination: the roadmap on approval, POs, tracking, change requests and the QA hand-off.

Every number is computed here in code: tasks and their hours from the labor rates, the schedule
from ``build_schedule``, PO amounts from the approved line's price, change-request prices from
``line_cost`` and the re-approval rule from ``change_request_needs_asset_manager``. Stage changes
go only through ``apply_event``; other human actions on a unit are ``activity`` rows.

These functions flush but never commit: the caller (or the job worker) owns the transaction.

Imports run one way: this module uses the Planner's pricing helpers from ``planning``, and
``planning`` imports ``on_scope_approved`` inside a function, never at module level.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import (
    MAX_ESTIMATE,
    LineCost,
    MissingEstimate,
    MissingLaborRate,
    MissingPrice,
    change_request_needs_asset_manager,
    line_cost_at_rate,
    over_budget,
    price_cost,
)
from reno_agents.calc.money import to_money
from reno_agents.calc.schedule import (
    ScheduleLoop,
    ScheduleTask,
    WorkCalendar,
    build_schedule,
)
from reno_agents.config import Settings
from reno_agents.db.base import new_id, utcnow
from reno_agents.db.models import (
    Approval,
    Baseline,
    Commission,
    CostEntry,
    Issue,
    Media,
    PoLine,
    PurchaseOrder,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Stage, Tier
from reno_agents.domain.lifecycle import TransitionContext
from reno_agents.domain.tiers import apply_floor
from reno_agents.inventory.schema import InventoryItem
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import normalize_room
from reno_agents.reference import Reference
from reno_agents.services.activity import log_activity
from reno_agents.services.commissions import APPROVAL_KIND as COMMISSION_KIND
from reno_agents.services.commissions import budget_raises, invoice_split, invoiced
from reno_agents.services.commissions import over_quote as over_quote  # part of this module's API
from reno_agents.services.planning import (
    AM_ROLE,
    DESCRIPTION_MAX,
    FLAG_FALLBACK_SHORTFALL,
    FLAG_UNIT_MISMATCH,
    MAX_SCOPE_TOTAL,
    PM_ROLE,
    clean_text,
    effective_labor_rate,
    issue_room,
    lock_unit,
    norm_unit,
    price_line,
    unit_mismatch,
    with_flag,
)
from reno_agents.services.task_links import unit_links
from reno_agents.services.units import apply_event

TASK_STATUSES = frozenset({"not_started", "in_progress", "done", "blocked"})
COST_KINDS = frozenset({"materials", "labor"})
# A line with no labor rate is scheduled as general repairs.
DEFAULT_TRADE = "repairs"
MIN_TASK_HOURS = Decimal("1")
# Remaining hours above this are a data error. At the default 8 h day it is 1,250 working days,
# well inside the schedule's limit of MAX_TASK_WORKING_DAYS, so the work can always be
# re-scheduled (``set_task_status`` has no settings, so the cap cannot follow hours_per_day).
MAX_REMAINING_HOURS = Decimal("10000")
INVOICE_REF_MAX = 64
QA_JOB_KIND = "qa_unit"
# Set on an approved line whose SKU is no longer in the inventory file: no PO, no lead time.
FLAG_ITEM_MISSING = "item_not_in_inventory"
# Set when a procurement-needed line is linked to an item whose price differs from the PM's
# estimate; the activity row holds the difference.
FLAG_ESTIMATE_CHANGED = "estimate_changed"
# Costs are recorded while the work runs and while QA waits; not before, nor after QA (TD-014).
_COSTABLE_STAGES = (Stage.IN_PROGRESS, Stage.COMPLETE)

_HOURS_STEP = Decimal("0.000001")  # DecimalType stores at most 6 decimal places
_PRICE_STEP = _HOURS_STEP
_APPROVED_DECISIONS = ("auto", "approved")
_LIVE_LINE = ("approved", "done")


@dataclass(frozen=True)
class ChangeLine:
    """A scope line the PM adds while the unit is in progress (e.g. damage found behind a wall).

    ``estimate`` is the materials estimate, required when no approved item fits (the group is
    ``None`` or not in the catalog) and refused otherwise, as at scope submission.
    ``room`` is required when ``issue_id`` is ``None`` and is mapped onto intake's room list, so
    ``mark_work_complete`` asks for after media there too. A line for an issue takes the issue's
    room and ignores this one (TD-014).

    A ``supply_install`` line is the contractor's one price (``si_price``): it has no item,
    estimate or labor rate of its own. Any other line needs a labor rate: ``labor_rate``, or the
    company rate of its task (a typed 0 counts).
    """

    issue_id: str | None
    description: str
    substitution_group: str | None
    task_code: str | None
    measured_qty: Decimal
    qty_unit: str
    tier: Tier
    estimate: Decimal | None
    room: str | None = None
    supply_install: bool = False
    si_price: Decimal | None = None
    labor_rate: Decimal | None = None


# --- the roadmap on approval -------------------------------------------------------------------


def on_scope_approved(
    s: Session, unit_id: str, *, approved_on: date, settings: Settings, ref: Reference
) -> Baseline:
    """Turn the approved scope into the roadmap. Returns baseline version 1.

    Marks the included lines ``approved``, creates one task per line, schedules them from
    ``approved_on``, writes the baseline and drafts one PO per supplier (procurement-needed lines
    get no PO). Raises ``ValueError`` unless the unit is ``approved`` and has no baseline yet.
    """
    unit = _unit(s, unit_id)
    if Stage(unit.stage) is not Stage.APPROVED:
        raise ValueError(f"unit {unit_id!r} must be approved to build its roadmap")
    if _baselines(s, unit_id):
        raise ValueError(f"unit {unit_id!r} already has a roadmap")
    approvals = s.scalars(
        select(Approval).where(
            Approval.unit_id == unit_id,
            Approval.kind == "scope",
            Approval.decision.in_(_APPROVED_DECISIONS),
        )
    ).all()
    if not approvals:
        raise ValueError(f"unit {unit_id!r} has no approved scope")
    approval = max(approvals, key=lambda a: (a.created_at, a.id))
    lines = _ordered(
        s.scalars(
            select(ScopeLine).where(
                ScopeLine.unit_id == unit_id,
                ScopeLine.approval_id == approval.id,
                ScopeLine.included.is_(True),
                ScopeLine.is_change_request.is_(False),
            )
        )
    )

    items = _known_items(ref)
    tasks = _add_line_tasks(s, unit_id, lines, items, approved_on=approved_on, ref=ref)
    finish = _schedule(tasks, approved_on, settings)
    baseline = Baseline(
        unit_id=unit_id,
        version=1,
        start_on=approved_on,
        planned_finish=finish,
        approved_budget=to_money(sum((line.total for line in lines), Decimal("0"))),
    )
    s.add(baseline)
    _draft_pos(s, unit_id, lines, items)
    unit.approved_on = approved_on
    s.flush()
    return baseline


def _add_line_tasks(
    s: Session,
    unit_id: str,
    lines: Sequence[ScopeLine],
    items: Mapping[str, InventoryItem],
    *,
    approved_on: date,
    ref: Reference,
) -> list[Task]:
    """Mark ``lines`` approved and add one unscheduled task per line."""
    tasks = []
    for line in lines:
        line.status = "approved"
        trade, hours, ready = _task_plan(line, _line_item(line, items), approved_on, ref)
        task = Task(
            id=new_id(),
            unit_id=unit_id,
            scope_line_id=line.id,
            trade=trade,
            hours=hours,
            remaining_hours=hours,
            status="not_started",
            planned_start=approved_on,  # replaced by the schedule
            planned_finish=approved_on,
            materials_ready=ready,
        )
        s.add(task)
        tasks.append(task)
    return tasks


def _task_plan(
    line: ScopeLine, item: InventoryItem | None, approved_on: date, ref: Reference
) -> tuple[str, Decimal, date | None]:
    """A line's task: its trade, its hours from the labor rate and its materials-ready date."""
    labor = ref.labor.get(line.task_code) if line.task_code else None
    hours = MIN_TASK_HOURS
    if labor is not None:
        raw = labor.typical_hours_per_unit * line.measured_qty
        hours = max(MIN_TASK_HOURS, raw.quantize(_HOURS_STEP, rounding=ROUND_CEILING))
    ready = approved_on + timedelta(days=item.lead_time_days) if item is not None else None
    return (labor.trade if labor is not None else DEFAULT_TRADE), hours, ready


def check_schedule(
    lines: Sequence[ScopeLine],
    *,
    start: date,
    settings: Settings,
    ref: Reference,
    skus: Mapping[str, str] | None = None,
    keep: Sequence[Task] = (),
    links: Sequence[tuple[str, str]] = (),
) -> None:
    """Raise ``ValueError`` now if ``lines`` could not be scheduled from ``start``. Writes nothing.

    Plans the tasks ``on_scope_approved`` or ``apply_change_request`` would add for ``lines``,
    together with the unfinished tasks in ``keep``, exactly as they would (TD-014: an impossible
    schedule used to raise only after the approval was written). ``skus`` overrides a line's item
    by line id, for swaps not yet applied.
    """
    items = _known_items(ref)
    planned = [ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready) for t in keep]
    for n, line in enumerate(lines):
        sku = (skus or {}).get(line.id) if line.id is not None else None
        item = items.get(sku) if sku else _line_item(line, items)
        trade, hours, ready = _task_plan(line, item, start, ref)
        planned.append(ScheduleTask(f"new-line-{n}", trade, hours, ready))
    if planned:
        try:
            build_schedule(
                planned,
                start,
                WorkCalendar(settings.workdays, settings.holidays),
                settings.hours_per_day,
                links,
            )
        except ScheduleLoop:
            # Names would be ids or placeholders here; the cause is what the person can act on.
            raise ValueError(
                "This change can't be scheduled: with the new work added, a task-order link on "
                "the progress page would make tasks wait for each other. Remove or change that "
                "link first."
            ) from None


def _schedule(
    tasks: Sequence[Task],
    start: date,
    settings: Settings,
    links: Sequence[tuple[str, str]] = (),
) -> date:
    """Plan ``tasks`` from ``start`` (remaining hours, materials dates), following the unit's
    ``links``. Returns the finish."""
    if not tasks:
        return start
    schedule = build_schedule(
        [ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready) for t in tasks],
        start,
        WorkCalendar(settings.workdays, settings.holidays),
        settings.hours_per_day,
        links,
    )
    for task in tasks:
        task.planned_start, task.planned_finish = schedule.tasks[task.id]
    return schedule.finish


def _draft_pos(
    s: Session, unit_id: str, lines: Sequence[ScopeLine], items: Mapping[str, InventoryItem]
) -> list[PurchaseOrder]:
    """One draft PO per supplier for the lines priced from inventory.

    The supplier comes from the item; the price is the approved line's own ``materials`` over its
    ``purchase_qty``, not the item's current ``unit_cost``, which may have changed since (TD-014).
    """
    by_supplier: dict[str, list[tuple[ScopeLine, InventoryItem]]] = {}
    for line in lines:
        if line.procurement_needed or line.primary_sku is None or line.purchase_qty is None:
            continue  # no approved item yet: nothing to order
        item = items.get(line.primary_sku)
        if item is None:
            line.flags = [*line.flags, FLAG_ITEM_MISSING]
            continue
        by_supplier.setdefault(item.supplier, []).append((line, item))
    pos = []
    for supplier in sorted(by_supplier):
        rows = [
            (line, item, line.purchase_qty, line.materials)
            for line, item in by_supplier[supplier]
            if line.purchase_qty is not None
        ]
        po = PurchaseOrder(
            unit_id=unit_id,
            supplier=supplier,
            status="draft",
            total=to_money(sum((amount for *_, amount in rows), Decimal("0"))),
        )
        s.add(po)
        s.flush()  # no ORM relationships: the PO row must exist before its lines reference it
        s.add_all(
            PoLine(
                po_id=po.id,
                scope_line_id=line.id,
                sku=item.sku,
                qty=qty,
                unit_cost=(amount / qty).quantize(_PRICE_STEP, rounding=ROUND_HALF_UP),
                amount=amount,
            )
            for line, item, qty, amount in rows
        )
        pos.append(po)
    return pos


# --- purchase orders ---------------------------------------------------------------------------


def sign_po(s: Session, po_id: str, *, pm_id: str, expected_delivery: date | None) -> PurchaseOrder:
    """The unit's PM signs a draft PO: it becomes ``issued``. Returns the PO.

    The first PO signed moves the unit from ``approved`` to ``in_progress``. An
    ``expected_delivery`` becomes the materials-ready date of that PO's unfinished tasks.
    Raises ``LookupError`` for an unknown PO, ``PermissionError`` unless ``pm_id`` is the unit's
    PM, and ``ValueError`` for a PO that is not a draft or a unit not approved or in progress.
    """
    po = _po(s, po_id)
    unit = _unit(s, po.unit_id)
    _require_unit_pm(s, unit, pm_id)
    if po.status != "draft":
        raise ValueError(f"PO {po_id!r} is {po.status}; only a draft PO can be signed")
    stage = Stage(unit.stage)
    if stage not in (Stage.APPROVED, Stage.IN_PROGRESS):
        raise ValueError(f"a PO cannot be signed while the unit is {stage.value}")
    if stage is Stage.APPROVED:
        apply_event(s, unit.id, Event.FIRST_PO_SIGNED, actor_id=pm_id)
    po.status = "issued"
    po.signed_by = pm_id
    po.signed_at = utcnow()
    if expected_delivery is not None:
        po.expected_delivery = expected_delivery
        _set_materials_ready(s, po, expected_delivery)
    s.flush()
    return po


def start_work(s: Session, unit_id: str, *, pm_id: str) -> Stage:
    """The unit's PM starts an approved unit that has no PO to sign. Returns the new stage.

    A scope with nothing to order (only procurement-needed lines, or none) drafts no PO, so
    ``sign_po`` can never move it on. This applies the same ``FIRST_PO_SIGNED`` event, with a
    note saying why. ``ValueError`` while the unit has any PO: signing that one starts the work.
    """
    unit = _unit(s, unit_id)
    _require_unit_pm(s, unit, pm_id)
    has_po = s.scalars(select(PurchaseOrder.id).where(PurchaseOrder.unit_id == unit_id)).first()
    if has_po is not None:
        raise ValueError("this unit has a PO; signing it starts the work")
    return apply_event(
        s, unit_id, Event.FIRST_PO_SIGNED, actor_id=pm_id, note="started with no PO to sign"
    )


def set_expected_delivery(s: Session, po_id: str, delivery: date) -> PurchaseOrder:
    """Record when an issued PO's materials arrive; its unfinished tasks wait until then."""
    po = _po(s, po_id)
    if po.status != "issued":
        raise ValueError(f"PO {po_id!r} is {po.status}; only an issued PO has a delivery date")
    po.expected_delivery = delivery
    _set_materials_ready(s, po, delivery)
    s.flush()
    return po


def _set_materials_ready(s: Session, po: PurchaseOrder, when: date) -> None:
    line_ids = set(s.scalars(select(PoLine.scope_line_id).where(PoLine.po_id == po.id)))
    if not line_ids:
        return
    for task in s.scalars(select(Task).where(Task.scope_line_id.in_(line_ids))):
        if task.status != "done":
            task.materials_ready = when


# --- costs and installed items -----------------------------------------------------------------


def record_cost(
    s: Session,
    scope_line_id: str,
    *,
    kind: str,
    amount: Decimal,
    invoice_ref: str | None,
    actor_id: str,
) -> CostEntry:
    """The unit's PM records an actual cost (materials or labor) against an approved line.

    ``amount`` must be greater than 0 and is stored to the cent. ``ValueError`` unless the unit
    is in progress or complete: a late invoice after QA or hand-off is refused (TD-014).
    """
    line = _scope_line(s, scope_line_id)
    unit = _unit(s, line.unit_id)
    _require_unit_pm(s, unit, actor_id)
    _require_costable(unit)
    _require_live_line(line)
    entry = CostEntry(
        scope_line_id=line.id,
        kind=_cost_kind(kind),
        amount=_money_amount(amount),
        invoice_ref=_invoice_ref(invoice_ref),
        entered_by=actor_id,
    )
    s.add(entry)
    s.flush()
    return entry


def record_invoice(
    s: Session,
    *,
    invoice_ref: str,
    total: Decimal,
    split: Mapping[str, Decimal],
    kind: str,
    actor_id: str,
) -> list[CostEntry]:
    """Record one invoice split across approved lines of one unit. Returns the entries.

    ``ValueError`` unless the split is in whole cents and sums exactly to ``total``, every line
    belongs to the same unit, and this invoice has not already been recorded for this kind of
    cost on that unit, and the unit is in progress or complete (TD-014). Nothing is written unless
    everything is valid.
    """
    ref_text = _invoice_ref(invoice_ref)
    if ref_text is None:
        raise ValueError("an invoice needs a reference")
    cost_kind = _cost_kind(kind)
    invoice_total = _money_amount(total, exact=True)
    if not split:
        raise ValueError("an invoice split needs at least one line")
    amounts = {line_id: _money_amount(amount, exact=True) for line_id, amount in split.items()}
    if sum(amounts.values(), Decimal("0")) != invoice_total:
        raise ValueError(f"the split does not sum to the invoice total {invoice_total}")
    lines = [_scope_line(s, line_id) for line_id in amounts]
    unit_ids = {line.unit_id for line in lines}
    if len(unit_ids) != 1:
        raise ValueError("every line of an invoice split must belong to the same unit")
    unit = _unit(s, lines[0].unit_id)
    _require_unit_pm(s, unit, actor_id)
    _require_costable(unit)
    for line in lines:
        _require_live_line(line)
    _require_new_invoice(s, unit.id, ref_text, cost_kind)

    entries = [
        CostEntry(
            scope_line_id=line.id,
            kind=cost_kind,
            amount=amounts[line.id],
            invoice_ref=ref_text,
            entered_by=actor_id,
        )
        for line in lines
    ]
    s.add_all(entries)
    s.flush()
    return entries


def record_commission_invoice(
    s: Session, commission_id: str, *, invoice_ref: str, total: Decimal, actor_id: str
) -> list[CostEntry]:
    """Record a vendor's invoice against its commission, split over the commission's lines.

    Labor, or materials on a supply-and-install line, as that cost is stored. The commission must
    be committed, or cancelled with something already invoiced. The usual rules apply: the unit's
    PM, a unit in progress or complete, and one reference per kind of cost per unit.
    """
    commission = s.get(Commission, commission_id) if isinstance(commission_id, str) else None
    if commission is None:
        raise LookupError(f"commission {commission_id!r} not found")
    unit = lock_unit(s, commission.unit_id)
    s.refresh(commission)  # as stored, now the unit is locked
    _require_unit_pm(s, unit, actor_id)
    _require_costable(unit)
    ref_text = _invoice_ref(invoice_ref)
    if ref_text is None:
        raise ValueError("an invoice needs a reference")
    amount = _money_amount(total, exact=True)
    late = commission.status == "cancelled" and invoiced(s, commission.id) > 0
    if commission.status != "committed" and not late:
        raise ValueError("This commission can't be invoiced")
    amounts = {
        line_id: part for line_id, part in invoice_split(s, commission, amount).items() if part > 0
    }
    kinds = {}
    for line_id in amounts:
        line = _scope_line(s, line_id)
        _require_live_line(line)
        kinds[line_id] = "materials" if line.supply_install else "labor"
    for kind in sorted(set(kinds.values())):
        _require_new_invoice(s, unit.id, ref_text, kind)

    entries = [
        CostEntry(
            scope_line_id=line_id,
            kind=kinds[line_id],
            amount=part,
            invoice_ref=ref_text,
            entered_by=actor_id,
            commission_id=commission.id,
        )
        for line_id, part in amounts.items()
    ]
    s.add_all(entries)
    s.flush()
    return entries


def set_installed_item(
    s: Session, scope_line_id: str, sku: str, *, actor_id: str, today: date, ref: Reference
) -> ScopeLine:
    """The unit's PM records the item actually installed on an approved line. Returns the line.

    The SKU must be an approved item, active on ``today``, in the line's substitution group;
    anything else ``ValueError("... needs a change request")``. ``PermissionError`` unless
    ``actor_id`` is the unit's PM. Each change is an ``installed_item_set`` activity row: QA
    trusts this record as the PM's swap, so it names who made it (ADV2-L4).
    """
    line = _scope_line(s, scope_line_id)
    unit = _unit(s, line.unit_id)
    _require_unit_pm(s, unit, actor_id)
    _require_live_line(line)
    stage = Stage(unit.stage)
    if stage not in (Stage.APPROVED, Stage.IN_PROGRESS):
        raise ValueError(f"the installed item cannot change while the unit is {stage.value}")
    allowed = (
        {i.sku for i in ref.catalog.search(today, substitution_group=line.substitution_group)}
        if line.substitution_group
        else set()
    )
    if sku not in allowed:
        raise ValueError(
            f"{sku!r} is not an approved item in this line's group; it needs a change request"
        )
    previous = line.installed_sku
    line.installed_sku = sku
    s.flush()
    log_activity(
        s,
        unit.id,
        actor_id=actor_id,
        action="installed_item_set",
        detail={"scope_line_id": line.id, "sku": sku, "previous_sku": previous},
    )
    return line


def link_procurement_line(
    s: Session,
    scope_line_id: str,
    sku: str,
    *,
    actor_id: str,
    today: date,
    ref: Reference,
    settings: Settings,
) -> ScopeLine:
    """The unit's PM links a procurement-needed line to an inventory item. Returns the line.

    For when an admin adds the item the line was waiting for (TD-013). ``sku`` must be active on
    ``today``. The line becomes priced from inventory: ``primary_sku``, its group, purchase
    quantity, materials and total come from ``line_cost``. The PM's estimate is kept, and the
    ``estimate_changed`` flag is set when the new materials differ from it (the activity row
    holds the difference).

    - On a ``planned`` unit the line must be proposed; it is only repriced, at the company
      labor rate in force now unless someone typed the line's own.
    - On an ``approved`` or ``in_progress`` unit the line must be approved. It also gets a draft
      PO, and its unfinished tasks wait for the item's lead time from ``today``. The planned dates
      are not re-scheduled; the daily run's projection shows the effect. A price rise that would
      need the asset manager under the change-request rule (the live lines' new total against
      baseline v1) is refused, so a low estimate can't bypass the approval. Any other price
      change writes a new baseline version (same dates, the live lines' total), so a later
      change request counts it.
    - Any other stage: ``ValueError`` (an awaiting scope must not change under the approver).

    The item must be measured in the line's unit, and the new total must fit the database.
    On an approved or in-progress unit the line keeps its approved labor: only the materials are
    repriced from the item. ``PermissionError`` unless ``actor_id`` is the unit's PM. The line row
    is locked first, so two concurrent links can't both draft a PO.
    """
    line = _scope_line(s, scope_line_id)
    s.flush()  # the locked re-read below would overwrite unflushed changes to this line
    s.scalars(
        select(ScopeLine)
        .where(ScopeLine.id == line.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    unit = _unit(s, line.unit_id)
    _require_unit_pm(s, unit, actor_id)
    stage = Stage(unit.stage)
    if stage is Stage.PLANNED:
        if line.status != "proposed" or line.is_change_request:
            raise ValueError(f"scope line {line.id!r} is not a proposed line")
    elif stage in (Stage.APPROVED, Stage.IN_PROGRESS):
        if line.status != "approved" or not line.included:
            raise ValueError(f"scope line {line.id!r} is not an approved line")
    else:
        raise ValueError(f"a line cannot be linked while the unit is {stage.value}")
    if not line.procurement_needed:
        raise ValueError(f"scope line {line.id!r} is not a procurement-needed line")
    item = {i.sku: i for i in ref.catalog.active(today)}.get(sku) if isinstance(sku, str) else None
    if item is None:
        raise ValueError(f"{sku!r} is not an active approved item")
    if norm_unit(item.coverage_unit) != line.qty_unit:
        raise ValueError(
            f"{sku!r} covers {norm_unit(item.coverage_unit)}, but the line's unit is "
            f"{line.qty_unit}"
        )
    labor = ref.labor.get(line.task_code) if line.task_code else None
    rate = effective_labor_rate(line, ref)
    if stage is Stage.PLANNED and labor is not None and not line.labor_rate_overridden:
        rate = labor.rate  # nothing is approved yet: a rate nobody typed is the one in force
    cost = line_cost_at_rate(line.measured_qty, item, rate)
    if stage in (Stage.APPROVED, Stage.IN_PROGRESS):
        # Only materials change. The approved labor is what the scope was approved at: a labor
        # upload since then (or a dropped task code) must not move an approved price (TD-014).
        cost = LineCost(
            cost.purchase_qty, cost.materials, line.labor, to_money(cost.materials + line.labor)
        )
    if cost.total > MAX_SCOPE_TOTAL:
        raise ValueError(f"line total {cost.total} is too large to store")
    if stage in (Stage.APPROVED, Stage.IN_PROGRESS) and cost.total > line.total:
        _require_within_change_limit(s, unit.id, line, cost.total, settings)
    estimate = line.pm_estimate
    difference = to_money(cost.materials - estimate) if estimate is not None else None
    old_total, old_labor, old_rate = line.total, line.labor, line.labor_rate

    # Everything is valid: write.
    if stage is Stage.PLANNED:
        line.edited_by, line.edited_at = actor_id, utcnow()  # a Planner re-run keeps the link
        line.labor_rate = rate
    line.primary_sku = item.sku
    line.substitution_group = item.substitution_group
    line.fallback_skus = []
    line.fallback_shortfall = 0
    line.procurement_needed = False
    line.purchase_qty = cost.purchase_qty
    line.materials, line.labor, line.total = cost.materials, cost.labor, cost.total
    flags = with_flag(line.flags, FLAG_UNIT_MISMATCH, unit_mismatch(line.qty_unit, item, labor))
    line.flags = with_flag(flags, FLAG_ESTIMATE_CHANGED, bool(difference))
    s.flush()
    if stage in (Stage.APPROVED, Stage.IN_PROGRESS):
        if cost.total != old_total:
            _rebaseline_to_live_total(s, unit.id)
        _draft_pos(s, unit.id, [line], {item.sku: item})
        ready = today + timedelta(days=item.lead_time_days)
        for task in s.scalars(select(Task).where(Task.scope_line_id == line.id)):
            if task.status != "done":
                task.materials_ready = ready
    log_activity(
        s,
        unit.id,
        actor_id=actor_id,
        action="procurement_line_linked",
        detail={
            "scope_line_id": line.id,
            "sku": item.sku,
            "pm_estimate": estimate,
            "materials": cost.materials,
            "difference": difference,
            # [old, new]: before approval, linking can also move the labor to today's rate.
            "labor_rate": [old_rate, line.labor_rate],
            "labor": [old_labor, cost.labor],
            "total": [old_total, cost.total],
        },
    )
    return line


# --- task progress -----------------------------------------------------------------------------


def set_task_status(
    s: Session,
    task_id: str,
    status: str,
    *,
    actor_id: str,
    today: date,
    remaining_hours: Decimal | None = None,
) -> Task:
    """The unit's PM updates a task while the unit is in progress. Returns the task.

    ``blocked`` starts a blocking episode (``blocked_since``) unless one is open; any other
    status ends it. ``done`` sets ``done_on`` and zero remaining hours, and marks the line
    ``done`` once all its tasks are done; reopening a task reopens its line.
    ``PermissionError`` unless ``actor_id`` is the unit's PM; each update is a
    ``task_status_set`` activity row (ADV2-L4). Remaining hours over ``MAX_REMAINING_HOURS`` are
    refused, not clamped (TD-014).
    """
    task = s.get(Task, task_id) if isinstance(task_id, str) else None
    if task is None:
        raise LookupError(f"task {task_id!r} not found")
    unit = _unit(s, task.unit_id)
    _require_unit_pm(s, unit, actor_id)
    if status not in TASK_STATUSES:
        raise ValueError(f"unknown task status {status!r}")
    if Stage(unit.stage) is not Stage.IN_PROGRESS:
        raise ValueError("tasks can only be updated while the unit is in progress")
    remaining = None
    if remaining_hours is not None:
        if (
            not isinstance(remaining_hours, Decimal)
            or not remaining_hours.is_finite()
            or remaining_hours < 0
        ):
            raise ValueError("remaining hours must be a finite, non-negative Decimal")
        if remaining_hours > MAX_REMAINING_HOURS:
            raise ValueError(f"remaining hours cannot be more than {MAX_REMAINING_HOURS}")
        remaining = remaining_hours.quantize(_HOURS_STEP, rounding=ROUND_HALF_UP)
    previous = task.status

    if status == "blocked":
        if task.blocked_since is None:
            task.blocked_since = today
    else:
        task.blocked_since = None
    if status == "done":
        task.done_on = today
        task.remaining_hours = Decimal("0")
    else:
        if remaining is not None:
            task.remaining_hours = remaining
        elif task.status == "done":
            task.remaining_hours = task.hours  # reopened with no estimate: the full task again
        task.done_on = None
    task.status = status
    s.flush()

    line = _scope_line(s, task.scope_line_id)
    siblings = s.scalars(select(Task.status).where(Task.scope_line_id == line.id)).all()
    if all(st == "done" for st in siblings):
        line.status = "done"
    elif line.status == "done":
        line.status = "approved"
    s.flush()
    log_activity(
        s,
        unit.id,
        actor_id=actor_id,
        action="task_status_set",
        detail={
            "task_id": task.id,
            "status": status,
            "previous_status": previous,
            "remaining_hours": task.remaining_hours,
        },
    )
    return task


# --- change requests ---------------------------------------------------------------------------


def submit_change_request(
    s: Session,
    unit_id: str,
    lines: Sequence[ChangeLine],
    *,
    actor_id: str,
    settings: Settings,
    ref: Reference,
    today: date,
) -> Approval:
    """The unit's PM adds scope while the unit is in progress. Returns the approval.

    The lines are priced like the Planner's (catalog pick, flags, ``price_line``). The change
    needs the asset manager when the new total is over the approval threshold or the unit's
    budget, or the cumulative increase over baseline v1 is more than ``change_request_pct``;
    otherwise it is ``auto`` and
    applied at once (a new baseline from ``today``). Only one change request may wait for the
    asset manager at a time.
    """
    unit = _unit(s, unit_id)
    _require_unit_pm(s, unit, actor_id)
    if Stage(unit.stage) is not Stage.IN_PROGRESS:
        raise ValueError("change requests are only for a unit in progress")
    if not lines:
        raise ValueError("a change request needs at least one line")
    waiting = s.scalars(
        select(Approval.id).where(
            Approval.unit_id == unit_id,
            Approval.kind == "change_request",
            Approval.decision == "pending",
        )
    ).first()
    if waiting is not None:
        raise ValueError("a change request is already waiting for the asset manager")
    baselines = _baselines(s, unit_id)
    if not baselines:
        raise ValueError(f"unit {unit_id!r} has no baseline to change")
    issues = {
        i.id: i
        for i in s.scalars(select(Issue).where(Issue.unit_id == unit_id, Issue.removed.is_(False)))
    }
    priced = [
        _change_line(unit_id, cl, issues, settings=settings, ref=ref, today=today) for cl in lines
    ]
    added = sum((line.total for line in priced), Decimal("0"))
    original = baselines[0].approved_budget
    new_total = to_money(baselines[-1].approved_budget + added)
    if new_total > MAX_SCOPE_TOTAL:
        raise ValueError(f"new total {new_total} is too large to store")
    needs_am = _change_needs_am(unit, original, new_total, settings)
    check_schedule(
        priced,
        start=today,
        settings=settings,
        ref=ref,
        keep=_unfinished_tasks(s, unit_id),
        links=unit_links(s, unit_id),
    )

    approval = Approval(
        id=new_id(),
        unit_id=unit_id,
        kind="change_request",
        total=new_total,
        original_total=original,
        budget=unit.budget,
        requested_by=actor_id,
        decision="pending" if needs_am else "auto",
        decided_by=None if needs_am else actor_id,
        decided_at=None if needs_am else utcnow(),
    )
    s.add(approval)
    s.flush()  # no ORM relationships: the approval row must exist before its lines reference it
    for line in priced:
        line.approval_id = approval.id
    s.add_all(priced)
    s.flush()
    if not needs_am:
        apply_change_request(s, approval.id, approved_on=today, settings=settings, ref=ref)
    return approval


def decide_change_request(
    s: Session,
    approval_id: str,
    *,
    approver_id: str,
    approve: bool,
    note: str | None,
    today: date,
    settings: Settings,
    ref: Reference,
) -> Baseline | None:
    """The asset manager decides a pending change request. Returns the new baseline, if approved.

    Same rules as the scope decision: an active asset manager who did not request it
    (``PermissionError``). A rejected change's lines are excluded and never applied.
    """
    approver = s.get(User, approver_id) if isinstance(approver_id, str) else None
    if not _has_role(approver, AM_ROLE):
        raise PermissionError("only an active asset manager can decide a change request")
    approval = _change_approval(s, approval_id)
    if approval.decision != "pending":
        raise ValueError(f"change request {approval_id!r} is already {approval.decision}")
    if approval.requested_by == approver_id:
        raise PermissionError("an asset manager cannot decide their own change request")
    if approve:
        # Validate, the schedule included, before the decision is written.
        lines, _ = _require_applicable(s, approval)
        check_schedule(
            lines,
            start=today,
            settings=settings,
            ref=ref,
            keep=_unfinished_tasks(s, approval.unit_id),
            links=unit_links(s, approval.unit_id),
        )
    approval.decision = "approved" if approve else "rejected"
    approval.decided_by = approver_id
    approval.decided_at = utcnow()
    approval.note = note
    s.flush()
    if approve:
        return apply_change_request(s, approval.id, approved_on=today, settings=settings, ref=ref)
    for line in _change_lines(s, approval.id):
        line.included = False
    s.flush()
    return None


def apply_change_request(
    s: Session, approval_id: str, *, approved_on: date, settings: Settings, ref: Reference
) -> Baseline:
    """Add an approved change's tasks, re-schedule the remaining work and re-baseline.

    The new baseline keeps v1's start date; its budget is the latest baseline's plus the
    change's line totals. Earlier baselines are kept. New items get draft POs.
    """
    approval = _change_approval(s, approval_id)
    if approval.decision not in _APPROVED_DECISIONS:
        raise ValueError(f"change request {approval_id!r} is not approved")
    lines, baselines = _require_applicable(s, approval)

    items = _known_items(ref)
    _add_line_tasks(s, approval.unit_id, lines, items, approved_on=approved_on, ref=ref)
    s.flush()
    finish = _schedule(
        _unfinished_tasks(s, approval.unit_id),
        approved_on,
        settings,
        unit_links(s, approval.unit_id),
    )
    latest = baselines[-1]
    baseline = Baseline(
        unit_id=approval.unit_id,
        version=latest.version + 1,
        start_on=baselines[0].start_on,
        planned_finish=finish,
        approved_budget=to_money(
            latest.approved_budget + sum((line.total for line in lines), Decimal("0"))
        ),
    )
    s.add(baseline)
    _draft_pos(s, approval.unit_id, lines, items)
    s.flush()
    return baseline


def _require_applicable(s: Session, approval: Approval) -> tuple[list[ScopeLine], list[Baseline]]:
    """The change's unapplied lines and the unit's baselines, or ``ValueError``."""
    lines = _ordered(line for line in _change_lines(s, approval.id) if line.included)
    if not lines or any(line.status != "proposed" for line in lines):
        raise ValueError(f"change request {approval.id!r} is already applied")
    if Stage(_unit(s, approval.unit_id).stage) is not Stage.IN_PROGRESS:
        raise ValueError("a change request can only be applied to a unit in progress")
    baselines = _baselines(s, approval.unit_id)
    if not baselines:
        raise ValueError(f"unit {approval.unit_id!r} has no baseline to change")
    return lines, baselines


def _change_line(
    unit_id: str,
    cl: ChangeLine,
    issues: Mapping[str, Issue],
    *,
    settings: Settings,
    ref: Reference,
    today: date,
) -> ScopeLine:
    """Price one change line the way the Planner's reconciliation prices a model line."""
    issue = None
    if cl.issue_id is not None:
        issue = issues.get(cl.issue_id) if isinstance(cl.issue_id, str) else None
        if issue is None:
            raise ValueError(f"issue {cl.issue_id!r} is not an open issue of this unit")
    room: str | None = issue_room(issue) if issue is not None else None
    if issue is None:
        room = normalize_room(cl.room) if isinstance(cl.room, str) else None
        if room is None:
            raise ValueError("a change line with no issue needs a room")
    description = clean_text(cl.description or "")[:DESCRIPTION_MAX]
    if not description:
        raise ValueError("a change line needs a description")
    if not isinstance(cl.measured_qty, Decimal) or not cl.measured_qty.is_finite():
        raise ValueError("measured quantity must be a finite Decimal")
    qty = cl.measured_qty.quantize(_HOURS_STEP, rounding=ROUND_HALF_UP)
    tier = Tier(cl.tier)
    if issue is not None:
        tier = apply_floor(tier, issue.severity, ref.tier_rules)

    groups = {name.casefold(): name for name in ref.catalog.groups(today)}
    group = groups.get(cl.substitution_group.strip().casefold()) if cl.substitution_group else None
    if cl.supply_install:
        group = None  # the contractor brings the item
    pick = ref.catalog.pick(group, settings.preferred_grade, today) if group else None
    codes = {code.casefold(): code for code in ref.labor}
    task_code = codes.get(cl.task_code.strip().casefold()) if cl.task_code else None
    labor = ref.labor[task_code] if task_code else None
    qty_unit = norm_unit(cl.qty_unit or "")

    rate: Decimal | None = None
    si_price: Decimal | None = None
    if cl.supply_install:
        if cl.si_price is None:
            raise MissingPrice("a supply and install change line needs a price")
        si_price = price_cost(cl.si_price).total
    else:
        if pick is None and cl.estimate is None:
            raise MissingEstimate("a change line with no approved item needs a cost estimate")
        if pick is not None and cl.estimate is not None:
            raise ValueError("an estimate is only for a line with no approved item")
        if cl.labor_rate is not None:
            if not (cl.labor_rate.is_finite() and 0 <= cl.labor_rate <= MAX_ESTIMATE):
                raise ValueError(f"the labor rate must be from 0 to {MAX_ESTIMATE}")
            rate = cl.labor_rate.quantize(_HOURS_STEP, rounding=ROUND_HALF_UP)
        elif labor is not None:
            rate = labor.rate
        else:
            raise MissingLaborRate("a change line needs a labor rate (0 is fine)")

    flags: list[str] = []
    if not cl.supply_install and unit_mismatch(qty_unit, pick.primary if pick else None, labor):
        flags.append(FLAG_UNIT_MISMATCH)
    if pick is not None and pick.fallback_shortfall > 0:
        flags.append(FLAG_FALLBACK_SHORTFALL)

    line = ScopeLine(
        unit_id=unit_id,
        issue_id=issue.id if issue is not None else None,
        room=room,
        tier=tier.value,
        description=description,
        task_code=task_code,
        substitution_group=group if pick is not None else None,
        primary_sku=pick.primary.sku if pick else None,
        fallback_skus=[item.sku for item in pick.fallbacks] if pick else [],
        fallback_shortfall=pick.fallback_shortfall if pick else 0,
        measured_qty=qty,
        qty_unit=qty_unit or "unknown",
        supply_install=cl.supply_install,
        si_price=si_price,
        labor_rate=rate,
        labor_rate_overridden=cl.labor_rate is not None
        and not cl.supply_install
        and (labor is None or rate != labor.rate),
        procurement_needed=pick is None and not cl.supply_install,
        procurement_note=None,
        flags=flags,
        included=True,
        is_change_request=True,
        status="proposed",
    )
    if line.procurement_needed and cl.estimate is not None:
        line.pm_estimate = cl.estimate  # price_line reads it; stored as cents below
    cost = price_line(line, item=pick.primary if pick else None, ref=ref)
    if cost.labor > MAX_ESTIMATE or cost.total > MAX_ESTIMATE:
        raise ValueError(f"one line cannot cost more than {MAX_ESTIMATE}")
    line.purchase_qty = cost.purchase_qty
    line.materials, line.labor, line.total = cost.materials, cost.labor, cost.total
    if line.procurement_needed:
        line.pm_estimate = cost.materials
    return line


# --- hand-off to QA ----------------------------------------------------------------------------


def mark_work_complete(s: Session, unit_id: str, *, pm_id: str, today: date) -> Stage:
    """The unit's PM marks the work complete; QA is queued. Returns the new stage.

    The unit needs a ready-to-lease date, and every room with approved scope needs an ``after``
    photo or video; otherwise ``GuardFailed`` says what is missing. Both the line's own room (it
    follows its issue's unless someone moved it) and the issue's room need one, as QA judges each
    there (TD-014); rooms are compared on intake's room list.
    ``ValueError`` while a change request or a vendor quote waits for the asset manager: decide it
    first.
    """
    unit = lock_unit(s, unit_id)  # the date and stage can't change under this request
    _require_unit_pm(s, unit, pm_id)
    waiting = s.scalars(
        select(Approval.id).where(
            Approval.unit_id == unit_id,
            Approval.kind == "change_request",
            Approval.decision == "pending",
        )
    ).first()
    if waiting is not None:
        raise ValueError("a change request is waiting for the asset manager; decide it first")
    quote = s.scalars(
        select(Approval.id).where(
            Approval.unit_id == unit_id,
            Approval.kind == COMMISSION_KIND,
            Approval.decision == "pending",
        )
    ).first()
    if quote is not None:
        raise ValueError("a vendor quote is waiting for the asset manager; decide it first")
    live = s.scalars(
        select(ScopeLine).where(
            ScopeLine.unit_id == unit_id,
            ScopeLine.included.is_(True),
            ScopeLine.status.in_(_LIVE_LINE),
        )
    ).all()
    issue_ids = {line.issue_id for line in live if line.issue_id is not None}
    # A change line stored before migration 0003 has no room: it needs an "Other" after photo.
    rooms = {line.room or "Other" for line in live if line.room or line.issue_id is None}
    if issue_ids:
        rooms |= set(s.scalars(select(Issue.room).where(Issue.id.in_(issue_ids))))
    covered = {
        _room_key(room)
        for room in s.scalars(
            select(Media.room).where(Media.unit_id == unit_id, Media.phase == "after")
        )
        if room is not None
    }
    missing = frozenset(
        normalize_room(room) or "Other" for room in rooms if _room_key(room) not in covered
    )
    stage = apply_event(
        s,
        unit_id,
        Event.WORK_COMPLETED,
        actor_id=pm_id,
        ctx=TransitionContext(
            rooms_missing_after_media=missing, ready_by_set=unit.ready_by is not None
        ),
    )
    unit.completed_on = today
    enqueue(s, QA_JOB_KIND, unit_id=unit_id)
    s.flush()
    return stage


# --- helpers -----------------------------------------------------------------------------------


def _unit(s: Session, unit_id: str) -> Unit:
    unit = s.get(Unit, unit_id) if isinstance(unit_id, str) else None
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    return unit


def _po(s: Session, po_id: str) -> PurchaseOrder:
    po = s.get(PurchaseOrder, po_id) if isinstance(po_id, str) else None
    if po is None:
        raise LookupError(f"PO {po_id!r} not found")
    return po


def _scope_line(s: Session, line_id: str) -> ScopeLine:
    line = s.get(ScopeLine, line_id) if isinstance(line_id, str) else None
    if line is None:
        raise LookupError(f"scope line {line_id!r} not found")
    return line


def _change_approval(s: Session, approval_id: str) -> Approval:
    approval = s.get(Approval, approval_id) if isinstance(approval_id, str) else None
    if approval is None or approval.kind != "change_request":
        raise LookupError(f"change request {approval_id!r} not found")
    return approval


def _change_lines(s: Session, approval_id: str) -> list[ScopeLine]:
    return list(
        s.scalars(
            select(ScopeLine).where(
                ScopeLine.approval_id == approval_id, ScopeLine.is_change_request.is_(True)
            )
        )
    )


def _baselines(s: Session, unit_id: str) -> list[Baseline]:
    rows = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id))
    return sorted(rows, key=lambda b: b.version)


def _ordered(lines: Iterable[ScopeLine]) -> list[ScopeLine]:
    return sorted(lines, key=lambda line: (line.created_at, line.id))


def _has_role(user: User | None, role: str) -> bool:
    return user is not None and user.active and isinstance(user.roles, list) and role in user.roles


def _require_unit_pm(s: Session, unit: Unit, user_id: str) -> None:
    """The unit's own PM, active and still a PM (as at scope submission)."""
    user = s.get(User, user_id) if isinstance(user_id, str) else None
    if not _has_role(user, PM_ROLE) or unit.pm_user_id != user_id:
        raise PermissionError("only the unit's PM can do this")


def _change_needs_am(unit: Unit, original: Decimal, new_total: Decimal, settings: Settings) -> bool:
    """Whether raising the unit's scope to ``new_total`` needs the asset manager: over the
    company limit or growth rule, or over the unit's own budget."""
    if over_budget(new_total, unit.budget) is not None:
        return True
    return change_request_needs_asset_manager(
        original, new_total, settings.approval_threshold, settings.change_request_pct
    )


def _require_within_change_limit(
    s: Session, unit_id: str, line: ScopeLine, new_line_total: Decimal, settings: Settings
) -> None:
    """``ValueError`` if raising ``line`` to ``new_line_total`` would need the asset manager."""
    baselines = _baselines(s, unit_id)
    if not baselines:
        raise ValueError(f"unit {unit_id!r} has no baseline to change")
    current = sum((ln.total for ln in _live_lines(s, unit_id) if ln.id != line.id), Decimal("0"))
    new_total = to_money(current + new_line_total)
    original = baselines[0].approved_budget
    if _change_needs_am(_unit(s, unit_id), original, new_total, settings):
        raise ValueError(
            f"linking this item raises the scope to {new_total}, which needs the asset "
            "manager's approval; linking cannot ask for it yet"
        )


def _rebaseline_to_live_total(s: Session, unit_id: str) -> Baseline:
    """A new baseline version: the latest one's dates; as its budget, the live lines' total plus
    what the asset manager has approved for vendors above the plan."""
    baselines = _baselines(s, unit_id)
    latest = baselines[-1]
    baseline = Baseline(
        unit_id=unit_id,
        version=latest.version + 1,
        start_on=baselines[0].start_on,
        planned_finish=latest.planned_finish,
        approved_budget=to_money(
            sum((ln.total for ln in _live_lines(s, unit_id)), Decimal("0"))
            + budget_raises(s, unit_id)
        ),
    )
    s.add(baseline)
    s.flush()
    return baseline


def _live_lines(s: Session, unit_id: str) -> list[ScopeLine]:
    return list(
        s.scalars(
            select(ScopeLine).where(
                ScopeLine.unit_id == unit_id,
                ScopeLine.included.is_(True),
                ScopeLine.status.in_(_LIVE_LINE),
            )
        )
    )


def _require_costable(unit: Unit) -> None:
    stage = Stage(unit.stage)
    if stage not in _COSTABLE_STAGES:
        raise ValueError(f"costs cannot be recorded while the unit is {stage.value}")


def _unfinished_tasks(s: Session, unit_id: str) -> list[Task]:
    tasks = s.scalars(select(Task).where(Task.unit_id == unit_id, Task.status != "done"))
    return sorted(tasks, key=lambda t: t.id)


def _require_live_line(line: ScopeLine) -> None:
    if line.status not in _LIVE_LINE or not line.included:
        raise ValueError(f"scope line {line.id!r} is not an approved line")


def _known_items(ref: Reference) -> dict[str, InventoryItem]:
    """Every approved item by SKU, including ones whose approval has since lapsed.

    An approved scope keeps the item it was priced with, so POs and lead times use it even when
    the approval runs out between submission and the asset manager's decision.
    ``active(date.min)`` is the catalog's public way to ask for that.
    """
    return {item.sku: item for item in ref.catalog.active(date.min)}


def _line_item(line: ScopeLine, items: Mapping[str, InventoryItem]) -> InventoryItem | None:
    sku = line.installed_sku or line.primary_sku
    return items.get(sku) if sku else None


def _cost_kind(kind: str) -> str:
    if kind not in COST_KINDS:
        raise ValueError(f"cost kind must be one of {', '.join(sorted(COST_KINDS))}")
    return kind


def _money_amount(amount: Decimal, *, exact: bool = False) -> Decimal:
    """A positive amount in cents. ``exact`` refuses fractions of a cent instead of rounding."""
    if not isinstance(amount, Decimal) or not amount.is_finite():
        raise ValueError("amount must be a finite Decimal")
    money = to_money(amount)
    if exact and money != amount:
        raise ValueError(f"amount {amount} must be in whole cents")
    if money <= 0:
        raise ValueError("amount must be greater than 0")
    if money > MAX_SCOPE_TOTAL:
        raise ValueError(f"amount {money} is too large to store")
    return money


def _require_new_invoice(s: Session, unit_id: str, ref_text: str, kind: str) -> None:
    already = s.scalars(
        select(CostEntry.id)
        .join(ScopeLine, ScopeLine.id == CostEntry.scope_line_id)
        .where(
            ScopeLine.unit_id == unit_id,
            CostEntry.invoice_ref == ref_text,
            CostEntry.kind == kind,
        )
        .limit(1)
    ).first()
    if already is not None:
        raise ValueError(f"invoice {ref_text!r} is already recorded for {kind}")


def _invoice_ref(text: str | None) -> str | None:
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError("invoice reference must be text")
    cleaned = clean_text(text)
    if len(cleaned) > INVOICE_REF_MAX:
        raise ValueError(f"invoice reference is longer than {INVOICE_REF_MAX} characters")
    return cleaned or None


def _room_key(room: str) -> str:
    """Rooms match on intake's room list: a stored ``living room`` is the media's ``Living``."""
    return (normalize_room(room) or "Other").casefold()
