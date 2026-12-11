"""Progress tracking for a unit in progress: tasks, costs, invoices, installed items, completion.

``GET /units/{id}/tracking`` is the page. Anyone who can open the unit may read it; only the
unit's PM sees the forms. Every change is a POST that calls a Phase 2 service with the signed-in
user as the actor (``set_task_status``, ``record_cost``, ``record_invoice``, ``set_installed_item``,
``link_procurement_line``, ``start_work``, ``mark_work_complete``). The services stay
authoritative for the rules (PM only, stage, amounts, the invoice split); the route checks the
role and the unit first, and parses what people typed with ``forms.parse_money``.

Two cases need more than a status code, so they re-render a small page with a way forward
(``tracking/problem.html``): an installed item outside the line's substitution group ("needs a
change request", with a link to the form) and completing with rooms that have no after photo
(409, naming the rooms, with a link to upload). Marking complete only enqueues the QA job; a
request never calls a model.
"""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.schedule import TRADE_ORDER
from reno_agents.config import Settings
from reno_agents.db.models import (
    Approval,
    CostEntry,
    PurchaseOrder,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Stage
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.inventory.schema import InventoryItem
from reno_agents.reference import Reference
from reno_agents.services.access import is_pm
from reno_agents.services.coordination import (
    COST_KINDS,
    MAX_REMAINING_HOURS,
    TASK_STATUSES,
    _invoice_ref,  # the same normalisation the service stores
    link_procurement_line,
    mark_work_complete,
    record_cost,
    record_invoice,
    set_installed_item,
    set_task_status,
    start_work,
)
from reno_agents.services.planning import norm_unit
from reno_agents.services.reference_admin import active_reference
from reno_agents.timeutil import local_today
from reno_agents.web.commission_view import commission_context
from reno_agents.web.deps import DB, has_role, owned, require_roles, unit_for
from reno_agents.web.forms import parse_money
from reno_agents.web.link_view import link_context
from reno_agents.web.routes.plan import form_data, require_unit_pm
from reno_agents.web.templating import render
from reno_agents.web.unit_view import date_text, label, money, number, stage_title

router = APIRouter()

VIEW_ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "admin")
LIVE_LINE_STATUSES = ("approved", "done")
MAX_SPLIT_ROWS = 200
MAX_ITEM_CHOICES = 300
# What the page says after a redirect (``?notice=<key>``); any other value shows nothing.
NOTICES = {
    "task": "Task updated.",
    "cost": "Cost recorded.",
    "invoice": "Invoice recorded and split across the lines.",
    "installed": "Installed item saved.",
    "link": "Line linked to the item and priced from the inventory.",
    "started": "Work started.",
    "commissioned": "Work given to the vendor.",
    "quote_pending": "The quote is over plan, so it was sent to the asset manager.",
    "commission_cancelled": "The work was taken back from the vendor.",
    "vendor_invoice": "Vendor invoice recorded and split across its lines.",
    "link_added": "Task order saved.",
    "link_removed": "Task order saved: that wait was removed.",
    "change_auto": "Change request applied: it was small enough to approve at once.",
    "change_pending": "Change request sent to the asset manager, who decides it in their inbox.",
}
_NOT_IN_PROGRESS = (
    "This unit is no longer in progress, so this can't be done. It may already have been "
    "marked complete. Reload to see where it stands."
)


# --- small helpers -----------------------------------------------------------------------------


def tracking_url(unit_id: str, notice: str = "", anchor: str = "") -> str:
    query = f"?notice={notice}" if notice in NOTICES else ""
    return f"/units/{unit_id}/tracking{query}{'#' + anchor if anchor else ''}"


def done(unit_id: str, notice: str, anchor: str = "") -> Response:
    return RedirectResponse(tracking_url(unit_id, notice, anchor), status_code=303)


def problem(
    request: Request,
    status: int,
    message: str,
    *,
    unit: Unit,
    links: list[tuple[str, str]] | None = None,
) -> Response:
    """A page that says what went wrong and offers the next step (links are ``(text, href)``)."""
    context = {
        "status": status,
        "message": message,
        "unit": {"id": unit.id, "code": unit.code},
        "links": [*(links or []), ("Back to progress", tracking_url(unit.id))],
    }
    return render(request, "tracking/problem.html", context, status_code=status)


