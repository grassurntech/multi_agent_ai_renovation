"""Run the Assessor on a unit's ``before`` media and store its issues; human issue edits.

``run_assessment`` gathers the media, asks the model once per batch, then makes one text-only
consolidation call when there are several batches or when issues a person kept (manual, edited
or removed) exist and the run found something. It **reconciles** every answer against the
database before writing anything. Reconciliation is the security boundary: a media id outside
the batch, a video timestamp outside the clip, a room that contradicts the media's tag, or a
quantity without a known unit never reaches the database as the model gave it. Issue rooms are
mapped onto intake's fixed room list (``normalize_room``; anything else is ``Other``, TD-017).
A box on a piece of evidence is stored only as checked fractions of the image that was sent
(``media.boxes``); a box that doesn't check out is dropped and the evidence kept.

A re-run replaces the assessor issues nobody touched. A new finding the consolidator groups with
a kept issue is dropped only if code agrees: same category, and either the same photos or videos
as evidence (so an edited room doesn't hide it) or, for a kept issue with no evidence, the same
room. A re-run so never brings back a problem a person edited or removed (TD-011), and a
look-alike grouping can't suppress an unrelated finding.

The unit's ignore list ("not being renovated") is applied here, in code. Its categories and rooms
are never sent to a model. Its written note is, as one line of data in the Assessor's message, and
the model only marks what the note covers. A finding on the list is stored as removed with reason
``ignore_list``, so it is shown as left out rather than vanishing; one with severity ``safety`` or
``system_level`` stays live and is tagged. Those rows are replaced on every run, so each run applies
the list as it is then.

All model calls and media IO happen before the first write of this run. The one exception is
the video frame cache, which ``media_parts`` writes in a SAVEPOINT; on SQLite (pysqlite emits no
BEGIN before it) that savepoint commits on release, so no write lock is held during model calls.
``test_no_database_write_lock_is_held_during_model_calls`` guards this. Functions here flush
but never commit.
"""

import asyncio
import logging
import math
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import get_args

from google.genai import types
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from reno_agents.agents.assessor import (
    STAFF_NOTE_LABEL,
    AssessorIssueOut,
    AssessorOutput,
    ConsolidationOutput,
    IssueCategory,
    build_assessor_agent,
    build_consolidator_agent,
)
from reno_agents.agents.runtime import run_with_retry
from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Issue, IssueEvidence, Job, Media, ScopeLine, Unit, User
from reno_agents.domain.enums import HUMAN_REASONS, Event, RemovalReason, Severity, Stage
from reno_agents.domain.errors import RunTooLarge
from reno_agents.domain.lifecycle import transition
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.media import MB, MediaRejected
from reno_agents.media.adapter import MediaRef, batches, media_parts
from reno_agents.media.boxes import Box, box_family, check_fractions, model_box_to_fractions
from reno_agents.media.intake import ROOMS, normalize_room
from reno_agents.media.store import MediaStore
from reno_agents.services.activity import LINE_EDITED, log_activity
from reno_agents.services.planning import lock_unit
from reno_agents.services.units import apply_event

MAX_ROOM_CHARS = 60
MAX_DESCRIPTION_CHARS = 500
MAX_NOTE_CHARS = 200  # the note on an issue removed as "other"
MAX_IGNORE_NOTE_CHARS = 500  # the written note on what is not being renovated
NOTE_MATCH = "Covered by the written note"  # shown on a finding left out because of that note
MAX_QUANTITY = Decimal("1000000")
MAX_ISSUES_PER_BATCH = 100
MAX_ISSUES_PER_UNIT = 200  # live issues; keeps the Planner request far below PLANNER_MAX_CHARS
MAX_ISSUE_ROWS_PER_UNIT = 400  # live and removed; the oldest removed rows are purged past this
MAX_KEPT_LISTED = 300  # kept issues shown to the consolidator (all live ones, then newest removed)
MAX_EVIDENCE_PER_ISSUE = 20
QUANTITY_UNITS = frozenset({"sq_ft", "linear_ft", "each"})
_UNIT_ALIASES = {
    "sq ft": "sq_ft",
    "sqft": "sq_ft",
    "sf": "sq_ft",
    "ft2": "sq_ft",
    "ft²": "sq_ft",
    "square feet": "sq_ft",
    "square foot": "sq_ft",
    "linear ft": "linear_ft",
    "lin ft": "linear_ft",
    "lf": "linear_ft",
    "linear feet": "linear_ft",
    "linear foot": "linear_ft",
    "ea": "each",
    "count": "each",
}
CATEGORIES = frozenset(get_args(IssueCategory))
EDITABLE_STAGES = frozenset({Stage.ASSESSED, Stage.PLANNED})
IGNORE_STAGES = (Stage.DRAFT, Stage.ASSESSED)  # the stages an Assessor run is allowed in
_ALWAYS_REPORTED = frozenset({Severity.SYSTEM_LEVEL, Severity.SAFETY})  # whatever the ignore list
OTHER_ROOM = "Other"

_QTY_PLACES = Decimal("0.01")
_TS_PLACES = Decimal("0.1")
_SEVERITY_RANK = {sev: rank for rank, sev in enumerate(Severity)}  # minor … safety

log = logging.getLogger(__name__)

