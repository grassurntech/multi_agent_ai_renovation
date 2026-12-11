"""What the unit page shows: one builder per section, each returning plain template data.

The page and the HTMX partials (``GET /units/{id}/_{section}``) use the same builders and the
same ``units/_<section>.html`` templates, so a section looks the same inline and refreshed.
Builders only read. They turn rows into plain values (strings, dates, small dataclasses) before
the template sees them, so a template never touches the session, and money, dates and text are
formatted in one place. Text that came from a person, a model or a file is passed through as it
is: the templates escape it, and nothing here marks anything safe.

Sorting is done in Python (TD-008: SQLite orders Decimal columns as text).
"""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.schedule import TRADE_ORDER, ScheduleTask, WorkCalendar, build_schedule
from reno_agents.calc.status import Level, Reason, Status
from reno_agents.config import Settings
from reno_agents.db.models import (
    Activity,
    Approval,
    Baseline,
    CostEntry,
    Issue,
    IssueEvidence,
    Job,
    Media,
    MediaFrame,
    PoLine,
    PurchaseOrder,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Stage
from reno_agents.jobs.queue import UNFINISHED
from reno_agents.media.intake import ROOMS
from reno_agents.services.access import ADMIN, LEASING, holds, is_pm
from reno_agents.services.activity import PEOPLE_CHANGED
from reno_agents.services.assignment import SLOTS, Slot
from reno_agents.services.daily import projected_finish
from reno_agents.services.overview import Milestone as OverviewMilestone
from reno_agents.services.overview import Overview, unit_overview
from reno_agents.services.qa_review import barred_reviewers
from reno_agents.services.task_links import unit_links
from reno_agents.timeutil import local_today
from reno_agents.web.templating import ALL_BOXES

PHASES: tuple[tuple[str, str], ...] = (
    ("before", "Before"),
    ("progress", "Progress"),
    ("after", "After"),
)
TIERS: tuple[tuple[str, str], ...] = (("high", "High"), ("medium", "Medium"), ("low", "Low"))
BUDGET_STATUSES = ("approved", "done")
AUDIT_LIMIT = 200
JOBS_LIMIT = 20
DETAIL_MAX = 160
ERROR_MAX = 300
_CENT = Decimal("0.01")
_ROOM_RANK = {room: i for i, room in enumerate(ROOMS)}


# --- formatting -----------------------------------------------------------------------------------


def money(value: Decimal | None) -> str:
    """``1,234.50``. No currency symbol: the app doesn't know the company's currency."""
    if value is None:
        return "—"
    return f"{value.quantize(_CENT):,.2f}"


def number(value: Decimal | None) -> str:
    """A quantity without trailing zeros (``12.50`` → ``12.5``, ``8.0`` → ``8``)."""
    if value is None:
        return "—"
    text = format(value.normalize(), "f")
    return text if text not in {"-0", ""} else "0"


def date_text(value: date | None) -> str:
    return value.isoformat() if value is not None else "—"


def stamp(value: datetime | None, settings: Settings) -> str:
    """A stored UTC time shown in the company's time zone as ``YYYY-MM-DD HH:MM``."""
    if value is None:
        return "—"
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d %H:%M")


def label(value: str) -> str:
    """``in_progress`` → ``in progress``."""
    return value.replace("_", " ")


_STAGE_TITLES = {
    "awaiting_am_approval": "Awaiting AM approval",
    "qa_review": "QA review",
}


def stage_title(stage: str) -> str:
    """A stage as people say it: `ready_to_lease` is "Ready to lease", `qa_review` "QA review"."""
    return _STAGE_TITLES.get(stage) or label(stage).capitalize()


def room_rank(room: str | None) -> tuple[int, str]:
    """Fixed rooms in the intake order, anything else after them, then alphabetically."""
    return (_ROOM_RANK.get(room, len(_ROOM_RANK)) if room else len(_ROOM_RANK) + 1, room or "")


def user_names(s: Session, ids: Iterable[str | None]) -> dict[str, str]:
    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    users = s.scalars(select(User).where(User.id.in_(wanted)))
    return {u.id: u.display_name for u in users}


# --- the unit's header ----------------------------------------------------------------------------


@dataclass(frozen=True)
class UnitHeader:
    id: str
    code: str
    label: str
    stage: str
    stage_label: str
    pm_name: str | None
    bedrooms: str | None
    bathrooms: str | None
    sq_ft: str | None
    approved_on: str
    completed_on: str


def unit_header(s: Session, unit: Unit) -> UnitHeader:
    names = user_names(s, [unit.pm_user_id])
    return UnitHeader(
        id=unit.id,
        code=unit.code,
        label=unit.label,
        stage=unit.stage,
        stage_label=stage_title(unit.stage),
        pm_name=names.get(unit.pm_user_id) if unit.pm_user_id else None,
        bedrooms=str(unit.bedrooms) if unit.bedrooms is not None else None,
        bathrooms=number(unit.bathrooms) if unit.bathrooms is not None else None,
        sq_ft=f"{unit.sq_ft:,}" if unit.sq_ft is not None else None,
        approved_on=date_text(unit.approved_on),
        completed_on=date_text(unit.completed_on),
    )


# --- the unit's people ----------------------------------------------------------------------------


@dataclass(frozen=True)
class PersonRow:
    slot: Slot
    title: str
    current_id: str  # "" when the slot is empty
    current_name: str | None
    empty_text: str  # what a reader sees for an empty slot
    note: str | None  # why the person there no longer counts
    editable: bool
    choices: list[tuple[str, str]]  # (user id, name)


def people_context(s: Session, unit: Unit, viewer: User) -> list[PersonRow]:
    """The People box: an admin is offered every slot, the unit's PM only the inspector."""
    editable: set[Slot] = set()
    if holds(viewer, ADMIN):
        editable = set(SLOTS)
    elif is_pm(unit, viewer):
        editable = {"inspector"}
    users = {u.id: u for u in s.scalars(select(User))}
    barred = barred_reviewers(s, unit) if "qa" in editable else set()
    rows = []
    for slot, info in SLOTS.items():
        current_id: str | None = getattr(unit, info.column)
        current = users.get(current_id) if current_id else None
        choices: list[tuple[str, str]] = []
        if slot in editable:
            offered = [
                u for u in users.values()
                if holds(u, info.role) and not (slot == "qa" and u.id in barred)
            ]  # fmt: skip
            # Whoever is there stays in the list, so saving another slot never drops them.
            if current is not None and current not in offered:
                offered.append(current)
            offered.sort(key=lambda u: (u.display_name.casefold(), u.id))
            names = Counter(u.display_name.casefold() for u in offered)
            choices = [
                # Two people with one name could not be told apart: add the address.
                (u.id, f"{u.display_name} ({u.email})")
                if names[u.display_name.casefold()] > 1
                else (u.id, u.display_name)
                for u in offered
            ]
        note = None
        if current is not None and not current.active:
            note = "no longer active"
        elif current is not None and not holds(current, info.role):
            note = "no longer holds the role"
        rows.append(
            PersonRow(
                slot=slot,
                title=info.title,
                current_id=current_id or "",
                current_name=current.display_name if current else None,
                empty_text="Not assigned (an admin chooses)" if slot == "qa" else "Not assigned",
                note=note,
                editable=slot in editable,
                choices=choices,
            )
        )
    return rows


# --- media ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MediaItem:
    id: str
    kind: str
    alt: str
    duration: str | None
    has_thumb: bool  # a photo always; a video once the Assessor has extracted a frame from it
    ev: str = ""  # ``ALL_BOXES`` for a photo with something marked on it


@dataclass(frozen=True)
class RoomGroup:
    room: str
    items: list[MediaItem]


@dataclass(frozen=True)
class PhaseGroup:
    key: str
    title: str
    count: int
    rooms: list[RoomGroup]


def boxed_media(s: Session, unit_id: str) -> set[str]:
    """The unit's media with a box from at least one issue that hasn't been removed."""
    rows = s.scalars(
        select(IssueEvidence.media_id)
        .join(Issue, Issue.id == IssueEvidence.issue_id)
        .where(
            Issue.unit_id == unit_id, Issue.removed.is_(False), IssueEvidence.box_x1.is_not(None)
        )
    )
    return set(rows)


def media_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    rows = list(s.scalars(select(Media).where(Media.unit_id == unit.id)))
    rows.sort(key=lambda m: (room_rank(m.room), m.created_at, m.id))
    videos = [m.id for m in rows if m.kind != "photo"]
    framed = (
        set(s.scalars(select(MediaFrame.media_id).where(MediaFrame.media_id.in_(videos))))
        if videos
        else set()
    )
    boxed = boxed_media(s, unit.id)
    by_phase: dict[str, dict[str, list[MediaItem]]] = defaultdict(lambda: defaultdict(list))
    for m in rows:
        room = m.room or "No room"
        duration = number(m.duration_s) + " s" if m.duration_s is not None else None
        by_phase[m.phase][room].append(
            MediaItem(
                m.id,
                m.kind,
                f"{m.phase} {m.kind}, {room}",
                duration,
                has_thumb=m.kind == "photo" or m.id in framed,
                ev=ALL_BOXES if m.kind == "photo" and m.id in boxed else "",
            )
        )
    known = [key for key, _ in PHASES]
    titles = dict(PHASES)
    groups = []
    for key in [*known, *sorted(p for p in by_phase if p not in known)]:
        rooms = by_phase.get(key)
        if not rooms:
            continue
        groups.append(
            PhaseGroup(
                key=key,
                title=titles.get(key, label(key).capitalize()),
                count=sum(len(items) for items in rooms.values()),
                rooms=[RoomGroup(room, items) for room, items in rooms.items()],
            )
        )
    return {"media_groups": groups, "media_total": len(rows)}


# --- issues ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceLink:
    media_id: str
    text: str
    fragment: str  # "" or "#t=12.5"
    ev: str = ""  # the evidence id, if it has a box to draw


@dataclass(frozen=True)
class IssueRow:
    id: str
    room: str
    category: str
    description: str
    severity: str
    confidence: str
    needs_review: bool
    source: str
    quantity: str | None
    evidence: list[EvidenceLink]


def issues_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    issues = [i for i in s.scalars(select(Issue).where(Issue.unit_id == unit.id)) if not i.removed]
    issues.sort(key=lambda i: (room_rank(i.room), i.category, i.created_at, i.id))
    evidence: dict[str, list[IssueEvidence]] = defaultdict(list)
    media: dict[str, Media] = {}
    if issues:
        links = s.scalars(
            select(IssueEvidence).where(IssueEvidence.issue_id.in_([i.id for i in issues]))
        ).all()
        # Only media of this unit is ever linked: evidence can't be used to point at another's.
        media = {
            m.id: m
            for m in s.scalars(
                select(Media).where(
                    Media.unit_id == unit.id, Media.id.in_({e.media_id for e in links})
                )
            )
        }
        for e in sorted(links, key=lambda e: (e.ts_s is None, e.ts_s or Decimal(0), e.id)):
            if e.media_id in media:
                evidence[e.issue_id].append(e)
    rows = []
    for i in issues:
        links_out = []
        for e in evidence.get(i.id, []):
            m = media[e.media_id]
            if e.ts_s is not None:
                text = f"{m.kind} at {number(e.ts_s)} s"
                fragment = f"#t={number(e.ts_s)}"
            else:
                text = m.kind
                fragment = ""
            box = e.id if e.box_x1 is not None else ""
            links_out.append(EvidenceLink(m.id, f"{text} ({m.room or 'no room'})", fragment, box))
        quantity = None
        shown = i.confirmed_quantity if i.confirmed_quantity is not None else i.est_quantity
        if shown is not None:
            quantity = f"{number(shown)} {i.quantity_unit or ''}".strip()
        rows.append(
            IssueRow(
                id=i.id,
                room=i.room,
                category=i.category,
                description=i.description,
                severity=label(i.severity),
                confidence=f"{round(i.confidence * 100)}%",
                needs_review=i.needs_review,
                source=i.source,
                quantity=quantity,
                evidence=links_out,
            )
        )
    return {"issue_rows": rows}


# --- plan tiers -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanLine:
    description: str
    room: str | None
    total: str
    status: str
    needs_estimate: bool


@dataclass(frozen=True)
class TierGroup:
    key: str
    title: str
    total: str
    lines: list[PlanLine]


def plan_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    lines = list(s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id)))
    included = [line for line in lines if line.included]
    included.sort(key=lambda line: (line.room is None, line.room or "", line.description, line.id))
    tiers = []
    for key, title in TIERS:
        in_tier = [line for line in included if line.tier == key]
        if not in_tier:
            continue
        tiers.append(
            TierGroup(
                key=key,
                title=title,
                total=money(sum((line.total for line in in_tier), Decimal(0))),
                lines=[
                    PlanLine(
                        line.description,
                        line.room,
                        money(line.total),
                        label(line.status),
                        line.procurement_needed and line.primary_sku is None,
                    )
                    for line in in_tier
                ],
            )
        )
    grand = sum((line.total for line in included), Decimal(0))
    return {
        "plan_tiers": tiers,
        "plan_total": money(grand),
        "plan_left_out": len(lines) - len(included),
    }


