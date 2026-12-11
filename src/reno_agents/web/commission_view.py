"""What the tracking page shows about vendors: who has each task, and each commission.

Reads only; the forms it fills post to ``routes/commissions.py``.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import Commission, ScopeLine, Task, Unit, User, Vendor
from reno_agents.domain.enums import Stage
from reno_agents.services.access import is_pm
from reno_agents.services.commissions import OPEN, invoiced, over_quote, tasks_of
from reno_agents.services.vendors import active_vendors
from reno_agents.web.unit_view import money

_STATUS_WORDS = {
    "pending": "waiting for approval",
    "committed": "committed",
    "rejected": "rejected",
    "cancelled": "cancelled",
    "superseded": "replaced",
}


@dataclass(frozen=True)
class CommissionRow:
    id: str
    vendor: str
    status: str
    status_word: str
    quote: str
    quote_typed: str  # for the change form's box
    plan: str
    invoiced: str | None
    over: str | None
    tasks: list[str]
    choices: list[tuple[str, str, bool]]  # (task id, description, in it now)
    can_change: bool
    can_invoice: bool
    change_waiting: bool


def commission_context(s: Session, unit: Unit, user: User, tasks: Sequence[Task]) -> dict[str, Any]:
    stage = Stage(unit.stage)
    editor = is_pm(unit, user)
    can_commission = editor and stage in (Stage.APPROVED, Stage.IN_PROGRESS)
    can_cost = editor and stage in (Stage.IN_PROGRESS, Stage.COMPLETE)
    lines = {
        line.id: line.description
        for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id))
    }
    described = {
        t.id: lines.get(t.scope_line_id, "(line removed)") + (" (rework)" if t.rework else "")
        for t in tasks
    }
    vendors = {v.id: v for v in s.scalars(select(Vendor))}
    rows = sorted(
        s.scalars(select(Commission).where(Commission.unit_id == unit.id)),
        key=lambda c: (c.status not in OPEN, c.created_at, c.id),
    )
    members = {c.id: [t.id for t in tasks_of(s, c.id)] for c in rows}
    held: dict[str, Commission] = {}
    for c in sorted(rows, key=lambda c: c.status == "committed"):  # a committed one wins
        if c.status in OPEN:
            held.update(dict.fromkeys(members[c.id], c))
    free = [t for t in tasks if t.id not in held and t.status != "done"]
    waiting_on = {c.replaces_id for c in rows if c.status == "pending" and c.replaces_id}

    shown = []
    for c in rows:
        spent = invoiced(s, c.id)
        over = over_quote(s, c)
        # A replaced version is shown only while it carries a warning.
        if (c.status == "superseded" and over is None) or (c.status == "cancelled" and not spent):
            continue
        choices = [(i, described.get(i, ""), True) for i in members[c.id]]
        choices += [(t.id, described[t.id], False) for t in free]
        shown.append(
            CommissionRow(
                id=c.id,
                vendor=vendors[c.vendor_id].name,
                status=c.status,
                status_word=_STATUS_WORDS[c.status],
                quote=money(c.quote),
                quote_typed=f"{c.quote:.2f}",
                plan=money(c.plan_cost),
                invoiced=money(spent) if spent else None,
                over=money(over) if over is not None else None,
                tasks=[described.get(i, "") for i in members[c.id]],
                choices=choices,
                can_change=can_commission and c.status in OPEN and c.id not in waiting_on,
                can_invoice=can_cost
                and (c.status == "committed" or (c.status == "cancelled" and spent > 0)),
                change_waiting=c.id in waiting_on,
            )
        )

    task_vendors = {}
    for t in tasks:
        has = held.get(t.id)
        if has is None:
            task_vendors[t.id] = "No vendor"
        else:
            note = " (waiting for approval)" if has.status == "pending" else ""
            task_vendors[t.id] = f"Vendor: {vendors[has.vendor_id].name}{note}"
    return {
        "task_vendors": task_vendors,
        "free_task_ids": {t.id for t in free} if can_commission else set(),
        "vendor_choices": [(v.id, v.name) for v in active_vendors(s)],
        "commissions": shown,
        "can_commission": can_commission,
        "quote_pending": any(c.status == "pending" for c in rows),
    }
