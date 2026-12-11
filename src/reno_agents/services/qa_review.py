"""QA review: run the QA agent on a completed unit, store the QA report, and record the human
reviewer's pass/fail decision (design §5.4, plan Task 12; batching and fixes, phase 3 Task 6).

The QA agent sees only records and media: the approved scope lines with their PM-recorded
installed item, the issues behind them, and the ``before`` then ``after`` media. It never sees
costs or the Coordinator's or Planner's notes and summaries. Free text in a row is one line with
no column separator, field labels in it are neutralised (``installed:`` becomes ``installed -``)
and money-like amounts become ``[amount]`` (ADV2-M1, TD-016).

**Batches (TD-015).** The media is grouped by room and packed into batches within
``batch_max_items`` / ``batch_max_mb`` (measured on the bytes actually sent). A room is never
split unless it alone is over a limit; then each part keeps a share of its ``before`` and its
``after`` media. Each batch carries only the LINE/ISSUE rows of its rooms; rows with no room, or
whose room has no media, go in the first batch, with any media that has no room or whose room
has no rows. If that media cannot share a batch it gets a batch of its own with every row, so it
is never dropped. Such a batch has no room context, so its answers only fill gaps: they never
outrank a verifiable answer from a room's batch, and among themselves the worst wins. The model
is called once per batch, sequentially. A unit that fits one batch gets exactly the unbatched
message (``qa_message``).

Every answer is **reconciled** against the records before anything is stored, which is the
security boundary against text inside a photo that tries to steer the model:

- a verdict is kept only for an approved line id of *that batch* (written with any case or
  spacing); the first verdict per line in a batch wins; an approved line with no verdict is
  ``not_verifiable``;
- a photo result is kept only for an issue of that batch; the first wins; a missing one is
  ``None`` (not verifiable);
- a verdict, photo result or summary counts only from a call that carried ``after`` media able to
  show it (media of the row's room, or media with no room), whatever the model claimed;
- when a line or issue sits in several batches (a split room), a verifiable answer beats "not
  verifiable" and the worst one wins (``missing`` over ``partial`` over ``installed_mismatch``
  over ``done_different_item`` over ``done_as_specified``; ``False`` over ``True``), so the
  reviewer sees the most cautious reading;
- costs, recorded swaps, budget and timeline come from the records, and the result from
  ``qa_outcome``. The only stage change a run makes is ``QA_RUN`` (to ``qa_review``); only the
  human reviewer's ``decide_qa`` moves the unit on.

The model calls and media IO happen before the first database write. Functions here flush but
never commit: the caller (or the job worker) owns the transaction.
"""