# --- approvals ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalRow:
    kind: str
    total: str
    original_total: str | None
    decision: str
    requested_by: str | None
    decided_by: str | None
    decided_at: str
    note: str | None


def approvals_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    rows = list(s.scalars(select(Approval).where(Approval.unit_id == unit.id)))
    rows.sort(key=lambda a: (a.created_at, a.id), reverse=True)
    names = user_names(s, [x for a in rows for x in (a.requested_by, a.decided_by)])
    out = [
        ApprovalRow(
            kind="vendor quote" if a.kind == "commission" else label(a.kind),
            total=money(a.total),
            original_total=money(a.original_total) if a.original_total is not None else None,
            decision=a.decision,
            requested_by=names.get(a.requested_by) if a.requested_by else None,
            decided_by=names.get(a.decided_by) if a.decided_by else None,
            decided_at=stamp(a.decided_at, settings) if a.decided_at else "—",
            note=a.note,
        )
        for a in rows
    ]
    return {"approval_rows": out, "approvals_pending": any(a.decision == "pending" for a in rows)}


# --- roadmap --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RoadmapTask:
    description: str
    status: str
    hours: str
    remaining: str
    planned: str
    projected: str | None
    done_on: str | None
    blocked_since: str | None
    rework: bool


@dataclass(frozen=True)
class TradeGroup:
    trade: str
    tasks: list[RoadmapTask]