# A piece of evidence is a media id and, for a video, a time. ``_Sizes`` holds the pixel size of
# the still image sent for each: the only places a box can be put.
_EvidenceKey = tuple[str, Decimal | None]
_Evidence = tuple[str, Decimal | None, Box | None]
_Sizes = dict[_EvidenceKey, tuple[int, int]]


class IssueEditBlocked(ValueError):
    """Issues can be edited, added or removed only while the unit is assessed or planned."""


@dataclass
class _Found:
    """One reconciled issue, ready to store. ``ref`` is assigned by code, not the model."""

    ref: str
    batch: int
    room: str
    category: str
    description: str
    severity: Severity
    est_quantity: Decimal | None
    quantity_unit: str | None
    confidence: float
    evidence: list[_Evidence] = field(default_factory=list)
    kept_despite_ignore: bool = False
    matches_note: bool = False


# --- run ----------------------------------------------------------------------------------------


def run_assessment(
    s: Session,
    store: MediaStore,
    unit_id: str,
    *,
    settings: Settings,
    actor_id: str | None = None,
) -> list[Issue]:
    """Assess ``unit_id`` from its ``before`` media and return the newly stored live issues.

    Previous assessor issues nobody edited are replaced; manual, edited and removed issues are
    kept, and a new finding that matches one of them is dropped (TD-011). Findings on the unit's
    ignore list are stored as removed and not returned. Media that can't be read
    (missing file, corrupt video) is skipped and logged. The unit moves by ``ASSESSOR_RUN``
    (draft or assessed → assessed). Raises ``LookupError`` for an unknown unit,
    ``InvalidTransition`` (before any model call) if the stage doesn't allow a run, and
    ``ValueError`` if there is no ``before`` media, or none of it is usable.
    """
    unit = s.get(Unit, unit_id)
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    transition(Stage(unit.stage), Event.ASSESSOR_RUN)  # fail fast, before any model spend

    media = sorted(
        s.scalars(select(Media).where(Media.unit_id == unit_id, Media.phase == "before")),
        key=lambda m: (m.created_at, m.id),
    )
    if not media:
        raise ValueError("no before media")

    model = settings.assessor_model
    groups = check_run_size(media, settings)  # a cost limit, checked before any media is read
    header = _unit_header(unit)
    note = _clean(unit.ignore_note, MAX_IGNORE_NOTE_CHARS).replace("|", "/")  # read once
    if note:
        header += f"\n{STAFF_NOTE_LABEL}: {note}"
    ignore = _IgnoreList(frozenset(unit.ignore_categories), frozenset(unit.ignore_rooms))
    # One batch at a time: a batch's media is encoded, sent and released before the next is read.
    results = asyncio.run(_assess_batches(s, store, model, settings, header, groups))
    if not results:
        raise ValueError("no usable before media")
    found: list[_Found] = []
    for n, batch, answer, sizes in results:
        found.extend(_reconcile(answer, batch, n, sizes=sizes, model=model))
    for f in found:
        f.matches_note = f.matches_note and bool(note)  # a mark means nothing without a note

    kept = _kept_issues(s, unit_id)
    # Limited apart, so findings that will be left out never take the place of wanted ones.
    wanted = _within_issue_limit(
        [f for f in found if not ignore.leaves_out(f)], sum(1 for k in kept if not k.removed)
    )
    unwanted = _most_severe([f for f in found if ignore.leaves_out(f)], MAX_ISSUES_PER_UNIT)
    refs = {f.ref for f in [*wanted, *unwanted]}
    found = [f for f in found if f.ref in refs]
    listed = _listed_kept(kept)  # bounded, however many removed issues the unit has piled up
    if found and (listed or len({f.batch for f in found}) > 1):
        listing = asyncio.run(
            run_with_retry(
                lambda: build_consolidator_agent(model),
                [types.Part.from_text(text=_listing(found, listed))],
                ConsolidationOutput,
            )
        )
        found = _merge(found, listing.groups, listed)
    ignored = [f for f in found if ignore.leaves_out(f)]
    found = [f for f in found if not ignore.leaves_out(f)]
    for f in found:
        f.kept_despite_ignore = ignore.covers(f)

    # --- writes start here. The stage moves first: apply_event locks the unit row and re-checks
    # the stored stage before any issue is replaced. ---
    apply_event(s, unit_id, Event.ASSESSOR_RUN, actor_id=actor_id)
    _delete_replaceable(s, unit_id)
    rows = _purge_removed(s, unit_id, len(found))
    found = _most_severe(found, MAX_ISSUE_ROWS_PER_UNIT - rows)
    # Left-out rows only take the room that is left: they push nothing else out.
    ignored = _most_severe(ignored, MAX_ISSUE_ROWS_PER_UNIT - rows - len(found))
    return _insert(
        s, unit_id, found, settings.low_confidence_threshold, ignored=ignored, now=utcnow()
    )


@register("assess_unit")
def assess_unit(s: Session, job: Job, ctx: WorkerContext) -> None:
    """Worker handler: assess ``job.unit_id``. The worker commits; this never does."""
    if job.unit_id is None:
        raise ValueError("assess_unit job has no unit_id")
    run_assessment(
        s, ctx.store, job.unit_id, settings=ctx.settings, actor_id=_payload_actor(s, job)
    )


