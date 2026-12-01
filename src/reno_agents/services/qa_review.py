"""QA review: run the QA agent on a completed unit, store the QA report, and record the human
reviewer's pass/fail decision (design §5.4, plan Task 12).

The QA agent sees only records and media: the approved scope lines with their PM-recorded
installed item, the issues behind them, and the ``before`` then ``after`` media. It never sees
costs or the Coordinator's or Planner's notes and summaries.

Its answer is **reconciled** against the records before anything is stored, which is the security
boundary against text inside a photo that tries to steer the model:

- a verdict is kept only for an approved line id (written with any case or spacing); the first
  verdict per line wins; an approved line with no verdict is ``not_verifiable``;
- a photo result is kept only for an issue behind the approved scope; the first wins; a missing
  one is ``None`` (not verifiable);
- costs, recorded swaps, budget and timeline come from the records, and the result from
  ``qa_outcome``. The only stage change a run makes is ``QA_RUN`` (to ``qa_review``); only the
  human reviewer's ``decide_qa`` moves the unit on.

The model call and media IO happen before the first database write. Functions here flush but
never commit: the caller (or the job worker) owns the transaction.
"""

import asyncio
import logging
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TypeVar

from google.genai import types
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents.qa import QaAgentOutput, build_qa_agent
from reno_agents.agents.runtime import run_with_retry
from reno_agents.calc.money import to_money
from reno_agents.calc.qa_metrics import (
    budget_deviation,
    judge_lines,
    qa_outcome,
    timeline_deviation,
)
from reno_agents.calc.schedule import WorkCalendar
from reno_agents.config import Settings
from reno_agents.db.models import (
    Baseline,
    CostEntry,
    Issue,
    Job,
    Media,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, LineVerdict, QaResult, Stage
from reno_agents.domain.lifecycle import transition
from reno_agents.inventory.schema import InventoryItem
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.media import MediaRejected
from reno_agents.media.adapter import media_parts
from reno_agents.media.store import MediaStore
from reno_agents.reference import Reference
from reno_agents.services.coordination import DEFAULT_TRADE, MIN_TASK_HOURS, QA_JOB_KIND
from reno_agents.services.planning import clean_text
from reno_agents.services.units import apply_event

QA_REVIEWER_ROLE = "qa_reviewer"
UNASSIGNED_ROOM = "unassigned"
# Report decisions: ``pending`` until the reviewer decides (``passed`` / ``failed``). A re-run
# from ``qa_review`` marks the earlier pending report ``superseded``, so at most one is pending.
PENDING, PASSED, FAILED, SUPERSEDED = "pending", "passed", "failed", "superseded"
DESCRIPTION_MAX = 300
ROOM_MAX = 60
ITEM_TEXT_MAX = 120
NOTE_MAX = 400
SUMMARY_MAX = 1500
REVIEW_NOTE_MAX = 2000
REWORK_VERDICTS = frozenset(
    {LineVerdict.PARTIAL, LineVerdict.MISSING, LineVerdict.INSTALLED_MISMATCH}
)

_LIVE_LINE = ("approved", "done")

log = logging.getLogger(__name__)

V = TypeVar("V")


@dataclass(frozen=True)
class _Records:
    """What a QA run reads from the database, in a stable order."""

    unit: Unit
    lines: list[ScopeLine]  # approved (or done) included lines, change requests too
    issues: list[Issue]  # the issues behind those lines, in line order, each once
    before: list[Media]
    after: list[Media]


# --- the message ------------------------------------------------------------------------------


def qa_message(
    s: Session, store: MediaStore, unit_id: str, *, settings: Settings, ref: Reference
) -> list[types.Part]:
    """The QA agent's message: scope ``LINE`` rows, ``ISSUE`` rows, then the ``BEFORE`` media and
    the ``AFTER`` media (labelled parts from ``media_parts``, for ``settings.qa_model``).

    It carries no costs and no Coordinator or Planner notes or summaries. Media that can't be
    read is skipped and logged.
    """
    parts, _ = _message(s, store, _records(s, unit_id), settings=settings, ref=ref)
    return parts


def _records(s: Session, unit_id: str) -> _Records:
    unit = s.get(Unit, unit_id) if isinstance(unit_id, str) else None
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    lines = sorted(
        s.scalars(
            select(ScopeLine).where(
                ScopeLine.unit_id == unit_id,
                ScopeLine.included.is_(True),
                ScopeLine.status.in_(_LIVE_LINE),
            )
        ),
        key=lambda line: (line.created_at, line.id),
    )
    issue_ids = list(dict.fromkeys(line.issue_id for line in lines if line.issue_id is not None))
    found = (
        {i.id: i for i in s.scalars(select(Issue).where(Issue.id.in_(issue_ids)))}
        if issue_ids
        else {}
    )
    media = sorted(
        s.scalars(
            select(Media).where(Media.unit_id == unit_id, Media.phase.in_(("before", "after")))
        ),
        key=lambda m: (m.created_at, m.id),
    )
    return _Records(
        unit=unit,
        lines=lines,
        issues=[found[i] for i in issue_ids if i in found],
        before=[m for m in media if m.phase == "before"],
        after=[m for m in media if m.phase == "after"],
    )


def _message(
    s: Session, store: MediaStore, rec: _Records, *, settings: Settings, ref: Reference
) -> tuple[list[types.Part], int]:
    """The message parts and how many ``after`` media items made it in."""
    items = _known_items(ref)
    rooms = {issue.id: issue.room for issue in rec.issues}
    rows = [
        f"UNIT code={_text(rec.unit.code, 40)}",
        "Approved scope lines (LINE id | room | description | installed | planned primary):",
    ]
    for line in rec.lines:
        room = rooms.get(line.issue_id) if line.issue_id is not None else None
        installed = line.installed_sku or line.primary_sku
        rows.append(
            f"LINE {line.id} | {_text(room, ROOM_MAX) or UNASSIGNED_ROOM} | "
            f"{_text(line.description, DESCRIPTION_MAX)} | "
            f"installed: {_item_text(installed, items)} | "
            f"planned primary: {_item_text(line.primary_sku, items)}"
        )
    rows.append("Issues found before the work (ISSUE id | room | description):")
    rows.extend(
        f"ISSUE {issue.id} | {_text(issue.room, ROOM_MAX) or UNASSIGNED_ROOM} | "
        f"{_text(issue.description, DESCRIPTION_MAX)}"
        for issue in rec.issues
    )
    parts = [types.Part.from_text(text="\n".join(rows))]
    model = settings.qa_model
    before = _media(s, store, rec.before, model=model, settings=settings)
    after = _media(s, store, rec.after, model=model, settings=settings)
    for heading, chunks in (
        ("BEFORE media: photos and videos taken before the work.", before),
        ("AFTER media: photos and videos taken after the work.", after),
    ):
        parts.append(types.Part.from_text(text=heading if chunks else f"{heading} None."))
        parts.extend(p for chunk in chunks for p in chunk)
    return parts, len(after)


def _media(
    s: Session, store: MediaStore, media: Sequence[Media], *, model: str, settings: Settings
) -> list[list[types.Part]]:
    """Labelled parts per readable media item; unreadable ones are skipped and logged."""
    out = []
    for m in media:
        try:
            parts, _refs = media_parts(s, store, [m], model=model, settings=settings)
        except (MediaRejected, OSError) as exc:
            log.warning("QA skipped media id=%s: %s", m.id, type(exc).__name__)
            continue
        out.append(parts)
    return out


def _known_items(ref: Reference) -> dict[str, InventoryItem]:
    # Every item ever approved: an installed item keeps its name after its approval lapses.
    return {item.sku: item for item in ref.catalog.active(date.min)}


def _item_text(sku: str | None, items: Mapping[str, InventoryItem]) -> str:
    """Name, spec and grade of an item; never its cost or supplier."""
    if sku is None:
        return "none recorded (custom item to be procured)"
    item = items.get(sku)
    if item is None:
        return f"item {_text(sku, 40)} (not in the inventory)"
    return (
        f"{_text(item.item_name, ITEM_TEXT_MAX)}, {_text(item.spec, ITEM_TEXT_MAX)}, "
        f"grade {item.grade}"
    )


def _text(value: str | None, limit: int) -> str:
    """One line with no control characters or ``|`` column separators (no row or column can be
    forged), clipped to ``limit``."""
    return clean_text((value or "").replace("|", "/"))[:limit].strip()


# --- run --------------------------------------------------------------------------------------


def run_qa(
    s: Session, store: MediaStore, unit_id: str, *, settings: Settings, ref: Reference
) -> QaReport:
    """Run the QA agent on a ``complete`` unit (or re-run it in ``qa_review``) and store a
    pending ``QaReport``. The unit moves by ``QA_RUN`` to ``qa_review``, never further.

    Raises ``LookupError`` for an unknown unit; ``InvalidTransition`` if the stage doesn't allow
    a run; ``ValueError`` if the records can't support a report (no approved lines, no issues, no
    baseline, no completion date, a zero budget, or no usable ``after`` media). All of these are
    checked before any model call. ``AgentOutputError`` if the model's answer stays invalid.
    """
    rec = _records(s, unit_id)
    unit = rec.unit
    transition(Stage(unit.stage), Event.QA_RUN)  # fail fast, before any model spend
    if not rec.lines:
        raise ValueError("the unit has no approved scope lines to check")
    if not rec.issues:
        raise ValueError("the approved scope has no recorded issues to compare")
    baselines = sorted(
        s.scalars(select(Baseline).where(Baseline.unit_id == unit_id)), key=lambda b: b.version
    )
    if not baselines:
        raise ValueError("the unit has no baseline")
    if unit.completed_on is None:
        raise ValueError("the unit has no completion date")
    first, latest = baselines[0], baselines[-1]
    spent = _spent(s, unit_id)
    budget = budget_deviation(spent, latest.approved_budget)
    timeline = timeline_deviation(
        first.start_on,
        latest.planned_finish,
        unit.completed_on,
        WorkCalendar(settings.workdays, settings.holidays),
    )

    parts, after_count = _message(s, store, rec, settings=settings, ref=ref)
    if not after_count:
        raise ValueError("no usable after media")
    model = settings.qa_model
    answer = asyncio.run(run_with_retry(lambda: build_qa_agent(model), parts, QaAgentOutput))

    # --- reconcile: concrete collections only (TD-003), every id from the records ---
    line_ids = [line.id for line in rec.lines]
    issue_ids = [issue.id for issue in rec.issues]
    said, line_notes = _first_by_id(
        ((v.line_id, v.verdict, v.note) for v in answer.lines), line_ids
    )
    verdicts: dict[str, LineVerdict] = {
        i: said.get(i, LineVerdict.NOT_VERIFIABLE) for i in line_ids
    }
    photos_said, photo_notes = _first_by_id(
        ((p.issue_id, p.resolved_as_planned, p.note) for p in answer.photos), issue_ids
    )
    photo_results: dict[str, bool | None] = {i: photos_said.get(i) for i in issue_ids}
    approved_costs = {line.id: line.total for line in rec.lines}
    recorded_swaps = frozenset(
        line.id
        for line in rec.lines
        if line.installed_sku is not None and line.installed_sku != line.primary_sku
    )
    outcome = qa_outcome(
        approved_costs=approved_costs,
        verdicts=verdicts,
        recorded_issues=issue_ids,
        photo_results=photo_results,
        budget=budget,
        timeline=timeline,
        threshold=settings.qa_deviation_pct,
        recorded_swaps=recorded_swaps,
    )
    judged = {
        ln.line_id: ln.verdict for ln in judge_lines(approved_costs, verdicts, recorded_swaps)
    }

    # --- writes start here. apply_event locks the unit row and re-checks the stored stage. ---
    apply_event(s, unit_id, Event.QA_RUN, actor_id=None)
    for old in _reports(s, unit_id, decision=PENDING):
        old.decision = SUPERSEDED
    report = QaReport(
        unit_id=unit_id,
        result=outcome.result.value,
        flags=list(outcome.flags),
        scope_pct=outcome.scope,
        photo_pct=outcome.photo,
        budget_pct=outcome.budget,
        timeline_pct=outcome.timeline,
        not_verifiable=outcome.not_verifiable,
        photos_not_verifiable=outcome.photos_not_verifiable,
        not_verifiable_line_ids=list(outcome.not_verifiable_ids),
        budget_spent=spent,
        budget_approved=latest.approved_budget,
        planned_finish=latest.planned_finish,
        actual_finish=unit.completed_on,
        line_verdicts=[
            {
                "line_id": i,
                "verdict": judged[i].value,
                "model_verdict": said[i].value if i in said else None,
                "note": line_notes.get(i, ""),
            }
            for i in line_ids
        ],
        photo_results=[
            {
                "issue_id": i,
                "resolved_as_planned": photo_results[i],
                "note": photo_notes.get(i, ""),
            }
            for i in issue_ids
        ],
        summary=_text(answer.summary, SUMMARY_MAX),
        model=model,
        decision=PENDING,
    )
    s.add(report)
    s.flush()
    return report


@register(QA_JOB_KIND)
def qa_unit(s: Session, job: Job, ctx: WorkerContext) -> None:
    """Worker handler: QA ``job.unit_id`` (queued by ``mark_work_complete``). Never commits."""
    if job.unit_id is None:
        raise ValueError("a qa_unit job needs a unit")
    run_qa(s, ctx.store, job.unit_id, settings=ctx.settings, ref=ctx.reference(s))


def _spent(s: Session, unit_id: str) -> Decimal:
    amounts = s.scalars(
        select(CostEntry.amount)
        .join(ScopeLine, CostEntry.scope_line_id == ScopeLine.id)
        .where(ScopeLine.unit_id == unit_id)
    )
    return to_money(sum(amounts, Decimal("0")))


def _id_key(value: str) -> str:
    """Ids as a model may write them: any case, surrounding spaces, invisible characters."""
    text = unicodedata.normalize("NFKC", value)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return text.strip().casefold()


def _first_by_id(
    answers: Iterable[tuple[str, V, str]], known_ids: Sequence[str]
) -> tuple[dict[str, V], dict[str, str]]:
    """The first ``(id, value, note)`` per known id; unknown ids are ignored."""
    by_key = {_id_key(i): i for i in known_ids}
    values: dict[str, V] = {}
    notes: dict[str, str] = {}
    for raw_id, value, note in answers:
        known = by_key.get(_id_key(raw_id))
        if known is None or known in values:
            continue
        values[known] = value
        notes[known] = _text(note, NOTE_MAX)
    return values, notes


def _reports(s: Session, unit_id: str, *, decision: str) -> list[QaReport]:
    rows = s.scalars(
        select(QaReport).where(QaReport.unit_id == unit_id, QaReport.decision == decision)
    )
    return sorted(rows, key=lambda r: (r.created_at, r.id))


# --- the reviewer's decision ------------------------------------------------------------------


def decide_qa(
    s: Session,
    unit_id: str,
    *,
    reviewer_id: str,
    passed: bool,
    note: str | None,
    today: date,
) -> Stage:
    """The QA reviewer passes or fails the unit's pending QA report. Returns the new stage.

    The reviewer must be an active user with the ``qa_reviewer`` role who is neither the unit's
    PM nor the user who marked the work complete (``PermissionError``). Passing a report that is
    not a clean ``pass`` needs a written note (``ValueError``). Pass → ``ready_to_lease``.
    Fail → ``in_progress`` with one rework task per line judged partial, missing or installed
    mismatch (those lines reopen). ``InvalidTransition`` unless the unit is in ``qa_review``.
    """
    unit = s.get(Unit, unit_id) if isinstance(unit_id, str) else None
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    if not isinstance(passed, bool):
        raise TypeError("passed must be a bool")
    reviewer = _require_reviewer(s, unit, reviewer_id)
    event = Event.QA_PASSED if passed else Event.QA_FAILED
    transition(Stage(unit.stage), event)  # InvalidTransition before anything is written
    pending = _reports(s, unit_id, decision=PENDING)
    if not pending:
        raise ValueError("the unit has no pending QA report")
    report = pending[-1]
    if note is not None and not isinstance(note, str):
        raise ValueError("the review note must be text")
    review_note = (note or "").strip()
    if len(review_note) > REVIEW_NOTE_MAX:
        raise ValueError(f"the review note is longer than {REVIEW_NOTE_MAX} characters")
    if passed and report.result != QaResult.PASS_.value and not review_note:
        raise ValueError(f"passing a {report.result} QA report needs a written note")

    stage = apply_event(s, unit_id, event, actor_id=reviewer.id, note=review_note or None)
    if not passed:
        _add_rework(s, unit_id, report, today=today)
        unit.completed_on = None  # set again when the PM marks the rework complete
    report.decision = PASSED if passed else FAILED
    report.reviewer_id = reviewer.id
    report.review_note = review_note or None
    s.flush()
    return stage


def _require_reviewer(s: Session, unit: Unit, reviewer_id: str) -> User:
    user = s.get(User, reviewer_id) if isinstance(reviewer_id, str) else None
    if (
        user is None
        or not user.active
        or not isinstance(user.roles, list)
        or QA_REVIEWER_ROLE not in user.roles
    ):
        raise PermissionError("only an active QA reviewer can decide QA")
    completed_by = {
        e.actor_user_id
        for e in s.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == unit.id, StageEvent.event == Event.WORK_COMPLETED.value
            )
        )
    }
    if user.id == unit.pm_user_id or user.id in completed_by:
        raise PermissionError("the unit's PM cannot review its QA")
    return user