def roadmap_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    tasks = list(s.scalars(select(Task).where(Task.unit_id == unit.id)))
    descriptions = {}
    if tasks:
        line_ids = {t.scope_line_id for t in tasks}
        descriptions = {
            line.id: line.description
            for line in s.scalars(select(ScopeLine).where(ScopeLine.id.in_(line_ids)))
        }
    today = local_today(settings)
    projected: dict[str, tuple[date, date]] = {}
    projection_note = False
    open_tasks = [t for t in tasks if t.status != "done"]
    if open_tasks:
        # The same re-schedule the daily run uses: remaining hours from today, never before
        # approval, in trade order.
        try:
            plan = build_schedule(
                [
                    ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready)
                    for t in open_tasks
                ],
                max(today, unit.approved_on or today),
                WorkCalendar(settings.workdays, settings.holidays),
                settings.hours_per_day,
                unit_links(s, unit.id),
            )
            projected = plan.tasks
        except ValueError:
            projection_note = True
    by_trade: dict[str, list[Task]] = defaultdict(list)
    for t in tasks:
        by_trade[t.trade].append(t)
    order = [*TRADE_ORDER, *sorted(t for t in by_trade if t not in TRADE_ORDER)]
    groups = []
    for trade in order:
        in_trade = sorted(by_trade.get(trade, []), key=lambda t: (t.planned_start, t.id))
        if not in_trade:
            continue
        rows = []
        for t in in_trade:
            span = projected.get(t.id)
            rows.append(
                RoadmapTask(
                    description=descriptions.get(t.scope_line_id, "(line removed)"),
                    status=label(t.status),
                    hours=number(t.hours),
                    remaining=number(t.remaining_hours),
                    planned=f"{date_text(t.planned_start)} to {date_text(t.planned_finish)}",
                    projected=f"{span[0].isoformat()} to {span[1].isoformat()}" if span else None,
                    done_on=date_text(t.done_on) if t.status == "done" and t.done_on else None,
                    blocked_since=date_text(t.blocked_since) if t.status == "blocked" else None,
                    rework=t.rework,
                )
            )
        groups.append(TradeGroup(label(trade).capitalize(), rows))
    return {"roadmap_groups": groups, "roadmap_note": projection_note, "roadmap_count": len(tasks)}