def _payload_actor(s: Session, job: Job) -> str | None:
    """The user who asked for the run, if the payload names a real one; else the system."""
    actor = job.payload.get("actor_id") if isinstance(job.payload, dict) else None
    if isinstance(actor, str) and s.get(User, actor) is not None:
        return actor
    return None


@dataclass(frozen=True)
class _IgnoreList:
    categories: frozenset[str]
    rooms: frozenset[str]

    def covers(self, f: _Found) -> bool:
        return f.category in self.categories or f.room in self.rooms or f.matches_note

    def leaves_out(self, f: _Found) -> bool:
        """On the list and not serious enough to be reported anyway."""
        return self.covers(f) and f.severity not in _ALWAYS_REPORTED


def set_ignore_list(
    s: Session,
    unit_id: str,
    *,
    actor_id: str,
    categories: Sequence[str],
    rooms: Sequence[str],
    note: str | None = None,
) -> None:
    """Set what is not being renovated in this unit; the next run applies it.

    Categories and rooms only from the fixed lists. ``note`` is a person's own words, kept on
    one line; empty clears it and None leaves it as it is. ``IssueEditBlocked`` once the unit is
    past the stages an Assessor run is allowed in.
    """
    unit = lock_unit(s, unit_id)
    if unit.stage not in IGNORE_STAGES:
        raise IssueEditBlocked(
            f"the ignore list can be changed only while the unit is draft or assessed "
            f"(stage is {unit.stage})"
        )
    _actor(s, actor_id)
    for value in categories:
        if value not in CATEGORIES:
            raise ValueError(f"unknown category {value[:40]!r}")
    for value in rooms:
        if value not in ROOMS:
            raise ValueError(f"unknown room {value[:40]!r}")
    text = unit.ignore_note if note is None else _one_line(note)
    if len(text) > MAX_IGNORE_NOTE_CHARS:
        raise ValueError(f"the note is longer than {MAX_IGNORE_NOTE_CHARS} characters")
    unit.ignore_categories = sorted(set(categories))
    unit.ignore_rooms = sorted(set(rooms))
    unit.ignore_note = text
    s.flush()


def check_run_size(media: Sequence[Media], settings: Settings) -> list[list[Media]]:
    """The model batches for these ``before`` media, or ``RunTooLarge`` (a ``ValueError``) when
    there are more files than ``max_media_per_unit_phase`` or one run would need more than
    ``max_batches_per_run``. The web app calls this when it queues a run, so the person is told at
    once; ``run_assessment`` checks again before any model call."""
    if len(media) > settings.max_media_per_unit_phase:  # only data written around the upload limit
        raise RunTooLarge(
            f"this unit has {len(media)} before files, over the limit of "
            f"{settings.max_media_per_unit_phase} (an admin can raise "
            "RENO_MAX_MEDIA_PER_UNIT_PHASE)"
        )
    groups = batches(
        media, max_items=settings.batch_max_items, max_bytes=settings.batch_max_mb * MB
    )
    if len(groups) > settings.max_batches_per_run:
        raise RunTooLarge(
            f"this unit's {len(media)} before files need {len(groups)} model batches, over the "
            f"limit of {settings.max_batches_per_run} per run "
            "(an admin can raise RENO_MAX_BATCHES_PER_RUN), or use fewer or smaller files"
        )
    return groups


def _within_issue_limit(found: list[_Found], kept: int) -> list[_Found]:
    """At most ``MAX_ISSUES_PER_UNIT`` live issues: model findings beyond that are dropped, least
    severe (then least confident) first. A person's own issues are never dropped."""
    return _most_severe(found, MAX_ISSUES_PER_UNIT - kept)


def _most_severe(found: list[_Found], room: int) -> list[_Found]:
    room = max(room, 0)
    if len(found) <= room:
        return found
    log.warning("assessment found %d issues; keeping the %d most severe", len(found), room)
    order = sorted(
        range(len(found)),
        key=lambda i: (-_SEVERITY_RANK[found[i].severity], -found[i].confidence, i),
    )
    return [found[i] for i in sorted(order[:room])]


async def _assess_batches(
    s: Session,
    store: MediaStore,
    model: str,
    settings: Settings,
    header: str,
    groups: list[list[Media]],
) -> list[tuple[int, list[Media], AssessorOutput, _Sizes]]:
    """Ask the model about each batch in turn; returns ``(batch number, usable media, answer,
    sizes of the still images sent)``.

    Sequential on purpose: one unit's batches shouldn't burst a provider's rate limit, and only
    one batch of media is held as model parts at a time. Media that can't be read is skipped and
    logged; a batch left with none is not sent.
    """
    out: list[tuple[int, list[Media], AssessorOutput, _Sizes]] = []
    for n, batch in enumerate(groups, start=1):
        usable: list[Media] = []
        parts: list[types.Part] = []
        sizes: _Sizes = {}
        for m in batch:
            try:
                got, refs = media_parts(s, store, [m], model=model, settings=settings)
            except (MediaRejected, OSError) as exc:
                log.warning("assessment skipped media id=%s: %s", m.id, type(exc).__name__)
                continue
            usable.append(m)
            parts.extend(got)
            sizes.update(_sent_sizes(refs))
        if not usable:
            continue
        intro = types.Part.from_text(
            text=f"{header}\nBatch {n} of {len(groups)}. List the issues visible in the media "
            "below."
        )
        answer = await run_with_retry(
            lambda: build_assessor_agent(model), [intro, *parts], AssessorOutput
        )
        out.append((n, usable, answer, sizes))
        del parts  # released before the next batch is read
    return out