def lock_unit(s: Session, unit: Unit) -> Unit:
    """The unit row, locked (``SELECT … FOR UPDATE``; on SQLite the request's transaction already
    owns the write lock, see ``db.base.make_engine``) and re-read.

    Taken before the checks and the service call of an action, so two requests on one unit (a
    double click, two tabs) run one after the other and the second sees the first's result.
    """
    return s.scalars(
        select(Unit)
        .where(Unit.id == unit.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


_HOURS = re.compile(r"(\d{1,12})(\.\d{1,6})?")


def parse_hours(raw: str, *, field: str = "hours left") -> Decimal:
    """Hours as the page shows them: up to 6 decimals (task hours are stored to 6), 0 to the cap."""
    text = raw.strip()
    if not text.isascii() or not _HOURS.fullmatch(text):
        raise ValueError(
            f"{field} must be a number like 8 or 2.5 (no symbols, commas or minus sign)"
        )
    hours = Decimal(text)
    if hours > MAX_REMAINING_HOURS:
        raise ValueError(f"{field} can't be more than {MAX_REMAINING_HOURS}")
    return hours


def group_items(ref: Reference, line: ScopeLine, today: date) -> list[InventoryItem]:
    """The active items in the line's substitution group: what may be installed without a change."""
    if not line.substitution_group:
        return []
    items = ref.catalog.search(today, substitution_group=line.substitution_group)
    return sorted(items, key=lambda i: i.sku)


# --- the page ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRow:
    id: str
    description: str
    room: str
    trade: str
    status: str
    status_label: str
    hours: str
    remaining: str
    planned: str
    blocked_since: str | None
    done_on: str | None
    rework: bool


@dataclass(frozen=True)
class LineRow:
    id: str
    description: str
    room: str
    tier: str
    status: str
    approved: str
    spent: str
    over: bool
    primary_sku: str | None
    installed_sku: str | None
    group: str | None
    procurement_needed: bool
    supply_install: bool
    installed_options: list[tuple[str, str]]
    link_options: list[tuple[str, str]]


def _item_label(item: InventoryItem) -> str:
    return f"{item.sku} · {item.item_name} ({item.grade.value})"


def live_lines(s: Session, unit_id: str) -> list[ScopeLine]:
    """The unit's included lines that are approved or done, oldest first."""
    lines = [
        line
        for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id))
        if line.included and line.status in LIVE_LINE_STATUSES
    ]
    return sorted(lines, key=lambda line: (line.created_at, line.id))


def spend_by_line(s: Session, lines: Sequence[ScopeLine]) -> dict[str, Decimal]:
    """The cost entries of each of ``lines``, summed in Python (TD-008)."""
    spent: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    ids = [line.id for line in lines]
    if ids:
        for entry in s.scalars(select(CostEntry).where(CostEntry.scope_line_id.in_(ids))):
            spent[entry.scope_line_id] += entry.amount
    return spent


@dataclass(frozen=True)
class TrackingOverview:
    tasks_done: int
    tasks_total: int
    blocked: int
    approved: Decimal
    spent: Decimal
    remaining: Decimal  # approved minus spent; negative when over
    planned_finish: date | None


def tracking_overview(
    tasks: Sequence[Task], lines: Sequence[ScopeLine], spent: Mapping[str, Decimal]
) -> TrackingOverview:
    """The figures at the top of the progress page, over the same lines the page lists."""
    approved = sum((line.total for line in lines), Decimal(0))
    paid = sum((spent.get(line.id, Decimal(0)) for line in lines), Decimal(0))
    return TrackingOverview(
        tasks_done=sum(t.status == "done" for t in tasks),
        tasks_total=len(tasks),
        blocked=sum(t.status == "blocked" for t in tasks),
        approved=approved,
        spent=paid,
        remaining=approved - paid,
        planned_finish=max((t.planned_finish for t in tasks), default=None),
    )