# --- purchase orders ------------------------------------------------------------------------------


@dataclass(frozen=True)
class PoRow:
    id: str
    supplier: str
    status: str
    total: str
    lines: int
    expected_delivery: str
    signed_by: str | None


def pos_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    pos = list(s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)))
    pos.sort(key=lambda p: (p.created_at, p.id))
    counts: dict[str, int] = defaultdict(int)
    if pos:
        for line in s.scalars(select(PoLine).where(PoLine.po_id.in_([p.id for p in pos]))):
            counts[line.po_id] += 1
    names = user_names(s, [p.signed_by for p in pos])
    rows = [
        PoRow(
            id=p.id,
            supplier=p.supplier,
            status=p.status,
            total=money(p.total),
            lines=counts[p.id],
            expected_delivery=date_text(p.expected_delivery),
            signed_by=names.get(p.signed_by) if p.signed_by else None,
        )
        for p in pos
    ]
    return {"po_rows": rows}


# --- budget vs actual -----------------------------------------------------------------------------


@dataclass(frozen=True)
class BudgetLine:
    description: str
    tier: str
    status: str
    approved: str
    actual: str
    variance: str
    over: bool


def budget_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    lines = [
        line
        for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id))
        if line.included and line.status in BUDGET_STATUSES
    ]
    tier_rank = {key: i for i, (key, _title) in enumerate(TIERS)}
    lines.sort(
        key=lambda line: (tier_rank.get(line.tier, len(tier_rank)), line.description, line.id)
    )
    actual: dict[str, Decimal] = {line.id: Decimal(0) for line in lines}
    if lines:
        for entry in s.scalars(select(CostEntry).where(CostEntry.scope_line_id.in_(list(actual)))):
            actual[entry.scope_line_id] += entry.amount
    rows = [
        BudgetLine(
            description=line.description,
            tier=line.tier,
            status=label(line.status),
            approved=money(line.total),
            actual=money(actual[line.id]),
            variance=money(actual[line.id] - line.total),
            over=actual[line.id] > line.total,
        )
        for line in lines
    ]
    approved_total = sum((line.total for line in lines), Decimal(0))
    actual_total = sum(actual.values(), Decimal(0))
    baseline = latest_baseline(s, unit.id)
    return {
        "budget_rows": rows,
        "budget_approved": money(approved_total),
        "budget_actual": money(actual_total),
        "budget_variance": money(actual_total - approved_total),
        "budget_baseline": money(baseline.approved_budget) if baseline else None,
    }