def _sent_sizes(refs: Sequence[MediaRef]) -> _Sizes:
    """The size of each still image sent, keyed the way evidence is (a frame's time to 0.1 s)."""
    return {
        (r.media_id, None if r.ts_s is None else Decimal(f"{r.ts_s:.1f}")): r.size
        for r in refs
        if r.size is not None
    }


def _unit_header(unit: Unit) -> str:
    facts = [f"UNIT code={_clean(unit.code, 40)}"]
    if unit.bedrooms is not None:
        facts.append(f"bedrooms={unit.bedrooms}")
    if unit.bathrooms is not None:
        facts.append(f"bathrooms={unit.bathrooms}")
    if unit.sq_ft is not None:
        facts.append(f"sq_ft={unit.sq_ft}")
    return " ".join(facts)


# --- reconciliation -----------------------------------------------------------------------------


def _reconcile(
    answer: AssessorOutput,
    batch: Sequence[Media],
    batch_no: int,
    *,
    sizes: _Sizes,
    model: str,
) -> list[_Found]:
    """Keep only what checks out against this batch's media; label survivors ``b<n>-<i>``."""
    by_id = {m.id: m for m in batch}
    kept: list[_Found] = []
    for raw in answer.issues:
        if len(kept) >= MAX_ISSUES_PER_BATCH:
            log.warning("assessor batch %d: issues beyond %d dropped", batch_no, len(kept))
            break
        evidence = _valid_evidence(raw, by_id, sizes=sizes, model=model)[:MAX_EVIDENCE_PER_ISSUE]
        if not evidence:
            continue  # no evidence from this batch: the issue can't be traced to a photo
        tags = [by_id[mid].room for mid, _, _ in evidence if by_id[mid].room]
        room = normalize_room(tags[0] if tags else _clean(raw.room, MAX_ROOM_CHARS)) or OTHER_ROOM
        quantity, unit = _model_quantity(raw.est_quantity, raw.quantity_unit)
        kept.append(
            _Found(
                ref=f"b{batch_no}-{len(kept) + 1}",
                batch=batch_no,
                room=str(room),
                category=raw.category,
                description=_clean(raw.description, MAX_DESCRIPTION_CHARS)
                or "No description given",
                severity=Severity(raw.severity),
                est_quantity=quantity,
                quantity_unit=unit,
                confidence=float(raw.confidence),
                evidence=evidence,
                matches_note=raw.matches_note,
            )
        )
    return kept


def _valid_evidence(
    raw: AssessorIssueOut, by_id: dict[str, Media], *, sizes: _Sizes, model: str
) -> list[_Evidence]:
    family = box_family(model)
    out: list[_Evidence] = []
    for ev in raw.evidence:
        m = by_id.get(ev.media_id)
        if m is None:
            continue  # another batch, another phase, another unit, or invented
        key = (m.id, _video_ts(m, ev.ts_s))
        # No size means no still image was sent for this place, so a box has nothing to sit on.
        box = model_box_to_fractions(ev.box, family, sizes.get(key), model)
        out.append((*key, box))
    return _one_per_place(out)


def _one_per_place(evidence: Iterable[_Evidence]) -> list[_Evidence]:
    """One entry per media and time, in first-seen order; the first box given for it is kept."""
    out: dict[_EvidenceKey, Box | None] = {}
    for media_id, ts, box in evidence:
        key = (media_id, ts)
        if out.get(key) is None:
            out[key] = box
    return [(media_id, ts, box) for (media_id, ts), box in out.items()]


def _video_ts(m: Media, ts: float | None) -> Decimal | None:
    """The timestamp if it lies inside the clip, else None (the media link itself is kept)."""
    if ts is None or m.kind != "video" or m.duration_s is None:
        return None
    if not math.isfinite(ts) or ts < 0 or ts > float(m.duration_s):
        return None
    return Decimal(repr(ts)).quantize(_TS_PLACES, rounding=ROUND_DOWN)


def _model_quantity(
    quantity: Decimal | None, unit: str | None
) -> tuple[Decimal | None, str | None]:
    """A quantity is kept only with a known unit and a sane size; otherwise both are dropped."""
    if quantity is None or unit is None:
        return None, None
    norm = _unit_name(unit)
    if norm is None or not quantity.is_finite() or quantity > MAX_QUANTITY:
        return None, None
    q = quantity.quantize(_QTY_PLACES, rounding=ROUND_HALF_UP)
    if q <= 0:
        return None, None
    return q, norm


def _unit_name(unit: str) -> str | None:
    """``sq_ft``, ``linear_ft`` or ``each`` for a known spelling of one of them, else None."""
    key = re.sub(r"[\s_.]+", " ", unit.strip().lower()).strip()
    name = _UNIT_ALIASES.get(key, key.replace(" ", "_"))
    return name if name in QUANTITY_UNITS else None


