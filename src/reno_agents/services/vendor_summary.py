"""The admin's view across units: what each vendor has open, late, blocked, committed and invoiced
(delivery and oversight §9). Reads only."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.money import to_money
from reno_agents.db.models import Commission, CostEntry, Task, Unit, Vendor
from reno_agents.domain.enums import Stage
from reno_agents.services.commissions import RELEASED, over_quote, tasks_of

_ZERO = Decimal("0")
_WORKING = (Stage.APPROVED, Stage.IN_PROGRESS)


@dataclass(frozen=True)
class VendorRow:
    vendor_id: str
    name: str
    units_open: int  # units where it still has unfinished work
    open_tasks: int
    late_tasks: int  # unfinished, and the planned finish has passed
    blocked_tasks: int
    committed: Decimal  # committed quotes, and what was invoiced on work taken from it
    invoiced: Decimal
    over_quote: Decimal  # how far its invoices have passed what was agreed


def vendor_summary(s: Session, *, today: date) -> list[VendorRow]:
    """One row per vendor, the one with the most late tasks first, then by name."""
    by_vendor: dict[str, list[Commission]] = defaultdict(list)
    for commission in s.scalars(select(Commission)):
        by_vendor[commission.vendor_id].append(commission)
    spent: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for commission_id, amount in s.execute(
        select(CostEntry.commission_id, CostEntry.amount).where(
            CostEntry.commission_id.is_not(None)
        )
    ):
        if commission_id is not None:
            spent[commission_id] += amount
    rows = []
    for vendor in s.scalars(select(Vendor)):
        rows.append(_row(s, vendor, by_vendor.get(vendor.id, []), spent, today))
    return sorted(rows, key=lambda r: (-r.late_tasks, r.name.casefold(), r.vendor_id))


def vendor_commissions(s: Session, vendor_id: str) -> list[Commission]:
    """Everything given to the vendor, by unit code and then age (the page groups it by unit)."""
    found = list(
        s.execute(
            select(Commission, Unit.code)
            .join(Unit, Unit.id == Commission.unit_id)
            .where(Commission.vendor_id == vendor_id)
        ).all()
    )
    found.sort(key=lambda pair: (pair[1], pair[0].created_at, pair[0].id))
    return [commission for commission, _ in found]


def _row(
    s: Session,
    vendor: Vendor,
    commissions: list[Commission],
    spent: dict[str, Decimal],
    today: date,
) -> VendorRow:
    # Work left open on a unit that is already past the work is history, as in the overview.
    live: dict[str, bool] = {}
    open_tasks: list[Task] = []
    for c in commissions:
        if c.status != "committed":
            continue
        if c.unit_id not in live:
            unit = s.get(Unit, c.unit_id)
            live[c.unit_id] = unit is not None and Stage(unit.stage) in _WORKING
        if live[c.unit_id]:
            open_tasks += [task for task in tasks_of(s, c.id) if task.status != "done"]
    committed = sum((c.quote for c in commissions if c.status == "committed"), _ZERO)
    committed += sum((spent[c.id] for c in commissions if c.status in RELEASED), _ZERO)
    return VendorRow(
        vendor_id=vendor.id,
        name=vendor.name,
        units_open=len({task.unit_id for task in open_tasks}),
        open_tasks=len(open_tasks),
        late_tasks=sum(task.planned_finish < today for task in open_tasks),
        blocked_tasks=sum(task.status == "blocked" for task in open_tasks),
        committed=to_money(committed),
        invoiced=to_money(sum((spent[c.id] for c in commissions), _ZERO)),
        over_quote=to_money(sum((over_quote(s, c) or _ZERO for c in commissions), _ZERO)),
    )