def latest_baseline(s: Session, unit_id: str) -> Baseline | None:
    rows = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id))
    return max(rows, key=lambda b: b.version, default=None)


# --- overview -------------------------------------------------------------------------------------

_LEVEL_WORDS = {
    Level.NOT_STARTED: "Not started",
    Level.ON_TRACK: "On track",
    Level.AT_RISK: "At risk",
    Level.LATE: "Late",
}


@dataclass(frozen=True)
class StatusLabel:
    level: str  # for the CSS class ``status-<level>``
    word: str  # the same thing in words: severity is never colour alone


def status_label(status: Status, *, budget: bool = False) -> StatusLabel:
    """How a status reads. A budget past its threshold is "Over", not "Late"."""
    word = "Over" if budget and status.level is Level.LATE else _LEVEL_WORDS[status.level]
    return StatusLabel(status.level.value.replace("_", "-"), word)


@dataclass(frozen=True)
class StatusCard:
    key: str  # unit, timeline or budget
    title: str
    level: str
    label: str
    reasons: tuple[Reason, ...]
    lines: list[str] = field(default_factory=list)
    figures: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class OverviewDate:
    name: str
    value: str
    set_here: bool  # not set, and this viewer can set it


@dataclass(frozen=True)
class MilestoneView:
    name: str
    actual: str | None
    planned: str | None
    difference: str | None  # how early or late a done milestone was
    done: bool
    is_next: bool


