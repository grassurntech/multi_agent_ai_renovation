"""The Coordinator's daily run: projections, PM escalations and the portfolio summary (§5.3).

Once a day (a named lock plus the ``daily_summaries`` row for the date) it:

1. projects each in-progress unit's finish (``project_finish`` over the open tasks) and spend
   (per approved line: the actual if the line is done, else ``max(actual, approved total)``);
2. evaluates the escalation rules and queues each new or worse escalation for the unit's PM, or,
   when the unit has no active PM, for every active admin (TD-015), recording it in
   ``escalations_sent``;
3. queues one portfolio summary for every active admin. Its figures are rendered
   here from the database; the model writes only the highlights paragraph.

Messages are **queued** in the outbox (``notify.outbox.queue_message``), one row per recipient, in
the same transaction as the summary row and the ``escalations_sent`` records. The worker sends
them after commit and retries them with backoff, so SMTP being down never fails the run, a failed
commit sends nothing, and a retried run never repeats a message (dedupe keys ``summary:<date>``
and ``esc:<unit>:<kind>:<key>:<magnitude>``).

Order of work (SQLite holds the write lock from the first flush until the worker commits): read
everything, call the model (with a timeout), then write and flush the summary, check that the job
still holds its claim (``before_send``), and queue last.

These functions flush but never commit, except ``try_acquire``, which commits the lock at once so
other workers see it; the lock survives a rollback of the run.
"""

import asyncio
import json
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from google.genai import types
from sqlalchemy import CursorResult, func, select, update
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
from reno_agents.jobs.queue import ClaimLost
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.notify.outbox import check_address, queue_message
from reno_agents.services.access import ADMIN, holds
from reno_agents.services.access import PM as PM_ROLE
from reno_agents.services.commissions import vendor_parts
from reno_agents.services.planning import clean_text
from reno_agents.services.task_links import unit_links
from reno_agents.services.vendor_summary import vendor_summary

log = logging.getLogger(__name__)

DAILY_JOB_KIND = "daily_run"
LOCK_TTL_S = 3600
FALLBACK_HIGHLIGHTS = "Summary text unavailable today; figures below are complete."
FIGURES_UNAVAILABLE = "figures unavailable"
FINISH_UNAVAILABLE = "finish unavailable"
# The model call must end well before the worker treats the job as stale (job_stale_after_s).
SUMMARY_TIMEOUT_S = 300.0
SUMMARY_SUBJECT = "[Reno] Daily summary {date}"
ESCALATION_SUBJECT = "[Reno] {code}: {kind}"
NO_PM_NOTE = "No active PM is assigned to this unit, so this goes to the admins."

_LIVE_LINE = ("approved", "done")
_VENDORS_SHOWN = 5
_ZERO = to_money(Decimal("0"))
# escalations_sent.magnitude holds at most 12 integer digits. Larger figures are capped before
# dedup too, so growth past the cap (which no real unit reaches) is not re-sent.
_MAX_MAGNITUDE = Decimal("999999999999")
_DESCRIPTION_SHOWN = 120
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
    to_send: list[tuple[Escalation, str]] = field(default_factory=list)  # (escalation, body)
    pm_email: str | None = None
    baseline_version: int = 0


# --- projections ----------------------------------------------------------------------------------


def unit_projection(
    s: Session, unit: Unit, *, today: date, settings: Settings
) -> tuple[date, Decimal]:
    """Projected finish and projected spend (cents) for ``unit``. See ``projected_finish``."""
    finish = projected_finish(s, unit, today=today, settings=settings)
    _, projected = unit_spend(s, unit.id)
    return finish, projected


def projected_finish(
    s: Session,
    unit: Unit,
    *,
    today: date,
    settings: Settings,
    tasks: Sequence[Task] | None = None,
) -> date:
    """The projected finish of ``unit``.

    It re-schedules the unit's open tasks (remaining hours, materials dates) from today, never
    before approval; with no open task it is the last day a task was done. Raises ``ValueError``
    when the tasks cannot be scheduled. Pass ``tasks`` when the caller has just read them.
    """
    tasks = _tasks(s, unit.id) if tasks is None else tasks
    open_tasks = [t for t in tasks if t.status != "done"]
    last_done = max((t.done_on for t in tasks if t.status == "done" and t.done_on), default=None)
    approved_on = unit.approved_on or today
    return project_finish(
        [ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready) for t in open_tasks],
        today,
        approved_on,
        last_done,
        WorkCalendar(settings.workdays, settings.holidays),
        settings.hours_per_day,
        unit_links(s, unit.id),
    )