import asyncio
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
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
from reno_agents.calc.schedule import ScheduleTask, WorkCalendar, build_schedule
from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import (
    Activity,
    Approval,
    Baseline,
    CostEntry,
    Issue,
    Job,
    Media,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, LineVerdict, QaResult, Stage
from reno_agents.domain.errors import RunTooLarge
from reno_agents.domain.lifecycle import InvalidTransition, transition
from reno_agents.inventory.schema import InventoryItem
from reno_agents.jobs.queue import enqueue
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.media import MB, MediaRejected
from reno_agents.media.adapter import media_parts, room_chunks
from reno_agents.media.intake import normalize_room
from reno_agents.media.store import MediaStore
from reno_agents.reference import Reference
from reno_agents.services import commissions
from reno_agents.services.access import is_pm, is_reviewer
from reno_agents.services.activity import PEOPLE_CHANGED, log_activity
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
# A review note counts as written only with this many visible characters (ADV2-L1).
REVIEW_NOTE_MIN_VISIBLE = 3
RERUN_ACTION = "qa_rerun_requested"
REWORK_VERDICTS = frozenset(
    {LineVerdict.PARTIAL, LineVerdict.MISSING, LineVerdict.INSTALLED_MISMATCH}
)

_LIVE_LINE = ("approved", "done")
# Merging a line or issue judged in several batches: the higher rank wins.
_VERDICT_RANK = {
    LineVerdict.NOT_VERIFIABLE: 0,
    LineVerdict.DONE_AS_SPECIFIED: 1,
    LineVerdict.DONE_DIFFERENT_ITEM: 2,
    LineVerdict.INSTALLED_MISMATCH: 3,
    LineVerdict.PARTIAL: 4,
    LineVerdict.MISSING: 5,
}
# Field labels of a LINE row, and the media label, typed inside free text (ADV2-M1 residual).
_FIELD_LABEL = re.compile(r"(installed|planned[\s_-]*primary|media[\s_-]*id)\s*[:=]", re.IGNORECASE)
_CURRENCY_SIGN = r"[$€£¥₹₩₽¢]"
_CURRENCY_CODE = r"(?:usd|us\$|eur|gbp|cad|aud|nzd|chf|jpy|inr)"
_CURRENCY_WORD = r"(?:dollars?|bucks|euros?|cents?|usd|eur|gbp|cad|aud)"
# A number with two decimals followed by one of these is a measurement (12.50 sq ft), not money.
_MEASURE = r"(?:sq|sf|ft|foot|inch|inches|mm|cm|lf|lb|lbs|oz|gal|gallons?|kg)\b"
_NUMBER = r"\d[\d,]*(?:\.\d+)?(?:\s?[km]\b)?"
# Money-like amounts in free text (TD-016): a currency sign or code next to a number, a number
# followed by a currency word, or a number with exactly two decimals (300.00).
_MONEY = re.compile(
    rf"{_CURRENCY_SIGN}\s*{_NUMBER}"
    rf"|\b{_CURRENCY_CODE}\s*{_NUMBER}"
    rf"|{_NUMBER}\s*{_CURRENCY_WORD}\b"
    rf"|\b\d[\d,]*\.\d\d\b(?!\s*{_MEASURE})"
    rf"|{_CURRENCY_SIGN}",
    re.IGNORECASE,
)
# Characters that draw nothing but are not whitespace, control or format characters.
_BLANK_GLYPHS = frozenset("\u115f\u1160\u17b4\u17b5\u2800\u3164\uffa0")

log = logging.getLogger(__name__)

V = TypeVar("V")


class QaChanged(InvalidTransition):
    """The unit or its pending QA report is not what the caller saw or needs (HTTP 409)."""

    def __init__(self, stage: Stage, event: Event, message: str) -> None:
        super().__init__(stage, event)
        self.args = (message,)


@dataclass(frozen=True)
class _Records:
    """What a QA run reads from the database, in a stable order."""

    unit: Unit
    lines: list[ScopeLine]  # approved (or done) included lines, change requests too
    issues: list[Issue]  # the issues behind those lines, in line order, each once
    before: list[Media]
    after: list[Media]

    def line_room(self, line: ScopeLine) -> str | None:
        """The line's own room (change requests), else its issue's."""
        if line.room:
            return line.room
        issue = next((i for i in self.issues if i.id == line.issue_id), None)
        return issue.room if issue is not None else None


@dataclass
class _Batch:
    """One model call: some rooms' rows and media. Ids are in record order."""

    line_ids: list[str] = field(default_factory=list)
    issue_ids: list[str] = field(default_factory=list)
    media: list[Media] = field(default_factory=list)
    # Media no room could claim, judged against every row: its answers only fill gaps.
    supporting: bool = False


# --- the message ------------------------------------------------------------------------------


def qa_message(
    s: Session, store: MediaStore, unit_id: str, *, settings: Settings, ref: Reference
) -> list[types.Part]:
    """The whole unit's QA message: scope ``LINE`` rows, ``ISSUE`` rows, then the ``BEFORE``
    media and the ``AFTER`` media (labelled parts from ``media_parts``, for
    ``settings.qa_model``). This is what a unit that fits one batch is sent.

    It carries no costs and no Coordinator or Planner notes or summaries. Media that can't be
    read is skipped and logged.
    """
    rec = _records(s, unit_id)
    parts = _media(s, store, [*rec.before, *rec.after], model=settings.qa_model, settings=settings)
    whole = _Batch(
        line_ids=[line.id for line in rec.lines],
        issue_ids=[issue.id for issue in rec.issues],
        media=[m for m in (*rec.before, *rec.after) if m.id in parts],
    )
    return _batch_message(rec, whole, parts, ref=ref, number=1, total=1)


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


def _batch_message(
    rec: _Records,
    batch: _Batch,
    parts: Mapping[str, list[types.Part]],
    *,
    ref: Reference,
    number: int,
    total: int,
) -> list[types.Part]:
    """One batch's message. With a single batch it is the unbatched message."""
    items = _known_items(ref)
    line_ids, issue_ids = set(batch.line_ids), set(batch.issue_ids)
    rows = [f"UNIT code={_text(rec.unit.code, 40)}"]
    if total > 1:
        rows.append(
            f"Batch {number} of {total}: the rows and media of some rooms. Judge only the LINE "
            "and ISSUE rows listed here."
        )
    rows.append(
        "Approved scope lines (LINE id | room | description | installed | planned primary):"
    )
    for line in rec.lines:
        if line.id not in line_ids:
            continue
        if line.supply_install:  # no catalog item to name
            installed = "supplied and installed by the contractor"
        else:
            installed = _item_text(line.installed_sku or line.primary_sku, items)
        rows.append(
            f"LINE {line.id} | {_free_text(rec.line_room(line), ROOM_MAX) or UNASSIGNED_ROOM} | "
            f"{_free_text(line.description, DESCRIPTION_MAX)} | "
            f"installed: {installed} | "
            f"planned primary: {_item_text(line.primary_sku, items)}"
        )
    rows.append("Issues found before the work (ISSUE id | room | description):")
    rows.extend(
        f"ISSUE {issue.id} | {_free_text(issue.room, ROOM_MAX) or UNASSIGNED_ROOM} | "
        f"{_free_text(issue.description, DESCRIPTION_MAX)}"
        for issue in rec.issues
        if issue.id in issue_ids
    )
    message = [types.Part.from_text(text="\n".join(rows))]
    for phase, heading in (
        ("before", "BEFORE media: photos and videos taken before the work."),
        ("after", "AFTER media: photos and videos taken after the work."),
    ):
        chunks = [parts[m.id] for m in batch.media if m.phase == phase and m.id in parts]
        message.append(types.Part.from_text(text=heading if chunks else f"{heading} None."))
        message.extend(p for chunk in chunks for p in chunk)
    return message


def _media(
    s: Session, store: MediaStore, media: Sequence[Media], *, model: str, settings: Settings
) -> dict[str, list[types.Part]]:
    """Labelled parts per readable media item; unreadable ones are skipped and logged."""
    out: dict[str, list[types.Part]] = {}
    for m in media:
        try:
            parts, _refs = media_parts(s, store, [m], model=model, settings=settings)
        except (MediaRejected, OSError) as exc:
            log.warning("QA skipped media id=%s: %s", m.id, type(exc).__name__)
            continue
        out[m.id] = parts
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
    """One line with no control characters, no ``|`` column separators (no row or column can be
    forged) and no field labels, clipped to ``limit``."""
    text = unicodedata.normalize("NFKC", clean_text(value or ""))
    text = _FIELD_LABEL.sub(lambda m: f"{m.group(1)} -", text)
    return clean_text(text.replace("|", "/"))[:limit].strip()


def _free_text(value: str | None, limit: int) -> str:
    """Typed or model-written text (rooms, descriptions): ``_text`` with money-like amounts
    replaced by ``[amount]``, so a price typed into a description never reaches the model."""
    text = unicodedata.normalize("NFKC", clean_text(value or ""))
    return _text(_MONEY.sub("[amount]", text), limit)


# --- batches ----------------------------------------------------------------------------------


def _room_key(room: str | None) -> str | None:
    return normalize_room(room)


def _row_room(room: str | None) -> str:
    """The room whose ``after`` media a row is judged on. A change line stored before migration
    0003 has no room: like ``mark_work_complete``, it is judged on ``Other``."""
    return _room_key(room) or "Other"


def _judgeable(
    ids: Iterable[str], rooms: Mapping[str, str], after_rooms: set[str | None]
) -> list[str]:
    """The rows of one call that it can judge, given the rooms of the after media it carried
    (``None``: media with no room, which may show any row)."""
    return [i for i in ids if None in after_rooms or rooms[i] in after_rooms]


def _plan_batches(
    rec: _Records, media: Sequence[Media], sizes: Mapping[str, int], settings: Settings
) -> list[_Batch]:
    """Pack the rooms' rows and media into batches (see the module docstring)."""
    max_items, max_bytes = settings.batch_max_items, settings.batch_max_mb * MB
    line_rooms = {line.id: _row_room(rec.line_room(line)) for line in rec.lines}
    issue_rooms = {issue.id: _row_room(issue.room) for issue in rec.issues}
    media_rooms = {m.id: _room_key(m.room) for m in media}
    row_rooms = list(dict.fromkeys([*line_rooms.values(), *issue_rooms.values()]))
    rooms = [r for r in row_rooms if r in set(media_rooms.values())]

    def group(key: str | None) -> str | None:
        return key if key in rooms else None  # None: the unassigned group

    groups: dict[str | None, _Batch] = {room: _Batch() for room in [None, *rooms]}
    for line in rec.lines:
        groups[group(line_rooms[line.id])].line_ids.append(line.id)
    for issue in rec.issues:
        groups[group(issue_rooms[issue.id])].issue_ids.append(issue.id)
    for m in media:
        groups[group(media_rooms[m.id])].media.append(m)

    def fits(items: Sequence[Media]) -> bool:
        return len(items) <= max_items and sum(sizes[m.id] for m in items) <= max_bytes

    batches: list[_Batch] = []
    open_batch: _Batch | None = None  # the last batch, while more rooms may join it
    stray = _Batch()  # rows with no media to go with them: they join the first batch
    for g in groups.values():
        chunks = room_chunks(g.media, fits)
        if not chunks:
            stray.line_ids += g.line_ids
            stray.issue_ids += g.issue_ids
            continue
        if len(chunks) == 1 and open_batch is not None and fits([*open_batch.media, *g.media]):
            open_batch.line_ids += g.line_ids
            open_batch.issue_ids += g.issue_ids
            open_batch.media += g.media
            continue
        for chunk in chunks:
            batches.append(_Batch(list(g.line_ids), list(g.issue_ids), chunk))
        open_batch = batches[-1] if len(chunks) == 1 else None
    if batches:
        batches[0].line_ids += stray.line_ids
        batches[0].issue_ids += stray.issue_ids
    for b in batches:
        if not (b.line_ids or b.issue_ids):  # media no room can claim: judge it against every row
            b.line_ids = [line.id for line in rec.lines]
            b.issue_ids = [issue.id for issue in rec.issues]
            b.supporting = True
    kept = batches
    for b in kept:  # rows and media in record order within each batch
        b.line_ids.sort(key=[line.id for line in rec.lines].index)
        b.issue_ids.sort(key=[issue.id for issue in rec.issues].index)
        b.media.sort(key=lambda m: (m.phase != "before", m.created_at, m.id))
    return kept


def _inline_bytes(parts: Iterable[types.Part]) -> int:
    return sum(len(p.inline_data.data or b"") for p in parts if p.inline_data is not None)


# --- run --------------------------------------------------------------------------------------


def run_qa(
    s: Session, store: MediaStore, unit_id: str, *, settings: Settings, ref: Reference
) -> QaReport:
    """Run the QA agent on a ``complete`` unit (or re-run it in ``qa_review``) and store a
    pending ``QaReport``. The unit moves by ``QA_RUN`` to ``qa_review``, never further.

    The media is sent in batches by room (see the module docstring), one model call per batch.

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

    model = settings.qa_model
    # Cost limits that can be judged before any media is decoded: the files per phase, and the
    # fewest batches that many files could possibly make.
    for phase, held in (("before", len(rec.before)), ("after", len(rec.after))):
        if held > settings.max_media_per_unit_phase:  # only data written around the upload limit
            raise RunTooLarge(
                f"this unit has {held} {phase} files, over the limit of "
                f"{settings.max_media_per_unit_phase} (an admin can raise "
                "RENO_MAX_MEDIA_PER_UNIT_PHASE)"
            )
    fewest = -(-(len(rec.before) + len(rec.after)) // settings.batch_max_items)
    if fewest > settings.max_batches_per_run:
        raise RunTooLarge(
            f"this unit's media needs at least {fewest} QA model batches, over the limit of "
            f"{settings.max_batches_per_run} per run "
            "(an admin can raise RENO_MAX_BATCHES_PER_RUN)"
        )
    # First pass: how big is each readable item as model parts? One item is held at a time and
    # released, so memory does not grow with the unit's media; the parts are built again, a batch
    # at a time, when that batch is sent.
    sizes: dict[str, int] = {}
    for m in (*rec.before, *rec.after):
        built = _media(s, store, [m], model=model, settings=settings)
        if m.id in built:
            sizes[m.id] = _inline_bytes(built[m.id])
        del built
    if not any(m.id in sizes for m in rec.after):
        raise ValueError("no usable after media")
    usable = [m for m in (*rec.before, *rec.after) if m.id in sizes]
    batches = _plan_batches(rec, usable, sizes, settings)
    if len(batches) > settings.max_batches_per_run:  # a cost limit, checked before any model call
        raise RunTooLarge(
            f"this unit's media needs {len(batches)} QA model batches, over the limit of "
            f"{settings.max_batches_per_run} per run "
            "(an admin can raise RENO_MAX_BATCHES_PER_RUN), or use fewer or smaller files"
        )
    answers, shown = asyncio.run(_ask(s, store, model, settings, rec, batches, ref))
    # Rooms that have after media on record, none of which reached the model (unreadable, or gone
    # between the two passes): nothing in them can count as verified, whatever the model said.
    reached = set().union(*shown)
    unseen = {_room_key(m.room) for m in rec.after} - {
        _room_key(m.room) for m in rec.after if m.id in reached
    }
    line_rooms = {line.id: _row_room(rec.line_room(line)) for line in rec.lines}
    issue_rooms = {issue.id: _row_room(issue.room) for issue in rec.issues}

    # --- reconcile: concrete collections only (TD-003), every id from the records ---
    line_ids = [line.id for line in rec.lines]
    issue_ids = [issue.id for issue in rec.issues]
    said: dict[str, LineVerdict] = {}
    line_notes: dict[str, str] = {}
    photos_said: dict[str, bool | None] = {}
    photo_notes: dict[str, str] = {}
    weak_lines: set[str] = set()
    weak_photos: set[str] = set()
    summaries: list[str] = []
    for batch, answer, sent in zip(batches, answers, shown, strict=True):
        # A call can only judge a row it had after media for: the row's room, or media with no
        # room. A part of a split room, or a batch of spare files, may hold ``before`` media only.
        after_rooms = {
            _room_key(m.room) for m in batch.media if m.phase == "after" and m.id in sent
        }
        if after_rooms:
            summaries.append(answer.summary)
        got, notes = _first_by_id(
            ((v.line_id, v.verdict, v.note) for v in answer.lines),
            _judgeable(batch.line_ids, line_rooms, after_rooms),
        )
        _keep_worst(
            said, line_notes, weak_lines, got, notes, _VERDICT_RANK.__getitem__, batch.supporting
        )
        got_photos, notes = _first_by_id(
            ((p.issue_id, p.resolved_as_planned, p.note) for p in answer.photos),
            _judgeable(batch.issue_ids, issue_rooms, after_rooms),
        )
        _keep_worst(
            photos_said, photo_notes, weak_photos, got_photos, notes, _photo_rank, batch.supporting
        )
    blind_lines = {i for i, room in line_rooms.items() if room in unseen}
    blind_issues = {i for i, room in issue_rooms.items() if room in unseen}
    verdicts: dict[str, LineVerdict] = {
        i: LineVerdict.NOT_VERIFIABLE
        if i in blind_lines
        else said.get(i, LineVerdict.NOT_VERIFIABLE)
        for i in line_ids
    }
    photo_results: dict[str, bool | None] = {
        i: None if i in blind_issues else photos_said.get(i) for i in issue_ids
    }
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
    summary = " ".join(t for t in (_text(text, SUMMARY_MAX) for text in summaries) if t)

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
        summary=summary[:SUMMARY_MAX].strip(),
        model=model,
        decision=PENDING,
    )
    s.add(report)
    s.flush()
    return report


async def _ask(
    s: Session,
    store: MediaStore,
    model: str,
    settings: Settings,
    rec: _Records,
    batches: list[_Batch],
    ref: Reference,
) -> tuple[list[QaAgentOutput], list[set[str]]]:
    """One answer per batch, and per batch the ids of the media in that call. Sequential on
    purpose: one unit's batches shouldn't burst a provider's rate limit, and only one batch of
    media is held as model parts at a time."""
    out: list[QaAgentOutput] = []
    shown: list[set[str]] = []
    for n, batch in enumerate(batches, start=1):
        parts = _media(s, store, batch.media, model=model, settings=settings)
        shown.append(set(parts))
        message = _batch_message(rec, batch, parts, ref=ref, number=n, total=len(batches))
        del parts
        out.append(await run_with_retry(lambda: build_qa_agent(model), message, QaAgentOutput))
    return out, shown


def _photo_rank(value: bool | None) -> int:
    return 0 if value is None else 1 if value else 2


def _keep_worst(
    values: dict[str, V],
    notes: dict[str, str],
    weak: set[str],
    got: Mapping[str, V],
    got_notes: Mapping[str, str],
    rank: Callable[[V], int],
    supporting: bool,
) -> None:
    """Merge one batch's answers: a new id is kept; a repeated one only if it ranks higher.

    A supporting batch (media no room could claim) only fills gaps: its answer is kept when no
    room batch has given a verifiable one, and marked ``weak``. Between supporting batches the
    higher rank wins, like between room batches. A room batch's verifiable answer replaces a weak
    one, whatever its rank.
    """
    for key, value in got.items():
        if key not in values:
            take = True
        elif supporting:
            fills = rank(values[key]) == 0 and rank(value) > 0
            take = fills or (key in weak and rank(value) > rank(values[key]))
        elif key in weak:
            take = rank(value) > 0
        else:
            take = rank(value) > rank(values[key])
        if take:
            values[key] = value
            notes[key] = got_notes[key]
            weak.discard(key)
            if supporting:
                weak.add(key)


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
    report_id: str,
    reviewer_id: str,
    passed: bool,
    note: str | None,
    today: date,
    settings: Settings,
    ref: Reference,
) -> Stage:
    """The QA reviewer passes or fails the pending QA report ``report_id``. Returns the new stage.

    The unit row is locked before the reports are read. ``report_id`` must name the unit's
    pending report, the one the reviewer looked at; if a re-run superseded it, or it names
    anything else, ``QaChanged`` (an ``InvalidTransition``: "the QA report changed; reload").

    The reviewer must be an active user with the ``qa_reviewer`` role who is neither the unit's
    PM nor the user who marked the work complete (``PermissionError``). Passing a report that is
    not a clean ``pass`` needs a written note, with at least 3 visible characters
    (``ValueError``). Pass → ``ready_to_lease``. Fail → ``in_progress`` with one rework task per
    line judged partial, missing or installed mismatch (those lines reopen), scheduled from
    ``today`` with the line item's lead time (``settings`` for the calendar, ``ref`` for the
    items). ``InvalidTransition`` unless the unit is in ``qa_review``.
    """
    unit = _locked_unit(s, unit_id)
    if not isinstance(passed, bool):
        raise TypeError("passed must be a bool")
    reviewer = _require_reviewer(s, unit, reviewer_id)
    event = Event.QA_PASSED if passed else Event.QA_FAILED
    transition(Stage(unit.stage), event)  # InvalidTransition before anything is written
    pending = _reports(s, unit_id, decision=PENDING)
    if not pending:
        raise QaChanged(Stage(unit.stage), event, "the QA report changed; reload")
    report = pending[-1]
    if not isinstance(report_id, str) or report_id != report.id:
        raise QaChanged(Stage(unit.stage), event, "the QA report changed; reload")
    if note is not None and not isinstance(note, str):
        raise ValueError("the review note must be text")
    review_note = (note or "").strip()
    if len(review_note) > REVIEW_NOTE_MAX:
        raise ValueError(f"the review note is longer than {REVIEW_NOTE_MAX} characters")
    visible = _visible_chars(review_note)
    if passed and report.result != QaResult.PASS_.value and visible < REVIEW_NOTE_MIN_VISIBLE:
        raise ValueError(
            f"passing a {report.result} QA report needs a written note "
            f"(at least {REVIEW_NOTE_MIN_VISIBLE} visible characters)"
        )
    rework = (
        [] if passed else _plan_rework(s, unit_id, report, today=today, settings=settings, ref=ref)
    )

    stage = apply_event(s, unit_id, event, actor_id=reviewer.id, note=review_note or None)
    for task, line in rework:
        s.add(task)
        line.status = "approved"
    if not passed:
        unit.completed_on = None  # set again when the PM marks the rework complete
    report.decision = PASSED if passed else FAILED
    report.reviewer_id = reviewer.id
    report.review_note = review_note if visible else None
    s.flush()
    return stage


def request_qa_rerun(s: Session, unit_id: str, *, actor_id: str) -> Job:
    """Queue a QA re-run (``qa_unit`` job) for a unit in ``qa_review``. Returns the job.

    The actor must be the unit's PM or its QA reviewer (``PermissionError``). The unit
    must be in ``qa_review`` (``QaChanged``, an ``InvalidTransition``). A re-run already queued or
    running is returned instead of a second one. Each request is logged as activity. The run
    supersedes the pending report; the reviewer then decides on the new one.
    """
    unit = _locked_unit(s, unit_id)  # a request racing a decision sees the stage after it
    user = s.get(User, actor_id) if isinstance(actor_id, str) and actor_id else None
    if user is None or not (is_reviewer(unit, user) or is_pm(unit, user)):
        raise PermissionError("only the unit's PM or a QA reviewer can request a QA re-run")
    if unit.stage != Stage.QA_REVIEW.value:
        raise QaChanged(
            Stage(unit.stage),
            Event.QA_RUN,
            f"a QA re-run needs the unit in qa_review (stage is {unit.stage})",
        )
    job = enqueue(s, QA_JOB_KIND, unit_id=unit_id, payload={"requested_by": user.id})
    log_activity(s, unit_id, actor_id=user.id, action=RERUN_ACTION, detail={"job_id": job.id})
    s.flush()
    return job


def _locked_unit(s: Session, unit_id: str) -> Unit:
    """The unit row, locked (``SELECT … FOR UPDATE``; SQLite takes its write lock instead, see
    ``db.base.make_engine``) and re-read."""
    unit = (
        s.scalars(
            select(Unit)
            .where(Unit.id == unit_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        if isinstance(unit_id, str)
        else None
    )
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    return unit


def _visible_chars(text: str) -> int:
    """Characters that draw something: not whitespace, control, format (zero-width, bidi),
    separator or combining characters, nor blank glyphs such as U+2800 or the Hangul fillers."""
    return sum(
        1
        for ch in unicodedata.normalize("NFKC", text)
        if unicodedata.category(ch)[0] not in "CZM" and ch not in _BLANK_GLYPHS
    )


def _require_reviewer(s: Session, unit: Unit, reviewer_id: str) -> User:
    """The unit's assigned reviewer, unless they have been its PM or done a PM's work on it."""
    user = s.get(User, reviewer_id) if isinstance(reviewer_id, str) else None
    if user is None or not is_reviewer(unit, user):
        raise PermissionError("only an active QA reviewer can decide QA")
    if user.id in barred_reviewers(s, unit):
        raise PermissionError("the unit's PM cannot review its QA")
    return user


# The stage events only a unit's PM causes: submitting the scope, signing the first PO, completing.
_PM_EVENTS = (Event.SCOPE_SUBMITTED, Event.FIRST_PO_SIGNED, Event.WORK_COMPLETED)
_PM_ACTIVITY = (
    "task_status_set",
    "installed_item_set",
    "procurement_line_linked",
    commissions.CREATED,
    commissions.REVISED,
    commissions.CANCELLED,
)


def acted_as_pm(s: Session, unit_id: str) -> set[str]:
    """Who ran this unit's work as its PM, whoever the unit names as PM (it may name none): the
    people behind the PM-only stage events, signed POs and change requests. QA must be someone
    else (separation of duties)."""
    actors: set[str | None] = set(
        s.scalars(
            select(StageEvent.actor_user_id).where(
                StageEvent.unit_id == unit_id,
                StageEvent.event.in_([e.value for e in _PM_EVENTS]),
            )
        )
    )
    actors |= set(
        s.scalars(select(PurchaseOrder.signed_by).where(PurchaseOrder.unit_id == unit_id))
    )
    actors |= set(  # record_cost / record_invoice are PM-only
        s.scalars(
            select(CostEntry.entered_by)
            .join(ScopeLine, ScopeLine.id == CostEntry.scope_line_id)
            .where(ScopeLine.unit_id == unit_id)
        )
    )
    actors |= set(  # task updates, installed items, procurement links and commissions are PM-only
        s.scalars(
            select(Activity.actor_user_id).where(
                Activity.unit_id == unit_id, Activity.action.in_(_PM_ACTIVITY)
            )
        )
    )
    actors |= set(
        s.scalars(
            select(Approval.requested_by).where(
                Approval.unit_id == unit_id, Approval.kind == "change_request"
            )
        )
    )
    return {a for a in actors if a is not None}


def barred_reviewers(s: Session, unit: Unit) -> set[str]:
    """Who may not review this unit: its PM, every former PM the audit log names, and anyone who
    acted as its PM."""
    changes = s.scalars(
        select(Activity.detail).where(
            Activity.unit_id == unit.id, Activity.action == PEOPLE_CHANGED
        )
    )
    former = {d.get("from_id") for d in changes if isinstance(d, dict) and d.get("slot") == "pm"}
    return {i for i in (unit.pm_user_id, *former) if i} | acted_as_pm(s, unit.id)


def _plan_rework(
    s: Session,
    unit_id: str,
    report: QaReport,
    *,
    today: date,
    settings: Settings,
    ref: Reference,
) -> list[tuple[Task, ScopeLine]]:
    """One rework task per line the report judged partial, missing or installed mismatch.
    Nothing is written.

    Trade and hours repeat the line's original tasks; the PM adjusts remaining hours as usual.
    ``materials_ready`` is ``today`` plus the lead time of the line's item (the installed item,
    else the planned primary), and the tasks are scheduled with ``build_schedule`` from
    ``today`` (TD-016). An impossible schedule raises ``ValueError``.
    """
    items = _known_items(ref)
    planned: list[tuple[Task, ScopeLine]] = []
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
        sku = line.installed_sku or line.primary_sku
        item = items.get(sku) if sku else None
        task = Task(
            id=new_id(),
            unit_id=unit_id,
            scope_line_id=line.id,
            trade=original[0].trade if original else DEFAULT_TRADE,
            hours=hours,
            remaining_hours=hours,
            status="not_started",
            planned_start=today,
            planned_finish=today,
            materials_ready=today + timedelta(days=item.lead_time_days) if item else None,
            rework=True,
        )
        planned.append((task, line))
    if planned:
        schedule = build_schedule(
            [ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready) for t, _ in planned],
            today,
            WorkCalendar(settings.workdays, settings.holidays),
            settings.hours_per_day,
        )
        for task, _ in planned:
            task.planned_start, task.planned_finish = schedule.tasks[task.id]
    return planned