def overview_section(
    s: Session, unit: Unit, settings: Settings, viewer: User | None = None, **_: Any
) -> dict[str, Any]:
    ov = unit_overview(s, unit, today=local_today(settings), settings=settings)
    stage = Stage(unit.stage)
    pm = viewer is not None and is_pm(unit, viewer)
    leasing = viewer is not None and (holds(viewer, ADMIN) or holds(viewer, LEASING))
    can_ready_by = pm and stage is not Stage.READY_TO_LEASE
    can_move_in = pm or (leasing and stage is Stage.READY_TO_LEASE)

    def shown_date(name: str, value: date | None, editable: bool) -> OverviewDate:
        return OverviewDate(
            name, value.isoformat() if value else "Not set", editable and value is None
        )

    dates = [
        shown_date("Ready-to-lease", ov.ready_by, can_ready_by),
        shown_date("Move-in", ov.move_in_on, can_move_in),
    ]
    if ov.leased_on is not None:
        dates.append(OverviewDate("Leased", ov.leased_on.isoformat(), False))
    return {
        "ov": {
            "dates": dates,
            "cards": [
                _unit_card(ov, unit),
                _timeline_card(ov, stage),
                _budget_card(ov, settings.currency),
            ],
            "milestones": [_milestone_view(m, ov) for m in ov.milestones],
            "can_set_ready_by": can_ready_by,
            "can_set_move_in": can_move_in,
            "ready_by_value": ov.ready_by.isoformat() if ov.ready_by else "",
            "move_in_value": ov.move_in_on.isoformat() if ov.move_in_on else "",
        }
    }


def _card(
    key: str,
    title: str,
    status: Status,
    lines: list[str] | None = None,
    figures: list[tuple[str, str]] | None = None,
) -> StatusCard:
    shown = status_label(status, budget=key == "budget")
    return StatusCard(
        key, title, shown.level, shown.word, status.reasons, lines or [], figures or []
    )


def _unit_card(ov: Overview, unit: Unit) -> StatusCard:
    lines = [stage_title(unit.stage)]
    if ov.tasks_total:
        lines.append(f"{ov.tasks_done} of {ov.tasks_total} tasks done")
    upcoming = next((m.name for m in ov.milestones if m.is_next), None)
    if upcoming:
        lines.append(f"Next: {upcoming}")
    return _card("unit", "Unit", ov.unit, lines)


def _timeline_card(ov: Overview, stage: Stage) -> StatusCard:
    lines = []
    if ov.planned_finish is not None:
        lines.append(f"Planned finish {ov.planned_finish.isoformat()}")
    if ov.finish_unavailable:
        lines.append("Finish can't be worked out")
    elif ov.projected_finish is not None:
        if stage is Stage.APPROVED:
            word = "Estimated finish"
        elif stage is Stage.IN_PROGRESS:
            word = "Projected finish"
        else:
            word = "Finished"
        lines.append(f"{word} {ov.projected_finish.isoformat()}")
    return _card("timeline", "Timeline", ov.timeline, lines)


def _budget_card(ov: Overview, currency: str) -> StatusCard:
    facts = ov.money
    lines = []
    if facts.over_quote is not None:
        lines.append(f"Invoiced {currency} {money(facts.over_quote)} over quote")
    figures = []
    if facts.budget is not None:
        figures.append(("Budget", money(facts.budget)))
    if facts.approved is None:
        if facts.plan_total is not None:
            figures.append(("Plan total", money(facts.plan_total)))
    else:
        figures += [
            ("Approved", money(facts.approved)),
            (facts.committed_label, money(facts.committed)),
            ("Invoiced", money(facts.invoiced)),
            ("Balance", money(facts.balance)),
        ]
    return _card("budget", "Budget", ov.budget, lines=lines, figures=figures)


