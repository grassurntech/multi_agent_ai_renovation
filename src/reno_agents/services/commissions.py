"""Commissions: one vendor, some of a unit's tasks and the vendor's quote (delivery and
oversight §6).

A quote at or under what is left of the plan for those tasks is committed at once. Over it, an
asset manager decides, and approving raises the approved budget by the overage. The raise lasts
as long as the commitment: a lower quote or a cancelled commission takes it back out, except what
has already been spent above plan (``budget_raise`` is what each row still adds). A new quote or
task list is a new row; the one it replaces stays committed until the new one is. Every figure is
worked out here, never taken from a caller. These functions flush but never commit.
"""

from collections.abc import Iterable, Sequence
from datetime import date
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import MAX_ESTIMATE
from reno_agents.calc.money import CENT, to_money
from reno_agents.db.base import new_id, utcnow
from reno_agents.db.models import (
    Approval,
    Baseline,
    Commission,
    CommissionTask,
    CostEntry,
    ScopeLine,
    Task,
    Unit,
    User,
    Vendor,
)
from reno_agents.domain.enums import Stage
from reno_agents.services.access import ASSET_MANAGER, holds, is_pm
from reno_agents.services.activity import log_activity
from reno_agents.services.planning import lock_unit

APPROVAL_KIND = "commission"
MAX_TASKS_PER_COMMISSION = 100
OPEN = ("pending", "committed")
# No longer anyone's job: what was invoiced against these is money already spent.
RELEASED = ("cancelled", "superseded")

CREATED = "commission_created"
REVISED = "commission_revised"
CANCELLED = "commission_cancelled"
DECIDED = "commission_decided"

_STAGES = (Stage.APPROVED, Stage.IN_PROGRESS)
_ZERO = to_money(Decimal("0"))


class TaskTaken(ValueError):
    """A task already has a vendor (the web answers 409)."""


class QuoteChanged(ValueError):
    """What approving would do to the budget is not what the approver was shown (409)."""


# --- what the plan left for a task ---------------------------------------------------------------


def task_plan_cost(s: Session, task: Task) -> Decimal:
    """What is left of the plan for the vendor's part of ``task``: the line's labor, or its whole
    price for supply and install, less what earlier vendors invoiced on it. Rework was never in
    the plan."""
    return _task_plan_cost(s, task, ignoring=None)


def plan_cost(s: Session, task_ids: Sequence[str]) -> Decimal:
    tasks = (s.get_one(Task, task_id) for task_id in task_ids)
    return to_money(sum((task_plan_cost(s, task) for task in tasks), _ZERO))


def _task_plan_cost(s: Session, task: Task, *, ignoring: str | None) -> Decimal:
    if task.rework:
        return _ZERO
    line = s.get_one(ScopeLine, task.scope_line_id)
    planned = line.materials if line.supply_install else line.labor
    spent = s.execute(
        select(CostEntry.amount, CostEntry.commission_id)
        .join(Commission, Commission.id == CostEntry.commission_id)
        .where(CostEntry.scope_line_id == line.id, Commission.status.in_(RELEASED))
    )
    # Summed in Python: SQLite stores Decimal columns as text (TD-008).
    left = planned - sum((amount for amount, by in spent if by != ignoring), _ZERO)
    return to_money(max(left, _ZERO))


# --- giving work, changing it, deciding it -------------------------------------------------------


def commission_tasks(
    s: Session,
    unit_id: str,
    *,
    vendor_id: str,
    task_ids: Sequence[str],
    quote: Decimal,
    actor_id: str,
    today: date,
) -> Commission:
    """The unit's PM gives ``task_ids`` to a vendor at ``quote``.

    ``TaskTaken`` if a task is already in an open commission; ``LookupError`` for another unit's
    task or an unknown vendor.
    """
    unit = _editable_unit(s, unit_id, actor_id)
    vendor = _active_vendor(s, vendor_id)
    amount = _quote(quote)
    tasks = _unit_tasks(s, unit, task_ids)
    _require_free(s, tasks, excluding=set())
    _require_not_done(tasks)
    new = _create(s, unit, vendor, tasks, amount, actor_id=actor_id, base=None)
    _log(s, new, CREATED, actor_id, old_quote=None)
    return new


