"""The Coordinator's daily run: projections, PM escalations and the portfolio summary (§5.3).

Once a day (a named lock plus the ``daily_summaries`` row for the date) it:

1. projects each in-progress unit's finish (``project_finish`` over the open tasks) and spend
   (per approved line: the actual if the line is done, else ``max(actual, approved total)``);
2. evaluates the escalation rules and sends each new or worse escalation to the unit's PM, on its
   own message, recording it in ``escalations_sent``;
3. sends one portfolio summary to every active asset manager and PM. Its figures are rendered here
   from the database; the model writes only the highlights paragraph.

Order of work (SQLite holds the write lock from the first flush until the worker commits): read
everything, call the model, then write, flush, and send last. If a send fails the run raises, the
worker rolls the writes back and the job retries under the same lock holder (the job id).

These functions flush but never commit, except ``try_acquire``, which commits the lock at once so
other workers see it; the lock survives a rollback of the run.
"""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from google.genai import types
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from reno_agents.agents.coordinator import SummaryOutput, build_summary_agent
from reno_agents.agents.runtime import run_with_retry
from reno_agents.calc.alerts import Escalation, evaluate_unit, filter_new
from reno_agents.calc.money import to_money
from reno_agents.calc.schedule import ScheduleTask, WorkCalendar, project_finish
from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import (
    Approval,
    Baseline,
    CostEntry,
    DailySummary,
    EscalationSent,
    Job,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import EscalationKind, Stage
from reno_agents.jobs.locks import try_acquire
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.notify.base import Notifier
from reno_agents.services.planning import AM_ROLE, PM_ROLE, clean_text

log = logging.getLogger(__name__)

DAILY_JOB_KIND = "daily_run"
LOCK_TTL_S = 3600
FALLBACK_HIGHLIGHTS = "Summary text unavailable today; figures below are complete."
FIGURES_UNAVAILABLE = "figures unavailable"
SUMMARY_SUBJECT = "[Reno] Daily summary {date}"
ESCALATION_SUBJECT = "[Reno] {code}: {kind}"

_LIVE_LINE = ("approved", "done")
_ZERO = to_money(Decimal("0"))
# escalations_sent.magnitude holds at most 12 integer digits; a larger figure is stored capped
# (dedup then stops re-sending growth past the cap, which no real unit reaches).
_MAX_MAGNITUDE = Decimal("999999999999")
_KEYED_TO_BASELINE = (EscalationKind.SLIP, EscalationKind.OVERSPEND)


@dataclass
class _UnitDay:
    """One in-progress unit's figures for today."""

    unit: Unit
    code: str
    approved: Decimal = _ZERO
    spent: Decimal = _ZERO
    projected: Decimal = _ZERO
    reasons: list[str] = field(default_factory=list)
    to_send: list[Escalation] = field(default_factory=list)
    pm_email: str | None = None


# --- projections ----------------------------------------------------------------------------------


def unit_projection(
    s: Session, unit: Unit, *, today: date, settings: Settings
) -> tuple[date, Decimal]:
    """Projected finish and projected spend (cents) for ``unit``.

    The finish re-schedules the unit's open tasks (remaining hours, materials dates) from today,
    never before approval; with no open task it is the last day a task was done. Raises
    ``ValueError`` when the tasks cannot be scheduled.
    """
    tasks = _tasks(s, unit.id)
    open_tasks = [t for t in tasks if t.status != "done"]
    last_done = max((t.done_on for t in tasks if t.status == "done" and t.done_on), default=None)
    approved_on = unit.approved_on or today
    finish = project_finish(
        [ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready) for t in open_tasks],
        today,
        approved_on,
        last_done,
        WorkCalendar(settings.workdays, settings.holidays),
        settings.hours_per_day,
    )
    _, projected = _spend(s, unit.id)
    return finish, projected


def _spend(s: Session, unit_id: str) -> tuple[Decimal, Decimal]:
    """(spent, projected) over the unit's included approved and done lines, in cents."""
    lines = s.scalars(
        select(ScopeLine).where(
            ScopeLine.unit_id == unit_id,
            ScopeLine.included.is_(True),
            ScopeLine.status.in_(_LIVE_LINE),
        )
    ).all()
    actual: dict[str, Decimal] = {line.id: Decimal("0") for line in lines}
    if actual:
        for entry in s.scalars(select(CostEntry).where(CostEntry.scope_line_id.in_(actual))):
            actual[entry.scope_line_id] += entry.amount
    spent = sum(actual.values(), Decimal("0"))
    projected = sum(
        (
            actual[line.id] if line.status == "done" else max(actual[line.id], line.total)
            for line in lines
        ),
        Decimal("0"),
    )
    return to_money(spent), to_money(projected)


# --- the daily run --------------------------------------------------------------------------------