def tasks_and_lines(
    s: Session,
    tasks: Sequence[Task],
    lines: Sequence[ScopeLine],
    spent: Mapping[str, Decimal],
    ref: Reference,
    today: date,
) -> tuple[list[TaskRow], list[LineRow]]:
    all_lines = {line.id: line for line in lines}
    missing = {t.scope_line_id for t in tasks} - set(all_lines)
    if missing:  # a task whose line was later excluded still shows its description
        for line in s.scalars(select(ScopeLine).where(ScopeLine.id.in_(missing))):
            all_lines[line.id] = line
    order = {trade: i for i, trade in enumerate(TRADE_ORDER)}
    task_rows = []
    for t in sorted(tasks, key=lambda t: (order.get(t.trade, len(order)), t.planned_start, t.id)):
        owner = all_lines.get(t.scope_line_id)
        task_rows.append(
            TaskRow(
                id=t.id,
                description=owner.description if owner else "(line removed)",
                room=(owner.room or "Other") if owner else "",
                trade=label(t.trade).capitalize(),
                status=t.status,
                status_label=label(t.status),
                hours=number(t.hours),
                remaining=number(t.remaining_hours),
                planned=f"{date_text(t.planned_start)} to {date_text(t.planned_finish)}",
                blocked_since=date_text(t.blocked_since) if t.status == "blocked" else None,
                done_on=date_text(t.done_on) if t.status == "done" and t.done_on else None,
                rework=t.rework,
            )
        )

    active = ref.catalog.active(today)
    by_group = {
        name.casefold(): sorted(items, key=lambda i: i.sku)
        for name, items in ref.catalog.groups(today).items()
    }
    line_rows = []
    for line in lines:
        link_options: list[tuple[str, str]] = []
        if line.procurement_needed:
            fits = [i for i in active if norm_unit(i.coverage_unit) == line.qty_unit]
            link_options = [(i.sku, _item_label(i)) for i in sorted(fits, key=lambda i: i.sku)][
                :MAX_ITEM_CHOICES
            ]
        line_rows.append(
            LineRow(
                id=line.id,
                description=line.description,
                room=line.room or "Other",
                tier=line.tier,
                status=label(line.status),
                approved=money(line.total),
                spent=money(spent.get(line.id, Decimal(0))),
                over=spent.get(line.id, Decimal(0)) > line.total,
                primary_sku=line.primary_sku,
                installed_sku=line.installed_sku,
                group=line.substitution_group,
                procurement_needed=line.procurement_needed,
                supply_install=line.supply_install,
                installed_options=[
                    (i.sku, _item_label(i))
                    for i in by_group.get((line.substitution_group or "").casefold(), [])
                ],
                link_options=link_options,
            )
        )
    return task_rows, line_rows


def page_context(
    s: Session, unit: Unit, user: User, settings: Settings, notice: str = ""
) -> dict[str, Any]:
    stage = Stage(unit.stage)
    today = local_today(settings)
    ref = active_reference(s, settings)
    tasks = list(s.scalars(select(Task).where(Task.unit_id == unit.id)))
    lines = live_lines(s, unit.id)
    spent = spend_by_line(s, lines)
    task_rows, line_rows = tasks_and_lines(s, tasks, lines, spent, ref, today)
    overview = tracking_overview(tasks, lines, spent)
    has_po = s.scalars(select(PurchaseOrder.id).where(PurchaseOrder.unit_id == unit.id)).first()
    pending_change = s.scalars(
        select(Approval.id).where(
            Approval.unit_id == unit.id,
            Approval.kind == "change_request",
            Approval.decision == "pending",
        )
    ).first()
    editor = is_pm(unit, user)
    vendors = commission_context(s, unit, user, tasks)
    waiting = pending_change is not None or vendors["quote_pending"]
    return {
        **vendors,
        **link_context(s, unit, user, tasks),
        "unit": {
            "id": unit.id,
            "code": unit.code,
            "label": unit.label,
            "stage": unit.stage,
            "stage_label": stage_title(unit.stage),
        },
        "notice": NOTICES.get(notice, ""),
        "tasks": task_rows,
        "lines": line_rows,
        "overview": {
            "tasks_done": overview.tasks_done,
            "tasks_total": overview.tasks_total,
            "blocked": overview.blocked,
            "approved": money(overview.approved),
            "spent": money(overview.spent),
            "remaining": money(overview.remaining),
            "over": overview.remaining < 0,
            "planned_finish": date_text(overview.planned_finish),
        },
        "statuses": sorted(
            TASK_STATUSES, key=["not_started", "in_progress", "blocked", "done"].index
        ),
        "cost_kinds": sorted(COST_KINDS, reverse=True),  # materials first
        "currency": settings.currency,
        "editor": editor,
        "can_update_tasks": editor and stage is Stage.IN_PROGRESS,
        "can_cost": editor and stage in (Stage.IN_PROGRESS, Stage.COMPLETE),
        "can_install": editor and stage in (Stage.APPROVED, Stage.IN_PROGRESS),
        "can_start": editor and stage is Stage.APPROVED and has_po is None,
        "can_complete": editor and stage is Stage.IN_PROGRESS and not waiting,
        "can_change": editor and stage is Stage.IN_PROGRESS and pending_change is None,
        "change_pending": pending_change is not None,
        "can_upload": has_role(user, "field_inspector") or has_role(user, "pm"),
    }