def revise_commission(
    s: Session,
    commission_id: str,
    *,
    task_ids: Sequence[str],
    quote: Decimal,
    actor_id: str,
    today: date,
) -> Commission:
    """A new quote or task list from the same vendor, checked like a new one.

    A committed version stays committed until the new one is; a quote still waiting for the
    asset manager is withdrawn.
    """
    target, unit = _open_for_change(s, commission_id, actor_id)
    if target.status == "committed":
        if _waiting_change(s, target.id) is not None:
            raise ValueError("A change to this commission is waiting for the asset manager")
        base: Commission | None = target
    else:
        base = _replaced(s, target)
    vendor = _active_vendor(s, target.vendor_id)
    amount = _quote(quote)
    tasks = _unit_tasks(s, unit, task_ids)
    mine = [c for c in (target, base) if c is not None]
    already = {task.id for c in mine for task in tasks_of(s, c.id)}
    _require_not_done([t for t in tasks if t.id not in already])
    _require_free(s, tasks, excluding={c.id for c in mine})
    old_quote = target.quote
    if target.status == "pending":
        _withdraw(s, target)
    new = _create(s, unit, vendor, tasks, amount, actor_id=actor_id, base=base)
    _log(s, new, REVISED, actor_id, old_quote=old_quote)
    return new


def cancel_commission(s: Session, commission_id: str, *, actor_id: str) -> Commission:
    """Release a commission's tasks. What was invoiced against it stays.

    A change to it still waiting for the asset manager is withdrawn with it.
    """
    target, _ = _open_for_change(s, commission_id, actor_id)
    old_quote = target.quote
    if target.status == "pending":
        _withdraw(s, target)
    else:
        waiting = _waiting_change(s, target.id)
        if waiting is not None:
            _withdraw(s, waiting)
        kept = _kept_raise(s, target, tasks_of(s, target.id))
        change = kept - target.budget_raise
        target.status, target.budget_raise = "cancelled", kept
        target.invoiced_at_cancel = invoiced(s, target.id)
        s.flush()
        if change:
            _rebudget(s, target.unit_id, change)
    s.flush()
    _log(s, target, CANCELLED, actor_id, old_quote=old_quote)
    return target


def decide_commission(
    s: Session,
    approval_id: str,
    *,
    approver_id: str,
    approve: bool,
    note: str | None,
    today: date,
    seen: Decimal | None = None,
) -> Baseline | None:
    """The asset manager decides a quote over plan. Returns the new baseline, if approved.

    Approving commits it and moves the approved budget by ``budget_change``, with the same dates.
    ``PermissionError`` unless an active asset manager who didn't ask for it; ``ValueError`` for
    approving work to a vendor deactivated while the quote waited. ``seen`` is the budget change
    the approver was shown: ``QuoteChanged`` if approving would now do something else, because
    an invoice was recorded on the version it replaces in the meantime.
    """
    approver = s.get(User, approver_id) if isinstance(approver_id, str) else None
    if not holds(approver, ASSET_MANAGER):
        raise PermissionError("only an active asset manager can decide a vendor quote")
    approval = s.get(Approval, approval_id) if isinstance(approval_id, str) else None
    if approval is None or approval.kind != APPROVAL_KIND:
        raise LookupError(f"vendor quote {approval_id!r} not found")
    lock_unit(s, approval.unit_id)
    s.refresh(approval)
    if approval.decision != "pending":
        raise ValueError(f"This quote is already {approval.decision}")
    if approval.requested_by == approver_id:
        raise PermissionError("an asset manager cannot decide their own request")
    commission = s.scalars(select(Commission).where(Commission.approval_id == approval.id)).one()

    baseline = None
    if approve:
        vendor = s.get_one(Vendor, commission.vendor_id)
        if not vendor.active:
            raise ValueError(f"{vendor.name} is deactivated. Send the quote back instead.")
        base = _replaced(s, commission)
        change = budget_change(s, commission)
        if seen is not None and change != seen:
            raise QuoteChanged(
                "The figures changed since this page was shown. Reload to check them."
            )
        kept = _ZERO if base is None else _kept_raise(s, base, _dropped(s, base, commission))
        commission.budget_raise = _over_plan(commission)
        commission.status = "committed"
        if base is not None:
            base.budget_raise = kept
            _supersede(s, base, commission)
        baseline = _rebudget(s, commission.unit_id, change)
    else:
        commission.status = "rejected"
    now = utcnow()
    commission.decided_by, commission.decided_at = approver_id, now
    approval.decision = "approved" if approve else "rejected"
    approval.decided_by, approval.decided_at, approval.note = approver_id, now, note
    s.flush()
    _log(s, commission, DECIDED, approver_id, old_quote=None, decision=approval.decision)
    return baseline