def _milestone_view(m: OverviewMilestone, ov: Overview) -> MilestoneView:
    planned = f"Planned {m.planned.isoformat()}" if m.planned else None
    difference = None
    if m.actual and m.planned:
        days = (m.actual - m.planned).days
        if days == 0:
            difference = "On time"
        else:
            count = "1 day" if abs(days) == 1 else f"{abs(days)} days"
            difference = f"{count} {'late' if days > 0 else 'early'}"
    elif m.name == "Work complete" and not m.actual and ov.projected_finish:
        planned = f"{planned}, projected {ov.projected_finish.isoformat()}" if planned else None
    return MilestoneView(
        m.name,
        m.actual.isoformat() if m.actual else None,
        planned,
        difference,
        m.actual is not None,
        m.is_next,
    )


# --- timeline -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Milestone:
    when: date
    name: str
    note: str | None = None


def timeline_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    marks = [Milestone(date.fromisoformat(stamp(unit.created_at, settings)[:10]), "Unit created")]
    if unit.approved_on is not None:
        marks.append(Milestone(unit.approved_on, "Scope approved"))
    baseline = latest_baseline(s, unit.id)
    if baseline is not None:
        marks.append(Milestone(baseline.start_on, "Planned start", f"baseline v{baseline.version}"))
        marks.append(
            Milestone(baseline.planned_finish, "Planned finish", f"baseline v{baseline.version}")
        )
    if unit.stage == "in_progress" and baseline is not None:
        try:
            finish = projected_finish(s, unit, today=local_today(settings), settings=settings)
            marks.append(Milestone(finish, "Projected finish", "from the open tasks"))
        except ValueError:
            marks.append(Milestone(baseline.planned_finish, "Projected finish unavailable"))
    if unit.completed_on is not None:
        marks.append(Milestone(unit.completed_on, "Work completed"))
    marks.sort(key=lambda m: (m.when, m.name))
    return {"milestones": marks}


# --- audit log ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AuditEntry:
    at: str
    kind: str  # "stage" | "action"
    what: str
    detail: str | None
    actor: str | None


def detail_text(detail: Any) -> str | None:
    """One short line from an activity's JSON detail: ``key: value; key: value``."""
    if not isinstance(detail, dict) or not detail:
        return None
    text = "; ".join(f"{k}: {v}" for k, v in sorted(detail.items(), key=lambda kv: str(kv[0])))
    text = " ".join(text.split())
    return text if len(text) <= DETAIL_MAX else text[: DETAIL_MAX - 1] + "…"


def _commission_text(detail: Any) -> str | None:
    """``Vendor: quote 100.00 → 90.00 (committed)``: the vendor's name, never task ids."""
    if not isinstance(detail, dict) or "vendor" not in detail:
        return detail_text(detail)
    quote = str(detail.get("new_quote"))
    if detail.get("old_quote") not in (None, detail.get("new_quote")):
        quote = f"{detail['old_quote']} → {quote}"
    state = detail.get("decision") or detail.get("status")
    text = " ".join(f"{detail['vendor']}: quote {quote} ({state})".split())
    return text if len(text) <= DETAIL_MAX else text[: DETAIL_MAX - 1] + "…"


def _link_text(action: str, detail: Any) -> str | None:
    """``Paint walls must finish before Lay floor``: the work, never task ids."""
    if not isinstance(detail, dict) or "before" not in detail or "after" not in detail:
        return detail_text(detail)
    verb = "no longer has to" if action == "task_link_removed" else "must"
    return " ".join(f"{detail['before']} {verb} finish before {detail['after']}".split())


def _activity_text(action: str, detail: Any, names: Mapping[str, str]) -> str | None:
    if action == PEOPLE_CHANGED:
        return _people_text(detail, names)
    if action.startswith("task_link_"):
        return _link_text(action, detail)
    if action.startswith("commission_"):
        return _commission_text(detail)
    return detail_text(detail)


def _people_text(detail: Any, names: Mapping[str, str]) -> str | None:
    """``Field inspector: Not assigned → Name``: names, never ids."""
    if not isinstance(detail, dict) or detail.get("slot") not in SLOTS:
        return None
    before, after = (
        names.get(str(detail.get(key)), "Not assigned") for key in ("from_id", "to_id")
    )
    return f"{SLOTS[detail['slot']].title}: {before} → {after}"