def _one_line(text: str) -> str:
    """Control characters removed (tabs and newlines become spaces), whitespace collapsed."""
    visible = "".join(
        " " if ch in "\t\n\r" else ch
        for ch in text
        if ch in "\t\n\r" or not unicodedata.category(ch).startswith("C")
    )
    return " ".join(visible.split())


def _clean(text: str, limit: int) -> str:
    """One line of text, clipped to ``limit`` characters."""
    return _one_line(text)[:limit].strip()


# --- consolidation ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Kept:
    """An issue a person kept (manual, edited or removed), listed for the consolidator."""

    ref: str
    room: str
    category: str
    description: str
    media_ids: frozenset[str] = frozenset()
    removed: bool = False  # a removed issue is listed (so a re-run can't revive it) but not counted
    reason: str | None = None  # why a person removed it; their note is never sent to a model


def _matches(f: "_Found", k: _Kept) -> bool:
    """Code's own check that a new finding is the kept issue again."""
    if f.category != k.category:
        return False
    if k.media_ids:
        return any(mid in k.media_ids for mid, _, _ in f.evidence)
    return f.room.casefold() == k.room.casefold()


def _kept_issues(s: Session, unit_id: str) -> list[_Kept]:
    """The unit's manual, edited and removed issues, in creation order, as ``k1``, ``k2``, …
    Rows the ignore list left out are not among them: they are worked out again on every run."""
    rows = s.scalars(
        select(Issue).where(
            Issue.unit_id == unit_id,
            (Issue.source != "assessor") | Issue.edited_by.is_not(None) | Issue.removed.is_(True),
            Issue.removed_reason.is_(None) | (Issue.removed_reason != RemovalReason.IGNORE_LIST),
        )
    )
    ordered = sorted(rows, key=lambda i: (i.created_at, i.id))
    media: dict[str, set[str]] = {i.id: set() for i in ordered}
    if ordered:
        for ev in s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id.in_(list(media)))):
            media[ev.issue_id].add(ev.media_id)
    return [
        _Kept(
            ref=f"k{n}",
            room=normalize_room(i.room) or OTHER_ROOM,
            category=i.category,
            description=_clean(i.description, MAX_DESCRIPTION_CHARS),
            media_ids=frozenset(media[i.id]),
            removed=i.removed,
            reason=i.removed_reason if i.removed_reason in HUMAN_REASONS else None,
        )
        for n, i in enumerate(ordered, start=1)
    ]


def _listed_kept(kept: list[_Kept]) -> list[_Kept]:
    """At most ``MAX_KEPT_LISTED`` kept issues for the consolidator: every live one, then the
    newest removed ones. (An older removed issue may then be reported again; the cost of a run
    stays bounded.)"""
    if len(kept) <= MAX_KEPT_LISTED:
        return kept
    live = [k for k in kept if not k.removed]
    removed = [k for k in kept if k.removed]
    room = max(MAX_KEPT_LISTED - len(live), 0)
    chosen = {id(k) for k in live[:MAX_KEPT_LISTED]} | {
        id(k) for k in removed[len(removed) - room :]
    }
    return [k for k in kept if id(k) in chosen]


def _purge_removed(s: Session, unit_id: str, adding: int) -> int:
    """Keep the unit's issue rows (live and removed) within ``MAX_ISSUE_ROWS_PER_UNIT`` once
    ``adding`` more are written, by deleting removed issues no scope line refers to: rows the
    ignore list left out first, then the oldest. Returns the rows left."""
    total = s.scalar(select(func.count()).select_from(Issue).where(Issue.unit_id == unit_id)) or 0
    excess = total + adding - MAX_ISSUE_ROWS_PER_UNIT
    if excess > 0:
        used = select(ScopeLine.id).where(ScopeLine.issue_id == Issue.id).exists()
        old = list(
            s.scalars(
                select(Issue)
                .where(Issue.unit_id == unit_id, Issue.removed.is_(True), ~used)
                .order_by(
                    case((Issue.removed_reason == RemovalReason.IGNORE_LIST, 0), else_=1),
                    Issue.created_at,
                    Issue.id,
                )
                .limit(excess)
            )
        )
        if old:
            for ev in s.scalars(
                select(IssueEvidence).where(IssueEvidence.issue_id.in_([i.id for i in old]))
            ):
                s.delete(ev)
            s.flush()
            for issue in old:
                s.delete(issue)
            s.flush()
            total -= len(old)
    return total


def _listing(found: Sequence[_Found], kept: Sequence[_Kept] = ()) -> str:
    lines = [f"{f.ref} | {f.room} | {f.category} | {f.description}" for f in found]
    text = "Issues found in this inspection, one per line (ref | room | category | description):\n"
    text += "\n".join(lines)
    if kept:
        text += (
            "\nIssues already on record, which a person added, edited or removed (same form; "
            "a removed one may end with why). "
            "Group a new issue with one of these when they describe the same physical problem:\n"
        )
        text += "\n".join(
            f"{k.ref} | {k.room} | {k.category} | {k.description}"
            + (f" | removed: {k.reason}" if k.reason else "")
            for k in kept
        )
    return text