# --- reading -------------------------------------------------------------------------------------


def tasks_of(s: Session, commission_id: str) -> list[Task]:
    return list(
        s.scalars(
            select(Task)
            .join(CommissionTask, CommissionTask.task_id == Task.id)
            .where(CommissionTask.commission_id == commission_id)
            .order_by(Task.scope_line_id, Task.id)
        )
    )


def open_commission(s: Session, task_id: str) -> Commission | None:
    """The commission a task is in: the committed one, else the one waiting for approval."""
    found = list(
        s.scalars(
            select(Commission)
            .join(CommissionTask, CommissionTask.commission_id == Commission.id)
            .where(CommissionTask.task_id == task_id, Commission.status.in_(OPEN))
        )
    )
    return min(found, key=lambda c: c.status != "committed", default=None)


def invoiced(s: Session, commission_id: str) -> Decimal:
    amounts = s.scalars(select(CostEntry.amount).where(CostEntry.commission_id == commission_id))
    return to_money(sum(amounts, _ZERO))


def commissioned_total(s: Session, unit_id: str) -> Decimal:
    """Money promised to vendors: committed quotes, and what was invoiced on work since taken
    away from them."""
    quotes = s.scalars(
        select(Commission.quote).where(
            Commission.unit_id == unit_id, Commission.status == "committed"
        )
    )
    spent = s.scalars(
        select(CostEntry.amount)
        .join(Commission, Commission.id == CostEntry.commission_id)
        .where(Commission.unit_id == unit_id, Commission.status.in_(RELEASED))
    )
    return to_money(sum(quotes, _ZERO) + sum(spent, _ZERO))


def budget_change(s: Session, commission: Commission) -> Decimal:
    """What approving a waiting quote would add to the approved budget (negative: take away):
    its overage, less the raise of the version it replaces that goes with it."""
    base = _replaced(s, commission)
    if base is None:
        return _over_plan(commission)
    kept = _kept_raise(s, base, _dropped(s, base, commission))
    return to_money(_over_plan(commission) + kept - base.budget_raise)


def budget_raises(s: Session, unit_id: str) -> Decimal:
    """What vendor quotes still add to the unit's approved budget."""
    raises = s.scalars(select(Commission.budget_raise).where(Commission.unit_id == unit_id))
    return to_money(sum(raises, _ZERO))


def line_shares(s: Session, commission: Commission) -> dict[str, Decimal]:
    """The quote split over the commission's lines in proportion to their plan cost (equally when
    nothing was planned). The rounding remainder goes to the last line, by id."""
    return split(commission.quote, _weights(s, commission))


def invoice_split(s: Session, commission: Commission, total: Decimal) -> dict[str, Decimal]:
    """A vendor's invoice split over the commission's lines, filling each up to its share of the
    quote first, so invoices paid in full add up to the quote line by line however the job
    changed in between. Anything past the quote is split like the quote."""
    shares = line_shares(s, commission)
    entries = s.execute(
        select(CostEntry.scope_line_id, CostEntry.amount).where(
            CostEntry.commission_id == commission.id
        )
    )
    spent: dict[str, Decimal] = {}
    for line_id, amount in entries:
        spent[line_id] = spent.get(line_id, _ZERO) + amount
    room = {k: max(share - spent.get(k, _ZERO), _ZERO) for k, share in shares.items()}
    available = sum(room.values(), _ZERO)
    if 0 < total <= available:
        return split(total, room)
    extra = split(total - available, shares)
    return {k: room[k] + extra[k] for k in shares}


def over_quote(s: Session, commission: Commission) -> Decimal | None:
    """How far the invoices have passed what was agreed, if they have.

    A cancelled commission's agreed amount is what had been invoiced by then (spec §6), so
    anything billed later is over. A replaced version holds only invoices for work its successor
    dropped; those are measured against what had been agreed for those lines.
    """
    if commission.status not in ("committed", *RELEASED):
        return None
    agreed = commission.quote
    if commission.status == "cancelled":
        agreed = min(agreed, commission.invoiced_at_cancel or _ZERO)
    elif commission.status == "superseded":
        # Only the lines its successor dropped: their share of what was agreed.
        held = set(
            s.scalars(
                select(CostEntry.scope_line_id).where(CostEntry.commission_id == commission.id)
            )
        )
        shares = line_shares(s, commission)
        agreed = sum((shares.get(line_id, _ZERO) for line_id in held), _ZERO)
    extra = invoiced(s, commission.id) - agreed
    return to_money(extra) if extra > 0 else None