def unit_spend(s: Session, unit_id: str) -> tuple[Decimal, Decimal]:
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
    vendor = vendor_parts(s, unit_id)
    projected = sum(
        (
            actual[line.id]
            if line.status == "done"
            else max(actual[line.id], _planned(line, vendor.get(line.id)))
            for line in lines
        ),
        Decimal("0"),
    )
    return to_money(spent), to_money(projected)


def _planned(line: ScopeLine, vendor_part: Decimal | None) -> Decimal:
    """What a line is expected to cost: its plan, with a vendor's figure in place of the labor it
    covers (or of the whole price, for supply and install)."""
    if vendor_part is None:
        return line.total
    return vendor_part if line.supply_install else line.materials + vendor_part


_spend = unit_spend


# --- the daily run --------------------------------------------------------------------------------


def daily_run(
    s: Session,
    *,
    today: date,
    settings: Settings,
    holder: str,
    before_send: Callable[[], None] | None = None,
) -> DailySummary | None:
    """Run ``today``'s projections, escalations and summary once. ``None`` if done or held.

    ``holder`` must be stable across retries of one run (the job id): a retry takes its own lock
    back, while any other holder is refused until the lock expires. ``before_send`` runs after the
    summary is flushed and before the first message is queued; the job handler uses it to confirm
    the job is still this worker's (it raises ``ClaimLost`` otherwise, and nothing is queued).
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
    # The model is told how many vendors have late or blocked work, never their names.
    troubled = [r.name for r in vendor_summary(s, today=today) if r.late_tasks or r.blocked_tasks]
    facts["vendors_late_or_blocked"] = len(troubled)
    highlights, watch = _highlights(facts, units, settings)
    body = _render(today, highlights, watch, facts, troubled)

    # Writes start here, after the model call.
    summary = DailySummary(run_date=today, highlights=highlights, body=body)
    s.add(summary)
    s.flush()
    if before_send is not None:
        before_send()

    recipients = _summary_recipients(s)
    queue_message(
        s,
        recipients,
        SUMMARY_SUBJECT.format(date=today.isoformat()),
        body,
        dedupe_key=f"summary:{today.isoformat()}",
    )
    queued = unrouted = 0
    now = utcnow()
    for day in days:
        to = [day.pm_email] if day.pm_email is not None else recipients  # the admins
        for e, text in day.to_send:
            if not to:
                unrouted += 1  # no PM and no admin: shown in the summary only
                continue
            if day.pm_email is None:
                text = f"{text}\n\n{NO_PM_NOTE}"
            queue_message(
                s,
                to,
                ESCALATION_SUBJECT.format(code=day.code, kind=e.kind.value),
                text,
                dedupe_key=_escalation_key(day, e),
            )
            _record_sent(s, day.unit.id, e, now)
            queued += 1
    s.flush()
    log.info(
        "daily run %s: %d escalation(s) queued, %d with no recipient, summary to %d",
        today,
        queued,
        unrouted,
        len(recipients),
    )
    return summary


def portfolio_facts(
    s: Session, today: date, settings: Settings, units: Sequence[Unit] | None = None
) -> dict[str, Any]:
    """The summary's figures for ``today`` without writing anything or calling a model.

    The same computation ``daily_run`` feeds the summary with (``_facts``): units by stage, the
    in-progress budget, at-risk units, yesterday's completions and pending decisions. The web
    dashboard shows it live. Reads only; money is rendered as cent strings.

    With ``units``, every figure, pending decisions included, counts only those units; without,
    all of them.
    """
    only = None if units is None else [u.id for u in units]
    units = sorted(
        s.scalars(select(Unit)) if units is None else units, key=lambda u: (u.code, u.id)
    )
    days = [
        _evaluate(s, u, today=today, settings=settings)
        for u in units
        if u.stage == Stage.IN_PROGRESS
    ]
    return _facts(s, units, days, today, only)


def _escalation_key(day: _UnitDay, e: Escalation) -> str:
    """``esc:<unit>:<kind>:<key>:<magnitude>``. Slip and overspend name the baseline in ``<key>``
    (``unit@v2``): a re-baselined plan starts their dedup over, even at the same magnitude."""
    key = e.key
    if e.kind in _KEYED_TO_BASELINE:
        key = f"{key}@v{day.baseline_version}"
    magnitude = f"{Decimal(e.magnitude).normalize():f}"  # 17, never 17.000000
    return f"esc:{day.unit.id}:{e.kind.value}:{key}:{magnitude}"


@register(DAILY_JOB_KIND)
def daily_run_job(s: Session, job: Job, ctx: WorkerContext) -> None:
    """Job handler: the daily run for ``payload["run_date"]`` (``YYYY-MM-DD``; default the local
    date), holding the lock as the job id. The worker commits."""
    run_date = _payload_run_date(job.payload) or ctx.today()
    attempts, locked_by = job.attempts, job.locked_by

    def still_claimed() -> None:
        # A no-op guarded write: it fails if the job was requeued as stale and re-claimed, and it
        # holds the job row (the whole database on SQLite) until the worker commits, so the job
        # cannot be re-claimed while messages go out.
        result = s.execute(
            update(Job)
            .where(
                Job.id == job.id,
                Job.status == "running",
                Job.attempts == attempts,
                Job.locked_by == locked_by,
            )
            .values(locked_by=locked_by)
        )
        if cast(CursorResult[Any], result).rowcount != 1:
            raise ClaimLost(f"job {job.id} is no longer held by this claim")

    daily_run(
        s,
        today=run_date,
        settings=ctx.settings,
        holder=job.id,
        before_send=still_claimed,
    )


def _payload_run_date(payload: Any) -> date | None:
    """``run_date`` from a job payload, or ``None`` when absent. Anything but ``YYYY-MM-DD``
    raises ``ValueError`` (the job fails rather than run for a date nobody asked for)."""
    raw = payload.get("run_date") if isinstance(payload, dict) else None
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) != 10:
        raise ValueError("job payload run_date must be YYYY-MM-DD")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError("job payload run_date must be YYYY-MM-DD") from None


def _evaluate(s: Session, unit: Unit, *, today: date, settings: Settings) -> _UnitDay:
    """Figures and escalations for one in-progress unit (reads only)."""
    day = _UnitDay(unit=unit, code=_code(unit.code))
    baseline = latest_baseline(s, unit.id)
    day.spent, day.projected = _spend(s, unit.id)
    if baseline is None:
        day.reasons.append(FIGURES_UNAVAILABLE)
        return day
    day.approved = to_money(baseline.approved_budget)
    day.baseline_version = baseline.version
    tasks = _tasks(s, unit.id)
    blocked = {
        t.id: t.blocked_since
        for t in tasks
        if t.status == "blocked" and t.blocked_since is not None
    }
    try:
        finish = projected_finish(s, unit, today=today, settings=settings, tasks=tasks)
    except ValueError:
        # The schedule cannot be computed; overspend and blocked still can (no slip is assumed).
        log.warning("daily run: unit %s finish could not be projected", unit.id)
        day.reasons.append(FINISH_UNAVAILABLE)
        finish = baseline.planned_finish
    try:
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
    candidates = [replace(e, magnitude=min(e.magnitude, _MAX_MAGNITUDE)) for e in candidates]
    day.reasons.extend(dict.fromkeys(e.kind.value for e in candidates))
    new = filter_new(candidates, _last_sent(s, unit.id, baseline))
    day.to_send = [(e, _escalation_body(s, day.code, e, tasks)) for e in new]
    pm = s.get(User, unit.pm_user_id) if unit.pm_user_id else None
    if pm is not None and holds(pm, PM_ROLE) and _deliverable([pm.email]):
        day.pm_email = pm.email
    return day


def _escalation_body(s: Session, code: str, e: Escalation, tasks: Sequence[Task]) -> str:
    """The PM's message: the unit code and the alert, naming the blocked work (never its id)."""
    if e.kind is not EscalationKind.BLOCKED:
        return f"Unit {code}\n{e.message}"
    task_key, _, since = e.key.rpartition("@")
    task = next((t for t in tasks if t.id.strip().casefold() == task_key), None)
    work = "A task"
    if task is not None:
        line = s.get(ScopeLine, task.scope_line_id)
        description = clean_text(line.description)[:_DESCRIPTION_SHOWN] if line else ""
        work = f"The {clean_text(task.trade)} task" + (f" ({description})" if description else "")
    return f"Unit {code}\n{work} has been blocked for {e.magnitude} days, since {since}."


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