@router.get("/units/{unit_id}/tracking")
def tracking_page(
    request: Request,
    unit_id: str,
    notice: str = "",
    user: User = Depends(require_roles(*VIEW_ROLES)),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    settings: Settings = request.app.state.settings
    return render(request, "tracking/page.html", page_context(s, unit, user, settings, notice))


# --- tasks -------------------------------------------------------------------------------------


@router.post("/units/{unit_id}/tasks/{task_id}/status")
def task_status(
    request: Request,
    unit_id: str,
    task_id: str,
    status: str = Form(default="", max_length=20),
    remaining_hours: str = Form(default="", max_length=20),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    lock_unit(s, unit)  # first, so the task read below is the one the last request left
    task = owned(s, Task, task_id, unit.id)
    hours = parse_hours(remaining_hours) if remaining_hours.strip() else None
    set_task_status(
        s,
        task.id,
        status.strip(),
        actor_id=user.id,
        today=local_today(request.app.state.settings),
        remaining_hours=hours,
    )
    return done(unit.id, "task", f"task-{task.id}")


# --- costs -------------------------------------------------------------------------------------


DOUBLE_CLICK_SECONDS = 10


def _just_recorded(
    s: Session, line_id: str, kind: str, amount: Decimal, ref: str | None, user_id: str
) -> bool:
    """Whether this user recorded an identical cost on the line in the last few seconds."""
    cutoff = datetime.now(UTC) - timedelta(seconds=DOUBLE_CLICK_SECONDS)
    for entry in s.scalars(
        select(CostEntry).where(
            CostEntry.scope_line_id == line_id,
            CostEntry.kind == kind,
            CostEntry.amount == amount,
            CostEntry.entered_by == user_id,
        )
    ):
        at = entry.at if entry.at.tzinfo else entry.at.replace(tzinfo=UTC)
        if at >= cutoff and (entry.invoice_ref or None) == ref:
            return True
    return False


@router.post("/units/{unit_id}/lines/{line_id}/cost")
def line_cost(
    request: Request,
    unit_id: str,
    line_id: str,
    kind: str = Form(default="", max_length=20),
    amount: str = Form(default="", max_length=30),
    invoice_ref: str = Form(default="", max_length=200),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    cost = parse_money(amount, field="amount")
    lock_unit(s, unit)  # before the line is read, so its status is current
    line = owned(s, ScopeLine, line_id, unit.id)
    if _just_recorded(s, line.id, kind.strip(), cost, _invoice_ref(invoice_ref), user.id):
        return problem(
            request,
            409,
            "The same cost was recorded a moment ago, so this looks like a double click. "
            "Nothing was added. Reload to see the line.",
            unit=unit,
        )
    record_cost(
        s,
        line.id,
        kind=kind.strip(),
        amount=cost,
        invoice_ref=invoice_ref.strip() or None,
        actor_id=user.id,
    )
    return done(unit.id, "cost", f"line-{line.id}")


@router.post("/units/{unit_id}/invoices")
def invoice(
    request: Request,
    unit_id: str,
    invoice_ref: str = Form(default="", max_length=200),
    kind: str = Form(default="", max_length=20),
    total: str = Form(default="", max_length=30),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    lock_unit(s, unit)  # the service's "already recorded" check is read-then-write
    invoice_total = parse_money(total, field="invoice total")
    rows = [
        (key.removeprefix("split_"), value)
        for key, value in form_data(request).multi_items()
        if key.startswith("split_") and isinstance(value, str) and value.strip()
    ]
    if len(rows) > MAX_SPLIT_ROWS:  # before any lookup: a made-up list can't cost 1000 queries
        raise ValueError(f"an invoice can be split over at most {MAX_SPLIT_ROWS} lines")
    split: dict[str, Decimal] = {}
    for line_id, value in rows:
        line = owned(s, ScopeLine, line_id, unit.id)  # 404 outside the unit
        split[line.id] = parse_money(value, field="split amount")
    if not split:
        raise ValueError("enter an amount for at least one line")
    record_invoice(
        s,
        invoice_ref=invoice_ref.strip(),
        total=invoice_total,
        split=split,
        kind=kind.strip(),
        actor_id=user.id,
    )
    return done(unit.id, "invoice")


# --- installed item and procurement link -------------------------------------------------------


@router.post("/units/{unit_id}/lines/{line_id}/installed")
def installed(
    request: Request,
    unit_id: str,
    line_id: str,
    sku: str = Form(default="", max_length=80),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    line = owned(s, ScopeLine, line_id, unit.id)
    require_unit_pm(unit, user)
    settings: Settings = request.app.state.settings
    today = local_today(settings)
    ref = active_reference(s, settings)
    chosen = sku.strip()
    if not chosen:
        raise ValueError("choose the item that was installed")
    if chosen not in {i.sku for i in group_items(ref, line, today)}:
        return problem(
            request,
            422,
            "That item isn't an approved item in this line's group. If the crew installed "
            "something else, it needs a change request.",
            unit=unit,
            links=[("Open a change request", f"/units/{unit.id}/changes/new")],
        )
    set_installed_item(s, line.id, chosen, actor_id=user.id, today=today, ref=ref)
    return done(unit.id, "installed", f"line-{line.id}")


@router.post("/units/{unit_id}/lines/{line_id}/link")
def link(
    request: Request,
    unit_id: str,
    line_id: str,
    sku: str = Form(default="", max_length=80),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    line = owned(s, ScopeLine, line_id, unit.id)
    require_unit_pm(unit, user)
    settings: Settings = request.app.state.settings
    link_procurement_line(
        s,
        line.id,
        sku.strip(),
        actor_id=user.id,
        today=local_today(settings),
        ref=active_reference(s, settings),
        settings=settings,
    )
    return done(unit.id, "link", f"line-{line.id}")


# --- start and complete ------------------------------------------------------------------------


@router.post("/units/{unit_id}/start")
def start(
    request: Request,
    unit_id: str,
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    start_work(s, unit.id, pm_id=user.id)
    return done(unit.id, "started")


@router.post("/units/{unit_id}/complete")
def complete(
    request: Request,
    unit_id: str,
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    unit = lock_unit(s, unit)
    if unit.stage != Stage.IN_PROGRESS.value:  # a second click, or a stale tab: no second job
        return problem(request, 409, _NOT_IN_PROGRESS, unit=unit)
    try:
        mark_work_complete(s, unit.id, pm_id=user.id, today=local_today(request.app.state.settings))
    except GuardFailed as exc:
        s.rollback()
        links = [("Upload after photos", f"/upload?unit_id={unit.id}")]
        if unit.ready_by is None:
            links.insert(
                0, ("Set the ready-to-lease date", f"/units/{unit.id}#overview-dates-form")
            )
        return problem(request, 409, str(exc), unit=unit, links=links)
    return RedirectResponse(f"/units/{unit.id}", status_code=303)