def total_over_quote(s: Session, unit_id: str) -> Decimal | None:
    rows = s.scalars(select(Commission).where(Commission.unit_id == unit_id))
    extra = sum((over_quote(s, c) or _ZERO for c in rows), _ZERO)
    return to_money(extra) if extra > 0 else None


def vendor_parts(s: Session, unit_id: str) -> dict[str, Decimal]:
    """For each scope line a vendor has or had work on, what that work is expected to cost: the
    labor, or the whole price for supply and install. Lines not listed keep their plan.

    With a vendor committed to the line's work: its share of the quote, or its invoices where
    higher, plus anything spent with vendors the work was taken from. Without one: the plan, or
    what was spent. A vendor committed only to rework comes on top of that, since rework was
    never in the plan.
    """
    rows = list(s.scalars(select(Commission).where(Commission.unit_id == unit_id)))
    if not rows:  # most units: one query, whatever lists them
        return {}
    shares: dict[str, Decimal] = {}
    original_work: set[str] = set()  # lines whose planned work a vendor holds
    for commission in (c for c in rows if c.status == "committed"):
        for line_id, share in line_shares(s, commission).items():
            shares[line_id] = shares.get(line_id, _ZERO) + share
        original_work |= {t.scope_line_id for t in tasks_of(s, commission.id) if not t.rework}
    current: dict[str, Decimal] = {}
    spent_before: dict[str, Decimal] = {}
    entries = s.execute(
        select(CostEntry.scope_line_id, CostEntry.amount, Commission.status)
        .join(Commission, Commission.id == CostEntry.commission_id)
        .where(Commission.unit_id == unit_id)
    )
    for line_id, amount, status in entries:
        into = spent_before if status in RELEASED else current
        into[line_id] = into.get(line_id, _ZERO) + amount
    parts = {}
    for line_id in shares.keys() | spent_before.keys():
        before = spent_before.get(line_id, _ZERO)
        agreed = max(shares.get(line_id, _ZERO), current.get(line_id, _ZERO))
        if line_id not in original_work:
            line = s.get_one(ScopeLine, line_id)
            before = max(line.materials if line.supply_install else line.labor, before)
        parts[line_id] = before + agreed
    return parts


def _weights(s: Session, commission: Commission) -> dict[str, Decimal]:
    """Each of the commission's lines and what was left of its plan when it was made."""
    weights: dict[str, Decimal] = {}
    rows = s.execute(
        select(Task.scope_line_id, CommissionTask.weight)
        .join(CommissionTask, CommissionTask.task_id == Task.id)
        .where(CommissionTask.commission_id == commission.id)
    )
    for line_id, weight in rows:
        weights[line_id] = weights.get(line_id, _ZERO) + weight
    return weights


def split(amount: Decimal, weights: dict[str, Decimal]) -> dict[str, Decimal]:
    """``amount`` over the keys of ``weights``, in cents that add up to it exactly."""
    keys = sorted(weights)
    if not keys:
        return {}
    total = sum(weights.values(), _ZERO)
    shares: dict[str, Decimal] = {}
    for key in keys[:-1]:
        part = amount * weights[key] / total if total else amount / len(keys)
        shares[key] = part.quantize(CENT, rounding=ROUND_DOWN)
    shares[keys[-1]] = to_money(amount - sum(shares.values(), _ZERO))
    return shares


# --- helpers -------------------------------------------------------------------------------------


def _create(
    s: Session,
    unit: Unit,
    vendor: Vendor,
    tasks: Sequence[Task],
    quote: Decimal,
    *,
    actor_id: str,
    base: Commission | None,
) -> Commission:
    task_ids = [t.id for t in tasks]
    weights = {t.id: task_plan_cost(s, t) for t in tasks}
    planned = to_money(sum(weights.values(), _ZERO))
    new = Commission(
        id=new_id(),
        unit_id=unit.id,
        vendor_id=vendor.id,
        quote=quote,
        plan_cost=planned,
        status="committed",
        replaces_id=base.id if base is not None else None,
        created_by=actor_id,
    )
    if quote > _allowance(s, planned, task_ids, base):
        approval = Approval(
            id=new_id(),
            unit_id=unit.id,
            kind=APPROVAL_KIND,
            total=quote,
            original_total=planned,
            requested_by=actor_id,
            budget=unit.budget,
        )
        s.add(approval)
        s.flush()
        new.status, new.approval_id = "pending", approval.id
    s.add(new)
    s.flush()
    s.add_all(
        CommissionTask(commission_id=new.id, task_id=task_id, weight=weight)
        for task_id, weight in weights.items()
    )
    s.flush()
    if new.status == "committed" and base is not None:
        kept = _kept_raise(s, base, _dropped(s, base, new))
        # Without the asset manager the budget can go down, never up, and not below what was
        # already spent above plan on the work that stays.
        carried = _carried_lines(s, base, new)
        paid = s.scalars(
            select(CostEntry.amount).where(
                CostEntry.commission_id == base.id, CostEntry.scope_line_id.in_(carried)
            )
        )
        spent_over = max(sum(paid, _ZERO) - new.plan_cost, _ZERO)
        cap = max(base.budget_raise - kept, _ZERO)
        new.budget_raise = to_money(min(cap, max(_over_plan(new), spent_over)))
        change = new.budget_raise + kept - base.budget_raise
        base.budget_raise = kept
        _supersede(s, base, new)
        if change:
            _rebudget(s, unit.id, change)
    return new