def _add_rework(s: Session, unit_id: str, report: QaReport, *, today: date) -> list[Task]:
    """One rework task per line the report judged partial, missing or installed mismatch.

    Trade and hours repeat the line's original tasks; the PM adjusts remaining hours as usual.
    """
    tasks = []
    for row in report.line_verdicts or []:
        try:
            verdict = LineVerdict(row["verdict"])
        except (KeyError, TypeError, ValueError):
            continue
        if verdict not in REWORK_VERDICTS:
            continue
        line = s.get(ScopeLine, row.get("line_id"))
        if line is None or line.unit_id != unit_id or line.status not in _LIVE_LINE:
            continue
        original = sorted(
            s.scalars(select(Task).where(Task.scope_line_id == line.id, Task.rework.is_(False))),
            key=lambda t: (t.planned_start, t.id),
        )
        hours = max(MIN_TASK_HOURS, sum((t.hours for t in original), Decimal("0")))
        task = Task(
            unit_id=unit_id,
            scope_line_id=line.id,
            trade=original[0].trade if original else DEFAULT_TRADE,
            hours=hours,
            remaining_hours=hours,
            status="not_started",
            planned_start=today,
            planned_finish=today,
            materials_ready=None,
            rework=True,
        )
        s.add(task)
        line.status = "approved"
        tasks.append(task)
    return tasks
