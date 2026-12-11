"""What the PM reads at the top of a unit page (delivery and oversight §2 and §3).

Three statuses, the money behind the budget one, and the milestones, all from what the app already
records. The statuses use the daily run's projection, spend and escalation rules with the same
settings, so a unit in progress shows Late here exactly when its PM is escalated. Reads only.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.alerts import Escalation, evaluate_unit
from reno_agents.calc.money import to_money
from reno_agents.calc.status import Status, budget_status, timeline_status, unit_status
from reno_agents.config import Settings
from reno_agents.db.models import Baseline, PurchaseOrder, ScopeLine, StageEvent, Task, Unit
from reno_agents.domain.enums import Event, Stage
from reno_agents.services.commissions import commissioned_total, total_over_quote
from reno_agents.services.daily import latest_baseline, projected_finish, unit_spend
from reno_agents.timeutil import local_now

log = logging.getLogger(__name__)

COMMITTED_LABEL = "Committed"
_WORK_COMPLETE = (Stage.COMPLETE, Stage.QA_REVIEW, Stage.READY_TO_LEASE)
_ZERO = Decimal("0")


@dataclass(frozen=True)
class Milestone:
    name: str
    planned: date | None
    actual: date | None
    is_next: bool = False


@dataclass(frozen=True)
class MoneyFacts:
    budget: Decimal | None  # the unit's own budget, if someone set one
    approved: Decimal | None  # the latest baseline's
    committed: Decimal
    invoiced: Decimal
    balance: Decimal | None  # approved minus invoiced
    projected: Decimal
    committed_label: str
    plan_total: Decimal | None  # before approval: the included lines of the plan
    over_quote: Decimal | None  # how far vendor invoices have passed their quotes


@dataclass(frozen=True)
class Overview:
    unit: Status
    timeline: Status
    budget: Status
    tasks_done: int
    tasks_total: int
    blocked: int
    planned_finish: date | None
    projected_finish: date | None  # the actual finish once the work is complete
    finish_unavailable: bool
    ready_by: date | None
    move_in_on: date | None
    leased_on: date | None
    money: MoneyFacts
    milestones: tuple[Milestone, ...]


@dataclass(frozen=True)
class _Standing:
    """The three statuses and the facts they were judged from."""

    unit: Status
    timeline: Status
    budget: Status
    baseline: Baseline | None
    tasks: Sequence[Task]
    blocked: int
    spent: Decimal
    projected_spend: Decimal
    finish: date | None
    finish_unavailable: bool


def unit_overview(s: Session, unit: Unit, *, today: date, settings: Settings) -> Overview:
    """The overview of ``unit`` as of ``today``. Never raises for a unit with half its facts."""
    now = _standing(s, unit, today=today, settings=settings)
    approved = None if now.baseline is None else to_money(now.baseline.approved_budget)
    return Overview(
        unit=now.unit,
        timeline=now.timeline,
        budget=now.budget,
        tasks_done=sum(t.status == "done" for t in now.tasks),
        tasks_total=len(now.tasks),
        blocked=now.blocked,
        planned_finish=None if now.baseline is None else now.baseline.planned_finish,
        projected_finish=now.finish,
        finish_unavailable=now.finish_unavailable,
        ready_by=unit.ready_by,
        move_in_on=unit.move_in_on,
        leased_on=unit.leased_on,
        money=MoneyFacts(
            budget=unit.budget,
            approved=approved,
            committed=committed_total(s, unit.id),
            invoiced=now.spent,
            balance=None if approved is None else approved - now.spent,
            projected=now.projected_spend,
            committed_label=COMMITTED_LABEL,
            plan_total=None if now.baseline is not None else _plan_total(s, unit.id),
            over_quote=total_over_quote(s, unit.id),
        ),
        milestones=_milestones(s, unit, now.baseline, settings),
    )


def unit_statuses(
    s: Session, unit: Unit, *, today: date, settings: Settings
) -> tuple[Status, Status, Status]:
    """The unit, timeline and budget statuses alone, for a list of units."""
    now = _standing(s, unit, today=today, settings=settings)
    return now.unit, now.timeline, now.budget


def _standing(s: Session, unit: Unit, *, today: date, settings: Settings) -> _Standing:
    stage = Stage(unit.stage)
    work_complete = stage in _WORK_COMPLETE
    baseline = latest_baseline(s, unit.id)
    tasks = list(s.scalars(select(Task).where(Task.unit_id == unit.id)))
    spent, projected_spend = unit_spend(s, unit.id)

    finish: date | None = None
    finish_unavailable = False
    if work_complete:
        finish = unit.completed_on
    elif baseline is not None and stage in (Stage.APPROVED, Stage.IN_PROGRESS):
        try:
            finish = projected_finish(s, unit, today=today, settings=settings, tasks=tasks)
        except ValueError:
            finish_unavailable = True
    # An approved unit's schedule is re-dated when the work starts, so it has an estimate but
    # no slip yet.
    started = work_complete or stage is Stage.IN_PROGRESS
    slip = None
    if started and baseline is not None and finish is not None:
        slip = (finish - baseline.planned_finish).days

    # A task can only be unblocked while the unit is being worked on. One left blocked when the
    # work was marked complete is history, and the daily run no longer looks at it either.
    under_way = stage in (Stage.APPROVED, Stage.IN_PROGRESS)
    blocked = [t for t in tasks if under_way and t.status == "blocked"]
    approved = None if baseline is None else to_money(baseline.approved_budget)
    escalations = _escalations(
        unit.id,
        today=today,
        baseline=baseline,
        finish=finish if slip is not None else None,
        projected_spend=projected_spend,
        blocked_since={t.id: t.blocked_since for t in blocked if t.blocked_since is not None},
        settings=settings,
    )
    # The day the unit would reach leasing: the end of work, never before today (every task may
    # be done while the work still waits to be marked complete), and today while QA runs.
    if work_complete:
        handover: date | None = today
    else:
        handover = None if finish is None else max(finish, today)
    return _Standing(
        unit=unit_status(escalations, blocked=len(blocked)),
        timeline=timeline_status(
            escalations,
            slip_days=slip,
            handover=handover,
            ready_by=unit.ready_by,
            move_in_on=unit.move_in_on,
            ready=stage is Stage.READY_TO_LEASE,
        ),
        budget=budget_status(escalations, approved=approved, projected=projected_spend),
        baseline=baseline,
        tasks=tasks,
        blocked=len(blocked),
        spent=spent,
        projected_spend=projected_spend,
        finish=finish,
        finish_unavailable=finish_unavailable,
    )


def committed_total(s: Session, unit_id: str) -> Decimal:
    """Money promised for the unit: its signed purchase orders and its vendor commissions."""
    # Summed in Python: SQLite stores Decimal columns as text (TD-008).
    totals = s.scalars(
        select(PurchaseOrder.total).where(
            PurchaseOrder.unit_id == unit_id, PurchaseOrder.status == "issued"
        )
    )
    return to_money(sum(totals, _ZERO) + commissioned_total(s, unit_id))


def _plan_total(s: Session, unit_id: str) -> Decimal | None:
    totals = list(
        s.scalars(
            select(ScopeLine.total).where(
                ScopeLine.unit_id == unit_id, ScopeLine.included.is_(True)
            )
        )
    )
    return to_money(sum(totals, _ZERO)) if totals else None


def _escalations(
    unit_id: str,
    *,
    today: date,
    baseline: Baseline | None,
    finish: date | None,
    projected_spend: Decimal,
    blocked_since: Mapping[str, date],
    settings: Settings,
) -> Sequence[Escalation]:
    """What the escalation rules say now. With no baseline only blocked tasks can be judged;
    with no finish, no slip is assumed (as in the daily run)."""
    planned = today if baseline is None else baseline.planned_finish
    try:
        return evaluate_unit(
            unit_id,
            today=today,
            planned_finish=planned,
            projected_finish=planned if finish is None else finish,
            approved_budget=_ZERO if baseline is None else to_money(baseline.approved_budget),
            projected_spend=_ZERO if baseline is None else projected_spend,
            blocked_since=blocked_since,
            slip_alert_days=settings.slip_alert_days,
            overspend_alert_pct=settings.overspend_alert_pct,
            blocked_alert_days=settings.blocked_alert_days,
        )
    except ValueError:
        log.warning("overview: unit %s figures could not be computed", unit_id)
        return []


def _milestones(
    s: Session, unit: Unit, baseline: Baseline | None, settings: Settings
) -> tuple[Milestone, ...]:
    stage = Stage(unit.stage)

    def first(event: Event) -> date | None:
        at = s.scalars(
            select(StageEvent.at)
            .where(StageEvent.unit_id == unit.id, StageEvent.event == event.value)
            .order_by(StageEvent.at)
            .limit(1)
        ).first()
        return None if at is None else local_now(settings, now=at).date()

    start = None if baseline is None else baseline.start_on
    finish = None if baseline is None else baseline.planned_finish
    marks = [
        Milestone("Assessed", None, first(Event.ASSESSOR_RUN)),
        Milestone("Scope approved", None, unit.approved_on),
        Milestone("Work started", start, first(Event.FIRST_PO_SIGNED)),
        # A failed QA sends the unit back to work, so the earlier finish no longer counts.
        Milestone("Work complete", finish, unit.completed_on if stage in _WORK_COMPLETE else None),
        Milestone(
            "Ready to lease",
            unit.ready_by,
            first(Event.QA_PASSED) if stage is Stage.READY_TO_LEASE else None,
        ),
        Milestone("Leased", None, unit.leased_on),
        Milestone("Move-in", unit.move_in_on, None),
    ]
    for i, mark in enumerate(marks):
        if mark.actual is None:
            marks[i] = replace(mark, is_next=True)
            break
    return tuple(marks)