def audit_section(s: Session, unit: Unit, settings: Settings, **_: Any) -> dict[str, Any]:
    # Newest first, and no more than the page shows: a long-lived unit has many rows.
    events = list(
        s.scalars(
            select(StageEvent)
            .where(StageEvent.unit_id == unit.id)
            .order_by(StageEvent.at.desc(), StageEvent.id.desc())
            .limit(AUDIT_LIMIT)
        )
    )
    acts = list(
        s.scalars(
            select(Activity)
            .where(Activity.unit_id == unit.id)
            .order_by(Activity.at.desc(), Activity.id.desc())
            .limit(AUDIT_LIMIT)
        )
    )
    people = [a.detail for a in acts if a.action == PEOPLE_CHANGED and isinstance(a.detail, dict)]
    names = user_names(
        s,
        [e.actor_user_id for e in events]
        + [a.actor_user_id for a in acts]
        + [d.get(key) for d in people for key in ("from_id", "to_id")],
    )
    merged: list[tuple[datetime, str, AuditEntry]] = []
    for e in events:
        merged.append(
            (
                e.at,
                e.id,
                AuditEntry(
                    stamp(e.at, settings),
                    "stage",
                    f"{e.from_stage} → {e.to_stage}",
                    f"{e.event}" + (f": {e.note}" if e.note else ""),
                    names.get(e.actor_user_id) if e.actor_user_id else None,
                ),
            )
        )
    for a in acts:
        merged.append(
            (
                a.at,
                a.id,
                AuditEntry(
                    stamp(a.at, settings),
                    "action",
                    "People changed" if a.action == PEOPLE_CHANGED else a.action,
                    _activity_text(a.action, a.detail, names),
                    names.get(a.actor_user_id) if a.actor_user_id else None,
                ),
            )
        )
    merged.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return {"audit_entries": [entry for _, _, entry in merged[:AUDIT_LIMIT]]}


# --- jobs -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class JobRow:
    kind: str
    status: str
    attempts: str
    created: str
    finished: str
    error: str | None


def jobs_section(
    s: Session, unit: Unit, settings: Settings, *, show_errors: bool = False, **_: Any
) -> dict[str, Any]:
    jobs = list(s.scalars(select(Job).where(Job.unit_id == unit.id)))
    jobs.sort(key=lambda j: (j.created_at, j.id), reverse=True)
    shown = jobs[:JOBS_LIMIT]
    rows = [
        JobRow(
            kind=j.kind,
            status=j.status,
            attempts=f"{j.attempts}/{j.max_attempts}",
            created=stamp(j.created_at, settings),
            finished=stamp(j.finished_at, settings) if j.finished_at else "—",
            error=(j.error[:ERROR_MAX] if show_errors and j.error else None),
        )
        for j in shown
    ]
    return {"job_rows": rows, "jobs_unfinished": any(j.status in UNFINISHED for j in jobs)}


@dataclass(frozen=True)
class Section:
    name: str
    title: str
    build: Callable[..., dict[str, Any]] = field(compare=False)
    # What ``GET /units/{id}/_{name}`` renders, when it isn't the whole card.
    partial: str | None = None


# The page lists these in this order; ``GET /units/{id}/_{name}`` serves one of them.
SECTIONS: tuple[Section, ...] = (
    Section("overview", "Overview", overview_section),
    Section("media", "Photos and video", media_section),
    Section("issues", "Issues", issues_section),
    Section("plan", "Plan tiers", plan_section),
    Section("approvals", "Approvals", approvals_section),
    Section("roadmap", "Roadmap", roadmap_section),
    Section("pos", "Purchase orders", pos_section),
    Section("budget", "Budget and actual", budget_section),
    Section("timeline", "Timeline", timeline_section),
    Section("audit", "Audit log", audit_section),
    Section("jobs", "Jobs", jobs_section, partial="units/_jobs_status.html"),
)
SECTION_BY_NAME = {section.name: section for section in SECTIONS}


def build_sections(
    s: Session, unit: Unit, settings: Settings, names: Sequence[str] | None = None, **options: Any
) -> dict[str, Any]:
    """The template data for the named sections (all of them by default), merged."""
    context: dict[str, Any] = {}
    for section in SECTIONS:
        if names is None or section.name in names:
            context.update(section.build(s, unit, settings, **options))
    return context