def _merge(
    found: list[_Found], groups: Sequence[Sequence[str]], kept: Sequence[_Kept] = ()
) -> list[_Found]:
    """Apply the consolidator's groups (unknown refs ignored, each ref used once).

    A group with a kept issue drops the new findings in it that match that issue (``_matches``;
    the kept issue stays as the person left it, and each drop is logged). Any other group of two
    or more new findings with the same room and category is merged into one.
    """
    by_ref = {f.ref: f for f in found}
    kept_by_ref = {k.ref: k for k in kept}
    used: set[str] = set()
    dropped: set[str] = set()
    merged_at: dict[str, _Found] = {}
    for group in groups:
        refs = list(dict.fromkeys(r.strip() for r in group))
        anchors = [kept_by_ref[r] for r in refs if r in kept_by_ref]
        refs = [r for r in refs if r in by_ref and r not in used]
        if anchors:
            matched = [r for r in refs if any(_matches(by_ref[r], k) for k in anchors)]
            for r in matched:
                log.info("re-assess dropped %s: it matches an issue a person kept", r)
            used.update(matched)
            dropped.update(matched)
            continue
        if refs:  # only the same room and category can be one physical problem
            anchor = _merge_key(by_ref[refs[0]])
            refs = [r for r in refs if _merge_key(by_ref[r]) == anchor]
        if len(refs) < 2:
            continue
        used.update(refs)
        merged_at[refs[0]] = _combine([by_ref[r] for r in refs])
    out: list[_Found] = []
    for f in found:
        if f.ref in dropped:
            continue
        if f.ref in merged_at:
            out.append(merged_at[f.ref])
        elif f.ref not in used:
            out.append(f)
    return out


def _merge_key(f: _Found) -> tuple[str, str]:
    return f.room.casefold(), f.category


def _combine(members: list[_Found]) -> _Found:
    """Highest severity, max confidence, union of evidence.

    Room and category come from the most severe (then most confident) member; the quantity too,
    or from the first member that has one. The description is the longest among the most severe
    members, so a lesser finding's wording never replaces theirs. Where members cite the same
    place, its box is the most severe one's (``_merged_evidence``).
    """
    primary = max(members, key=lambda f: (_SEVERITY_RANK[f.severity], f.confidence))
    with_qty = [primary, *members]
    qty_source = next((f for f in with_qty if f.est_quantity is not None), primary)
    evidence = _merged_evidence(members)
    worst = [f for f in members if f.severity == primary.severity]
    return _Found(
        ref=members[0].ref,
        batch=members[0].batch,
        room=primary.room,
        category=primary.category,
        description=max(worst, key=lambda f: len(f.description)).description,
        severity=primary.severity,
        est_quantity=qty_source.est_quantity,
        quantity_unit=qty_source.quantity_unit,
        confidence=max(f.confidence for f in members),
        evidence=evidence[:MAX_EVIDENCE_PER_ISSUE],
        matches_note=all(f.matches_note for f in members),  # one unmarked finding keeps it live
    )


def _merged_evidence(members: Sequence[_Found]) -> list[_Evidence]:
    """Every place the members cite, once, in first-seen order.

    A place's box is that of the most severe member citing it; among equally severe ones, one
    that gave a box (the more confident first). On a shared place a lesser finding's box is never
    used: it may surround a different defect. A place only a lesser finding cites keeps its own
    box (design: each evidence item keeps its box).
    """
    chosen: dict[_EvidenceKey, tuple[tuple[int, bool, float], Box | None]] = {}
    for f in members:
        for media_id, ts, box in f.evidence:
            rank = (_SEVERITY_RANK[f.severity], box is not None, f.confidence)
            held = chosen.get((media_id, ts))
            if held is None or rank > held[0]:
                chosen[(media_id, ts)] = (rank, box)
    return [(media_id, ts, box) for (media_id, ts), (_, box) in chosen.items()]


# --- writes -------------------------------------------------------------------------------------


def _delete_replaceable(s: Session, unit_id: str) -> None:
    """Delete earlier assessor issues nobody edited (removals count as edits, so they stay)."""
    stale = list(
        s.scalars(
            select(Issue).where(
                Issue.unit_id == unit_id, Issue.source == "assessor", Issue.edited_by.is_(None)
            )
        )
    )
    if not stale:
        return
    ids = [i.id for i in stale]
    for ev in s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id.in_(ids))):
        s.delete(ev)
    s.flush()
    for i in stale:
        s.delete(i)
    s.flush()


def _insert(
    s: Session,
    unit_id: str,
    found: Sequence[_Found],
    threshold: float,
    *,
    ignored: Sequence[_Found] = (),
    now: datetime,
) -> list[Issue]:
    """Store ``found`` as live issues and ``ignored`` as removed by the ignore list. Returns the
    live ones."""

    def row(f: _Found, **extra: object) -> Issue:
        return Issue(
            unit_id=unit_id,
            room=f.room,
            category=f.category,
            description=f.description,
            severity=f.severity.value,
            est_quantity=f.est_quantity,
            quantity_unit=f.quantity_unit,
            confidence=f.confidence,
            needs_review=f.confidence < threshold,
            source="assessor",
            kept_despite_ignore=f.kept_despite_ignore,
            **extra,
        )

    live = [row(f) for f in found]
    left_out = [
        row(
            f,
            removed=True,
            removed_reason=RemovalReason.IGNORE_LIST.value,
            removed_note=NOTE_MATCH if f.matches_note else None,
            removed_at=now,
        )
        for f in ignored
    ]
    s.add_all([*live, *left_out])
    s.flush()
    s.add_all(
        _evidence_row(issue.id, mid, ts, box)
        for issue, f in zip([*live, *left_out], [*found, *ignored], strict=True)
        for mid, ts, box in f.evidence
    )
    s.flush()
    return live