def _allowance(
    s: Session, planned: Decimal, task_ids: Sequence[str], base: Commission | None
) -> Decimal:
    """The most that can be committed without the asset manager.

    A change that keeps every task of the committed version may use the price already accepted
    for them, plus the plan for any task added. One that drops a task is held to the plan alone:
    the old price covered work this one no longer does. A commission that holds rework gets the
    accepted price and nothing more from the rest of the plan, because paid rework always goes to
    the asset manager, however many steps it takes to add it.
    """
    if base is None:
        return planned
    kept = {t.id for t in tasks_of(s, base.id)}
    if not kept <= set(task_ids):
        return planned
    added = [i for i in task_ids if i not in kept]
    accepted = base.quote + plan_cost(s, added)
    if any(s.get_one(Task, i).rework for i in task_ids):
        return accepted
    return max(planned, accepted)


def _over_plan(commission: Commission) -> Decimal:
    return to_money(max(commission.quote - commission.plan_cost, _ZERO))


def _carried_lines(s: Session, old: Commission, new: Commission) -> set[str]:
    """The lines whose invoices go with ``old``'s successor: those of tasks it keeps and of
    planned work, but not of rework it adds."""
    was = {t.id for t in tasks_of(s, old.id)}
    return {t.scope_line_id for t in tasks_of(s, new.id) if t.id in was or not t.rework}


def _dropped(s: Session, old: Commission, new: Commission) -> list[Task]:
    staying = {t.id for t in tasks_of(s, new.id)}
    return [t for t in tasks_of(s, old.id) if t.id not in staying]


def _kept_raise(s: Session, commission: Commission, released: Sequence[Task]) -> Decimal:
    """How much of the commission's raise stays in the budget when ``released`` tasks leave it:
    what has already been invoiced on them above their plan."""
    lines = {t.scope_line_id for t in released}
    if not lines or commission.budget_raise <= 0:
        return _ZERO
    amounts = s.scalars(
        select(CostEntry.amount).where(
            CostEntry.commission_id == commission.id, CostEntry.scope_line_id.in_(lines)
        )
    )
    planned = sum((_task_plan_cost(s, t, ignoring=commission.id) for t in released), _ZERO)
    over = sum(amounts, _ZERO) - planned
    return to_money(min(max(over, _ZERO), commission.budget_raise))


def _replaced(s: Session, commission: Commission) -> Commission | None:
    """The committed version ``commission`` would replace, if there still is one."""
    if commission.replaces_id is None:
        return None
    old = s.get(Commission, commission.replaces_id)
    return old if old is not None and old.status == "committed" else None


def _supersede(s: Session, old: Commission, new: Commission) -> None:
    """``new`` takes over from ``old``, with the invoices for the work it still covers.

    A line covered only by new rework doesn't count: what was invoiced there paid for the planned
    work, which stays spent.
    """
    lines = _carried_lines(s, old, new)
    old.status = "superseded"
    for entry in s.scalars(select(CostEntry).where(CostEntry.commission_id == old.id)):
        if entry.scope_line_id in lines:
            entry.commission_id = new.id
    s.flush()


def _rebudget(s: Session, unit_id: str, by: Decimal) -> Baseline:
    """A new baseline: the first one's start, the latest one's finish and budget plus ``by``
    (which may be negative)."""
    rows = sorted(
        s.scalars(select(Baseline).where(Baseline.unit_id == unit_id)), key=lambda b: b.version
    )
    if not rows:
        raise ValueError("The unit has no approved budget yet")
    baseline = Baseline(
        unit_id=unit_id,
        version=rows[-1].version + 1,
        start_on=rows[0].start_on,
        planned_finish=rows[-1].planned_finish,
        approved_budget=to_money(rows[-1].approved_budget + by),
    )
    s.add(baseline)
    s.flush()
    return baseline