def daily_run(
    s: Session, *, today: date, notifier: Notifier, settings: Settings, holder: str
) -> DailySummary | None:
    """Run today's projections, escalations and summary once. ``None`` if already done or held.

    ``holder`` must be stable across retries of one run (the job id): a retry takes its own lock
    back, while any other holder is refused until the lock expires.
    """
    if not try_acquire(s, f"daily:{today.isoformat()}", holder, LOCK_TTL_S):
        return None
    if s.scalar(select(DailySummary.id).where(DailySummary.run_date == today)) is not None:
        return None

    units = sorted(s.scalars(select(Unit)), key=lambda u: (u.code, u.id))
    days = [
        _evaluate(s, u, today=today, settings=settings)
        for u in units
        if u.stage == Stage.IN_PROGRESS
    ]
    facts = _facts(s, units, days, today)
    highlights, watch = _highlights(facts, units, settings)
    body = _render(today, highlights, watch, facts)

    # Writes start here, after the model call.
    sends: list[tuple[str, str, str]] = []
    now = utcnow()
    for day in days:
        if day.pm_email is None:
            continue
        for e in day.to_send:
            _record_sent(s, day.unit.id, e, now)
            subject = ESCALATION_SUBJECT.format(code=day.code, kind=e.kind.value)
            sends.append((day.pm_email, subject, f"Unit {day.code}\n{e.message}"))
    summary = DailySummary(run_date=today, highlights=highlights, body=body)
    s.add(summary)
    s.flush()

    for email, subject, text in sends:
        notifier.send([email], subject, text)
    recipients = _summary_recipients(s)
    if recipients:
        notifier.send(recipients, SUMMARY_SUBJECT.format(date=today.isoformat()), body)
    log.info("daily run %s: %d escalation(s), summary to %d", today, len(sends), len(recipients))
    return summary


@register(DAILY_JOB_KIND)
def daily_run_job(s: Session, job: Job, ctx: WorkerContext) -> None:
    """Job handler: today's daily run, holding the lock as the job id. The worker commits."""
    daily_run(s, today=ctx.today(), notifier=ctx.notifier, settings=ctx.settings, holder=job.id)


def _evaluate(s: Session, unit: Unit, *, today: date, settings: Settings) -> _UnitDay:
    """Figures and escalations for one in-progress unit (reads only)."""
    day = _UnitDay(unit=unit, code=_code(unit.code))
    baseline = _latest_baseline(s, unit.id)
    day.spent, day.projected = _spend(s, unit.id)
    if baseline is None:
        day.reasons.append(FIGURES_UNAVAILABLE)
        return day
    day.approved = to_money(baseline.approved_budget)
    blocked = {
        t.id: t.blocked_since
        for t in _tasks(s, unit.id)
        if t.status == "blocked" and t.blocked_since is not None
    }
    try:
        finish, _ = unit_projection(s, unit, today=today, settings=settings)
        candidates = evaluate_unit(
            unit.id,
            today=today,
            planned_finish=baseline.planned_finish,
            projected_finish=finish,
            approved_budget=day.approved,
            projected_spend=day.projected,
            blocked_since=blocked,
            slip_alert_days=settings.slip_alert_days,
            overspend_alert_pct=settings.overspend_alert_pct,
            blocked_alert_days=settings.blocked_alert_days,
        )
    except ValueError:
        log.warning("daily run: unit %s figures could not be computed", unit.id)
        day.reasons.append(FIGURES_UNAVAILABLE)
        return day
    day.reasons.extend(dict.fromkeys(e.kind.value for e in candidates))
    day.to_send = filter_new(candidates, _last_sent(s, unit.id, baseline))
    pm = s.get(User, unit.pm_user_id) if unit.pm_user_id else None
    if pm is not None and pm.active:
        day.pm_email = pm.email
    return day


def _last_sent(
    s: Session, unit_id: str, baseline: Baseline
) -> dict[tuple[str, EscalationKind, str], Decimal]:
    """What was sent for the unit. Slip and overspend sent before the latest baseline are void:
    a re-baselined plan starts their dedup over."""
    out: dict[tuple[str, EscalationKind, str], Decimal] = {}
    for row in s.scalars(select(EscalationSent).where(EscalationSent.unit_id == unit_id)):
        try:
            kind = EscalationKind(row.kind)
        except ValueError:
            continue
        if kind in _KEYED_TO_BASELINE and row.sent_at < baseline.created_at:
            continue
        out[(row.unit_id, kind, row.key)] = row.magnitude
    return out


def _record_sent(s: Session, unit_id: str, e: Escalation, now: Any) -> None:
    magnitude = min(e.magnitude, _MAX_MAGNITUDE)
    row = s.scalar(
        select(EscalationSent).where(
            EscalationSent.unit_id == unit_id,
            EscalationSent.kind == e.kind.value,
            EscalationSent.key == e.key,
        )
    )
    if row is None:
        s.add(
            EscalationSent(
                unit_id=unit_id, kind=e.kind.value, key=e.key, magnitude=magnitude, sent_at=now
            )
        )
    else:
        row.magnitude, row.sent_at = magnitude, now