def _evidence_row(
    issue_id: str, media_id: str, ts: Decimal | None, box: Box | None = None
) -> IssueEvidence:
    x1, y1, x2, y2 = box if box is not None else (None, None, None, None)
    return IssueEvidence(
        issue_id=issue_id, media_id=media_id, ts_s=ts, box_x1=x1, box_y1=y1, box_x2=x2, box_y2=y2
    )


# --- human edits (design §5.1: edit, add or remove issues before planning) ----------------------


def edit_issue(
    s: Session,
    issue_id: str,
    *,
    actor_id: str,
    description: str | None = None,
    severity: Severity | None = None,
    confirmed_quantity: Decimal | None = None,
    room: str | None = None,
    quantity_unit: str | None = None,
) -> Issue:
    """Change an issue's text, severity, confirmed quantity (and its unit) or room.

    Marks it edited. A confirmed quantity needs a unit: the issue's own, or ``quantity_unit``.
    Everything is validated before anything changes.
    """
    issue = _live_issue(s, issue_id)
    _editable_unit(s, issue.unit_id)
    actor = _actor(s, actor_id)
    new_description = _human_text(description, "description", MAX_DESCRIPTION_CHARS)
    new_room = _human_room(room)
    new_severity = Severity(severity) if severity is not None else None
    new_quantity = _human_quantity(confirmed_quantity)
    new_unit = _human_unit(quantity_unit)
    unit_after = new_unit or issue.quantity_unit
    if (new_quantity is not None or issue.confirmed_quantity is not None) and unit_after is None:
        raise ValueError("a confirmed quantity needs a quantity_unit")
    if new_description is not None:
        issue.description = new_description
    if new_room is not None:
        before, after = _line_room(issue.room), _line_room(new_room)
        issue.room = new_room
        # A planned unit already has lines for this issue: when the issue moves, they follow it,
        # so completion (after media per room) and QA (batches per room) look at the same room
        # (M11). Only then: the form posts the room with every edit, and a room someone set on a
        # line stays. Each line moved is recorded.
        if after != before:
            for line in s.scalars(select(ScopeLine).where(ScopeLine.issue_id == issue.id)):
                if line.room != after:
                    log_activity(
                        s,
                        issue.unit_id,
                        actor_id=actor,
                        action=LINE_EDITED,
                        detail={"line_id": line.id, "changes": {"room": [line.room, after]}},
                    )
                    line.room = after
    if new_severity is not None:
        issue.severity = new_severity.value
    if new_quantity is not None:
        issue.confirmed_quantity = new_quantity
    if new_unit is not None:
        issue.quantity_unit = new_unit
    issue.edited_by = actor
    s.flush()
    return issue


def _line_room(room: str | None) -> str:
    """The room a line takes from its issue."""
    return (normalize_room(room) if room else None) or OTHER_ROOM


def add_issue(
    s: Session,
    unit_id: str,
    *,
    actor_id: str,
    room: str,
    category: str,
    description: str,
    severity: Severity,
    confirmed_quantity: Decimal | None,
    quantity_unit: str | None,
    evidence: Sequence[tuple[str, float | None]],
    photo_box: Box | None = None,
) -> Issue:
    """Add a manual issue (confidence 1.0). Evidence media must belong to this unit.

    Evidence may be empty: an inspector can report something no photo shows (a smell, a noise).
    ``photo_box`` marks where the issue is on one ``before`` photo, which must then be the only
    evidence.
    Raises ``RunTooLarge`` once the unit has ``MAX_ISSUES_PER_UNIT`` live issues.
    """
    _editable_unit(s, unit_id)
    held = s.scalar(
        select(func.count())
        .select_from(Issue)
        .where(Issue.unit_id == unit_id, Issue.removed.is_(False))
    )
    if (held or 0) >= MAX_ISSUES_PER_UNIT:
        raise RunTooLarge(
            f"this unit already has {held} issues, the limit: remove issues that no longer apply "
            "before adding more"
        )
    if _purge_removed(s, unit_id, 1) >= MAX_ISSUE_ROWS_PER_UNIT:  # old removed rows make room
        raise RunTooLarge("this unit holds too many issue records; ask an admin")
    actor = _actor(s, actor_id)
    clean_room = _human_room(room)
    clean_description = _human_text(description, "description", MAX_DESCRIPTION_CHARS)
    assert clean_room is not None and clean_description is not None
    if category not in CATEGORIES:
        raise ValueError(f"unknown category {category!r}")
    sev = Severity(severity)
    quantity = _human_quantity(confirmed_quantity)
    unit_name = _human_unit(quantity_unit)
    if quantity is not None and unit_name is None:
        raise ValueError("a confirmed quantity needs a quantity_unit")
    rows = _human_evidence(s, unit_id, evidence)
    box = _human_box(s, photo_box, rows)

    issue = Issue(
        unit_id=unit_id,
        room=clean_room,
        category=category,
        description=clean_description,
        severity=sev.value,
        confirmed_quantity=quantity,
        quantity_unit=unit_name,
        confidence=1.0,
        needs_review=False,
        source="manual",
        edited_by=actor,
    )
    s.add(issue)
    s.flush()
    s.add_all(_evidence_row(issue.id, mid, ts, box) for mid, ts in rows)
    s.flush()
    return issue