def _waiting_change(s: Session, commission_id: str) -> Commission | None:
    return s.scalars(
        select(Commission).where(
            Commission.replaces_id == commission_id, Commission.status == "pending"
        )
    ).first()


def _withdraw(s: Session, commission: Commission) -> None:
    commission.status = "cancelled"
    approval = s.get(Approval, commission.approval_id) if commission.approval_id else None
    if approval is not None and approval.decision == "pending":
        approval.decision, approval.decided_at = "withdrawn", utcnow()
    s.flush()


def _editable_unit(s: Session, unit_id: str, actor_id: str) -> Unit:
    """The unit, locked, if ``actor_id`` is its PM and its work can be commissioned now."""
    unit = lock_unit(s, unit_id)
    user = s.get(User, actor_id) if isinstance(actor_id, str) else None
    if user is None or not is_pm(unit, user):
        raise PermissionError("only the unit's PM can commission its work")
    if Stage(unit.stage) not in _STAGES:
        raise ValueError("Work can be commissioned only while the unit is approved or in progress")
    return unit


def _open_for_change(s: Session, commission_id: str, actor_id: str) -> tuple[Commission, Unit]:
    found = s.get(Commission, commission_id) if isinstance(commission_id, str) else None
    if found is None:
        raise LookupError(f"commission {commission_id!r} not found")
    unit = _editable_unit(s, found.unit_id, actor_id)
    s.refresh(found)  # as stored, now the unit is locked
    if found.status not in OPEN:
        raise ValueError("This commission is no longer open")
    return found, unit


def _active_vendor(s: Session, vendor_id: str) -> Vendor:
    vendor = s.get(Vendor, vendor_id) if isinstance(vendor_id, str) else None
    if vendor is None:
        raise LookupError(f"vendor {vendor_id!r} not found")
    if not vendor.active:
        raise ValueError(f"{vendor.name} is deactivated and can't be given new work")
    return vendor


def _quote(quote: Decimal) -> Decimal:
    if not isinstance(quote, Decimal) or not quote.is_finite() or not 0 <= quote <= MAX_ESTIMATE:
        raise ValueError(f"The quote must be an amount from 0 to {MAX_ESTIMATE}")
    return to_money(quote)


def _unit_tasks(s: Session, unit: Unit, task_ids: Iterable[str]) -> list[Task]:
    ids = list(dict.fromkeys(task_ids))
    if not ids:
        raise ValueError("Choose at least one task")
    if len(ids) > MAX_TASKS_PER_COMMISSION:
        raise ValueError(f"A commission can cover at most {MAX_TASKS_PER_COMMISSION} tasks")
    found = {t.id: t for t in s.scalars(select(Task).where(Task.id.in_(ids)))}
    if any(i not in found or found[i].unit_id != unit.id for i in ids):
        raise LookupError("no such task on this unit")
    return [found[i] for i in ids]


def _require_free(s: Session, tasks: Sequence[Task], *, excluding: set[str]) -> None:
    taken = s.scalars(
        select(Commission.id)
        .join(CommissionTask, CommissionTask.commission_id == Commission.id)
        .where(
            CommissionTask.task_id.in_([t.id for t in tasks]),
            Commission.status.in_(OPEN),
            Commission.id.not_in(excluding),
        )
        .limit(1)
    ).first()
    if taken is not None:
        raise TaskTaken("Task already has a vendor")


def _require_not_done(tasks: Sequence[Task]) -> None:
    if any(t.status == "done" for t in tasks):
        raise ValueError("A task that is already done can't be commissioned")


def _log(
    s: Session,
    commission: Commission,
    action: str,
    actor_id: str,
    *,
    old_quote: Decimal | None,
    decision: str | None = None,
) -> None:
    vendor = s.get_one(Vendor, commission.vendor_id)
    detail: dict[str, object] = {
        "vendor": vendor.name,
        "task_ids": [t.id for t in tasks_of(s, commission.id)],
        "old_quote": None if old_quote is None else to_money(old_quote),
        "new_quote": to_money(commission.quote),
        "status": commission.status,
    }
    if decision is not None:
        detail["decision"] = decision
    log_activity(s, commission.unit_id, actor_id=actor_id, action=action, detail=detail)