def _record_sent(s: Session, unit_id: str, e: Escalation, now: datetime) -> None:
    magnitude = e.magnitude  # already capped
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
    s: Session,
    units: Sequence[Unit],
    days: Sequence[_UnitDay],
    today: date,
    only: Sequence[str] | None = None,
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
            "approvals": _count(s, Approval, Approval.decision == "pending", only),
            "draft_pos": _count(s, PurchaseOrder, PurchaseOrder.status == "draft", only),
            "qa_reviews": _count(s, QaReport, QaReport.decision == "pending", only),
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
        timeout = min(SUMMARY_TIMEOUT_S, settings.job_stale_after_s / 2)
        answer = asyncio.run(
            asyncio.wait_for(
                run_with_retry(
                    lambda: build_summary_agent(settings.coordinator_model), parts, SummaryOutput
                ),
                timeout,
            )
        )
    except Exception as exc:  # any model, network or validation failure: send figures anyway
        log.warning("daily summary agent failed: %s", type(exc).__name__)
        return FALLBACK_HIGHLIGHTS, []
    highlights = vet_highlights(clean_text(answer.highlights), facts) or FALLBACK_HIGHLIGHTS
    known = {_code(u.code) for u in units}
    watch = [c for c in dict.fromkeys(clean_text(w) for w in answer.watch_units) if c in known]
    return highlights, watch


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_LINKISH = re.compile(
    r"://|\bwww\b|@|\bmailto:|"
    r"\s[.\u3002]\s*[a-z]{2,}|"  # " .com"
    r"\bdot\b|\(dot\)|\[\.\]|\]\(|<\s*[a-z/!]",  # spelled-out dots, markdown links, tags
    re.IGNORECASE,
)
_ABBREVIATIONS = frozenset({"e.g", "i.e", "a.m", "p.m", "u.s", "vs"})  # plain prose, not links
_DOTTED = re.compile(r"\w[.\u3002\uff61\uff0e]\w")
_HAS_LETTER = re.compile(r"[^\W\d_]")
# Amounts written in words or grouped digits: the digit check alone would read "1 million" as 1.
_MAGNITUDE = re.compile(
    r"\b(?:hundred|thousand|million|billion|trillion|lakh|crore)s?\b|\d\s*(?:k|m|bn|mm)\b|"
    r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+",
    re.IGNORECASE,
)