def remove_issue(
    s: Session,
    issue_id: str,
    *,
    actor_id: str,
    reason: RemovalReason | str,
    note: str | None = None,
    now: datetime,
) -> None:
    """Mark an issue removed, saying why. The row stays (a re-run never deletes or revives it),
    but a re-run may report the same problem again as a new issue.

    ``reason`` is one a person may give (``HUMAN_REASONS``). ``other`` needs a note, which is
    kept only for that reason and is never sent to a model.
    """
    issue = _live_issue(s, issue_id)
    _editable_unit(s, issue.unit_id)
    actor = _actor(s, actor_id)
    if reason not in HUMAN_REASONS:
        raise ValueError("Choose why you are removing this issue.")
    text = None
    if reason == RemovalReason.OTHER:
        if not _one_line(note or ""):
            raise ValueError('Add a short note when the reason is "Other".')
        text = _human_text(note, "note", MAX_NOTE_CHARS)
    issue.removed = True
    issue.removed_reason = RemovalReason(reason).value
    issue.removed_note = text
    issue.removed_at = now
    issue.edited_by = actor
    s.flush()


def _editable_unit(s: Session, unit_id: str) -> Unit:
    unit = s.get(Unit, unit_id)
    if unit is None:
        raise LookupError(f"unit {unit_id!r} not found")
    if unit.stage not in EDITABLE_STAGES:
        raise IssueEditBlocked(
            f"issues can be changed only while the unit is assessed or planned "
            f"(stage is {unit.stage})"
        )
    return unit


def _live_issue(s: Session, issue_id: str) -> Issue:
    issue = s.get(Issue, issue_id)
    if issue is None:
        raise LookupError(f"issue {issue_id!r} not found")
    if issue.removed:
        raise ValueError(f"issue {issue_id!r} was removed")
    return issue


def _actor(s: Session, actor_id: str) -> str:
    """The acting user's id, if it names an active user. (Role checks belong to the web app.)"""
    user = s.get(User, actor_id) if isinstance(actor_id, str) and actor_id else None
    if user is None or not user.active:
        raise ValueError("an edit needs an active user's id")
    return user.id


def _human_unit(value: str | None) -> str | None:
    if value is None:
        return None
    name = _unit_name(value)
    if name is None:
        raise ValueError(f"quantity_unit must be one of {sorted(QUANTITY_UNITS)}")
    return name


def _human_text(value: str | None, name: str, limit: int) -> str | None:
    if value is None:
        return None
    text = _one_line(value)
    if not text:
        raise ValueError(f"{name} must not be blank")
    if len(text) > limit:
        raise ValueError(f"{name} is longer than {limit} characters")
    return text


def _human_room(value: str | None) -> str | None:
    """A typed room, mapped onto intake's fixed room list (``Other`` if it isn't on it)."""
    text = _human_text(value, "room", MAX_ROOM_CHARS)
    return None if text is None else normalize_room(text) or OTHER_ROOM


def _human_quantity(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("confirmed_quantity must be a finite Decimal")
    if value <= 0 or value > MAX_QUANTITY:
        raise ValueError(f"confirmed_quantity must be greater than 0 and at most {MAX_QUANTITY}")
    q = value.quantize(_QTY_PLACES, rounding=ROUND_HALF_UP)
    if q <= 0:
        raise ValueError("confirmed_quantity rounds to 0")
    return q


def _human_box(
    s: Session, box: Box | None, rows: Sequence[tuple[str, Decimal | None]]
) -> Box | None:
    """A box a person drew: on the one ``before`` photo given as evidence, inside the image."""
    if box is None:
        return None
    media = s.get(Media, rows[0][0]) if len(rows) == 1 else None
    if media is None or media.kind != "photo" or media.phase != "before":
        raise ValueError("a box needs exactly one photo taken before the work")
    # The Assessor's boxes may overshoot slightly; a drawn one is in range by construction.
    checked = check_fractions(box) if all(0 <= v <= 1 for v in box) else None
    if checked is None:
        raise ValueError("the box on the photo is not valid: draw it again")
    return checked


def _human_evidence(
    s: Session, unit_id: str, evidence: Sequence[tuple[str, float | None]]
) -> list[tuple[str, Decimal | None]]:
    rows: dict[tuple[str, Decimal | None], None] = {}
    for media_id, ts in evidence:
        m = s.get(Media, media_id)
        if m is None or m.unit_id != unit_id:
            raise ValueError(f"evidence media {media_id!r} does not belong to this unit")
        if ts is None:
            rows[(m.id, None)] = None
            continue
        if m.kind != "video":
            raise ValueError("a timestamp can only be given for a video")
        checked = _video_ts(m, float(ts))
        if checked is None:
            raise ValueError(f"timestamp {ts!r} is outside the video")
        rows[(m.id, checked)] = None
    return list(rows)