# --- the summary ----------------------------------------------------------------------------------


def _facts(
    s: Session, units: Sequence[Unit], days: Sequence[_UnitDay], today: date
) -> dict[str, Any]:
    """Everything the summary states, computed in code. Money is rendered as cent strings."""
    stages = Counter(u.stage for u in units)
    order = {stage.value: i for i, stage in enumerate(Stage)}
    by_stage = {k: stages[k] for k in sorted(stages, key=lambda k: (order.get(k, len(order)), k))}
    yesterday = today - timedelta(days=1)
    return {
        "run_date": today.isoformat(),
        "units_by_stage": by_stage,
        "in_progress_budget": {
            "approved": str(sum((d.approved for d in days), _ZERO)),
            "spent": str(sum((d.spent for d in days), _ZERO)),
            "projected": str(sum((d.projected for d in days), _ZERO)),
        },
        "at_risk_units": [{"code": d.code, "reasons": d.reasons} for d in days if d.reasons],
        "completed_yesterday": [_code(u.code) for u in units if u.completed_on == yesterday],
        "decisions_pending": {
            "approvals": _count(s, Approval, Approval.decision == "pending"),
            "draft_pos": _count(s, PurchaseOrder, PurchaseOrder.status == "draft"),
            "qa_reviews": _count(s, QaReport, QaReport.decision == "pending"),
        },
    }


def _highlights(
    facts: Mapping[str, Any], units: Sequence[Unit], settings: Settings
) -> tuple[str, list[str]]:
    """The model's paragraph and the watch codes that name real units; a fallback on failure."""
    parts = [
        types.Part(text="FACTS (JSON)\n" + json.dumps(facts, indent=1, ensure_ascii=False)),
    ]
    try:
        answer = asyncio.run(
            run_with_retry(
                lambda: build_summary_agent(settings.coordinator_model), parts, SummaryOutput
            )
        )
    except Exception as exc:  # any model, network or validation failure: send figures anyway
        log.warning("daily summary agent failed: %s", type(exc).__name__)
        return FALLBACK_HIGHLIGHTS, []
    highlights = clean_text(answer.highlights) or FALLBACK_HIGHLIGHTS
    known = {_code(u.code) for u in units}
    watch = [c for c in dict.fromkeys(clean_text(w) for w in answer.watch_units) if c in known]
    return highlights, watch


def _render(today: date, highlights: str, watch: Sequence[str], facts: Mapping[str, Any]) -> str:
    def section(title: str, rows: Sequence[str]) -> list[str]:
        return [title, *(f"  {r}" for r in rows or ["(none)"])]

    budget = facts["in_progress_budget"]
    pending = facts["decisions_pending"]
    lines = [f"Daily summary for {today.isoformat()}", "", highlights, ""]
    if watch:
        lines += [f"Watch: {', '.join(watch)}", ""]
    lines += section("Units by stage", [f"{k}: {v}" for k, v in facts["units_by_stage"].items()])
    lines += section(
        "Budget, units in progress",
        [
            f"Approved: {budget['approved']}",
            f"Spent: {budget['spent']}",
            f"Projected: {budget['projected']}",
        ],
    )
    lines += section(
        "At-risk units",
        [f"{u['code']}: {', '.join(u['reasons'])}" for u in facts["at_risk_units"]],
    )
    lines += section("Completed yesterday", facts["completed_yesterday"])
    lines += section(
        "Decisions pending",
        [
            f"Approvals pending: {pending['approvals']}",
            f"Draft POs: {pending['draft_pos']}",
            f"QA reviews pending: {pending['qa_reviews']}",
        ],
    )
    return "\n".join(lines) + "\n"


def _summary_recipients(s: Session) -> list[str]:
    users = s.scalars(select(User).where(User.active.is_(True)))
    return sorted(
        {
            u.email
            for u in users
            if isinstance(u.roles, list) and (AM_ROLE in u.roles or PM_ROLE in u.roles)
        }
    )


# --- small helpers --------------------------------------------------------------------------------


def _tasks(s: Session, unit_id: str) -> list[Task]:
    return sorted(s.scalars(select(Task).where(Task.unit_id == unit_id)), key=lambda t: t.id)


def _latest_baseline(s: Session, unit_id: str) -> Baseline | None:
    rows = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id))
    return max(rows, key=lambda b: b.version, default=None)


def _count(s: Session, model: Any, condition: Any) -> int:
    return int(s.scalar(select(func.count()).select_from(model).where(condition)) or 0)


def _code(code: str) -> str:
    """A unit code as shown in messages: one line, no control characters."""
    return clean_text(code) or "(no code)"