def _domainish(sentence: str) -> bool:
    """A word with a dot between letters or digits and a letter somewhere in it: ``a.b``,
    ``login0.com``, ``evil.рф``, ``reno-login-1.com``. Plain numbers (``1,000.00``) have no
    letter and pass; a trailing full stop is not a dot between characters."""
    return any(
        _DOTTED.search(word)
        and _HAS_LETTER.search(word)
        and word.casefold().strip(".,;:!?)(\"'") not in _ABBREVIATIONS
        for word in sentence.split()
    )


_KNOWN_TLD = re.compile(
    r"[a-z]\.(?:com|org|net|io|co|us|uk|info|biz|app|dev|xyz|ly|me|gov|edu|ru|cn|tk|top|site|"
    r"online|link|click|ai|sh|shop|cc|to|gl|is|gd|tv|ws)\b",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_PERCENT = re.compile(r"\d\s*%")  # the facts hold no percentages: any the model writes is its own


def _numbers(text: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for token in _NUMBER.findall(text):
        try:
            out.add(Decimal(token.replace(",", "")))
        except ArithmeticError:
            continue
    return out


def vet_highlights(text: str, facts: Mapping[str, Any]) -> str:
    """The model's highlights, minus every sentence that carries a link or an address, or a number
    that is not in the facts. Email goes to every PM and asset manager, so what the model writes
    is held to what code computed: no sentence with a figure the facts don't state survives (the
    prompt asks for that too, but code is what enforces it). Spelled-out numbers can't be told
    from other words and are left to the prompt. Returns ``""`` when nothing is left."""
    # The run date is left out: its digits would let "12" or "2" through as if they were figures.
    allowed = _numbers(json.dumps({k: v for k, v in facts.items() if k != "run_date"}))
    text = unicodedata.normalize("NFKC", text)
    kept: list[str] = []
    for sentence in _SENTENCE_END.split(text):
        if _LINKISH.search(sentence) or _PERCENT.search(sentence) or _domainish(sentence):
            continue
        if _MAGNITUDE.search(sentence):
            continue
        if not _numbers(sentence) <= allowed:
            continue
        kept.append(sentence.strip())
    if len(kept) != len(_SENTENCE_END.split(text)):
        log.warning("daily summary highlights: dropped sentences with links or unknown figures")
    result = " ".join(k for k in kept if k)
    # A link split across a sentence break ("evil. com") passes sentence by sentence; read it as
    # one once the breaks are closed up, and trust nothing of the paragraph if it shows.
    if _KNOWN_TLD.search(re.sub(r"([.\u3002])\s+", r"\1", result)):
        log.warning("daily summary highlights: dropped, a link spans sentences")
        return ""
    return result


def _vendor_line(count: int, names: Sequence[str]) -> str:
    """ "Vendors with late or blocked tasks: 2 (A, B)": written by code, names on one line and cut
    short."""
    line = f"Vendors with late or blocked tasks: {count}"
    if not names:
        return line
    shown = [clean_text(n)[:60] for n in names[:_VENDORS_SHOWN]]
    more = f" and {len(names) - _VENDORS_SHOWN} more" if len(names) > _VENDORS_SHOWN else ""
    return f"{line} ({', '.join(shown)}{more})"


def _render(
    today: date,
    highlights: str,
    watch: Sequence[str],
    facts: Mapping[str, Any],
    vendors_troubled: Sequence[str] = (),
) -> str:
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
    lines += [_vendor_line(facts.get("vendors_late_or_blocked", 0), vendors_troubled), ""]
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
    """The admins: the summary covers every unit, which only they may all see."""
    return _active_with_role(s, ADMIN)


def _active_with_role(s: Session, role: str) -> list[str]:
    """Deliverable emails of active users holding ``role``, sorted."""
    users = s.scalars(select(User).where(User.active.is_(True)))
    return _deliverable(u.email for u in users if isinstance(u.roles, list) and role in u.roles)


def _deliverable(emails: Iterable[str]) -> list[str]:
    """The addresses the outbox accepts, sorted and unique. One user's odd address (it passed the
    user form but not ``check_address``) is skipped and counted in the log, never a reason for the
    whole run to fail."""
    good: set[str] = set()
    skipped = 0
    for email in emails:
        try:
            good.add(check_address(email))
        except ValueError:
            skipped += 1
    if skipped:
        log.warning(
            "daily run: %d recipient address(es) can't be emailed and were skipped", skipped
        )
    return sorted(good)


# --- small helpers --------------------------------------------------------------------------------


def _tasks(s: Session, unit_id: str) -> list[Task]:
    return sorted(s.scalars(select(Task).where(Task.unit_id == unit_id)), key=lambda t: t.id)


def latest_baseline(s: Session, unit_id: str) -> Baseline | None:
    rows = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id))
    return max(rows, key=lambda b: b.version, default=None)


def _count(s: Session, model: Any, condition: Any, only: Sequence[str] | None = None) -> int:
    """Rows matching ``condition``; with ``only``, those of these units."""
    if only is None:
        return int(s.scalar(select(func.count()).select_from(model).where(condition)) or 0)
    # Filtered here: one SQL variable per unit would run out on a large portfolio.
    wanted = set(only)
    return sum(
        1 for unit_id in s.scalars(select(model.unit_id).where(condition)) if unit_id in wanted
    )


def _code(code: str) -> str:
    """A unit code as shown in messages: one line, no control characters."""
    return clean_text(code) or "(no code)"
