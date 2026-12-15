"""What the QA screen, the QA PDF and the evidence bundle show: one reader, plain values out.

``report_view`` turns a stored ``QaReport`` into a ``ReportView`` (strings, small dataclasses), so
a template never touches the session and the PDF and the page agree. Text that came from a person
or a model is passed through as it is: the template escapes it, the PDF draws it as text.

Evidence is only ever linked from the unit's own media: a line's "before" links are the evidence
its issue recorded (a video jumps to its time with ``#t=``), else the unit's ``before`` media in
the same room; its "after" links are the unit's ``after`` media in the same room (room names are
compared on intake's room list).

Sorting is done in Python (TD-008).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import (
    Issue,
    IssueEvidence,
    Media,
    PoLine,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    Unit,
)
from reno_agents.domain.enums import LineVerdict
from reno_agents.media.intake import normalize_room
from reno_agents.services.qa_review import REWORK_VERDICTS
from reno_agents.web.bundle import MediaCsvRow, PoCsvRow, ScopeCsvRow
from reno_agents.web.pdf import QaPdfLine, QaPdfReport
from reno_agents.web.templating import ALL_BOXES
from reno_agents.web.unit_view import (
    boxed_media,
    label,
    money,
    number,
    room_rank,
    stamp,
    user_names,
)

EARLIER_LIMIT = 20  # earlier reports listed under the latest one
MEDIA_LINKS_PER_SIDE = 6
LIVE_LINE = ("approved", "done")
VERDICT_LABELS = {
    LineVerdict.DONE_AS_SPECIFIED.value: "Done as specified",
    LineVerdict.DONE_DIFFERENT_ITEM.value: "Done with an approved swap",
    LineVerdict.INSTALLED_MISMATCH.value: "Installed item doesn't match the records",
    LineVerdict.PARTIAL.value: "Partial",
    LineVerdict.MISSING.value: "Missing",
    LineVerdict.NOT_VERIFIABLE.value: "Not verifiable",
}
RESULT_TAGS = {"pass": "teal", "flagged": "danger", "needs_evidence": "warn"}
FIGURES = (
    ("scope", "Scope"),
    ("photo", "Photos"),
    ("budget", "Budget"),
    ("timeline", "Timeline"),
)
_REWORK = frozenset(v.value for v in REWORK_VERDICTS)


@dataclass(frozen=True)
class MediaLink:
    media_id: str
    text: str
    fragment: str  # "" or "#t=4.5"
    ev: str = ""  # the box to draw: an evidence id, ``ALL_BOXES``, or "" for none


@dataclass(frozen=True)
class Figure:
    key: str
    name: str
    value: str  # "12.50%"
    flagged: bool


@dataclass(frozen=True)
class LineView:
    line_id: str
    room: str
    description: str
    tier: str
    total: Decimal
    verdict: str  # the stored value
    verdict_label: str
    deviates: bool
    rework: bool  # deviates, and ``decide_qa`` would make a rework task for it
    zero_cost: bool
    note: str
    before: list[MediaLink]
    after: list[MediaLink]


@dataclass(frozen=True)
class PhotoView:
    room: str
    description: str
    outcome: str
    note: str


@dataclass(frozen=True)
class ReportSummary:
    """An earlier report as the collapsed list shows it: figures, summary and note only."""

    id: str
    number: str
    result_label: str
    result_tag: str
    decision: str
    decision_label: str
    created: str
    figures: list[Figure]
    summary: str
    review_note: str


@dataclass(frozen=True)
class ReportView:
    id: str
    number: str
    result: str
    result_label: str
    result_tag: str
    decision: str
    decision_label: str
    created: str
    figures: list[Figure]
    threshold: str
    budget_spent: str
    budget_approved: str
    planned_finish: str
    actual_finish: str
    lines: list[LineView]
    not_verifiable: list[LineView]
    photos_not_verifiable: int
    rework: list[LineView]
    photos: list[PhotoView]
    summary: str
    review_note: str
    reviewer: str
    model: str
    zero_cost_deviation: bool
    pdf_report: QaPdfReport


def csv_money(value: Decimal) -> str:
    """``1234.50``: plain digits to the cent, for a CSV (no thousands separator)."""
    return f"{value.quantize(Decimal('0.01')):f}"


def report_number(report_id: str) -> str:
    """The short number printed on the report: the first 8 characters of its id."""
    return "QA " + "".join(ch for ch in report_id if ch.isalnum())[:8].upper()


def file_stem(report_id: str) -> str:
    """Eight hex characters of the report id, for a download's file name (never user text)."""
    return "".join(ch for ch in report_id.lower() if ch in "0123456789abcdef")[:8] or "report"


def reports_of(s: Session, unit_id: str) -> list[QaReport]:
    """The unit's reports, oldest first."""
    rows = s.scalars(select(QaReport).where(QaReport.unit_id == unit_id))
    return sorted(rows, key=lambda r: (r.created_at, r.id))


def _room(line: ScopeLine, issues: dict[str, Issue]) -> str:
    issue = issues.get(line.issue_id) if line.issue_id else None
    return line.room or (issue.room if issue is not None else "") or "Other"


def _room_key(room: str | None) -> str:
    return (normalize_room(room) or "Other").casefold()


def _kind_label(kind: str) -> str:
    return "Video" if kind == "video" else "Photo"


def _links(items: Iterable[tuple[Media, str, str]]) -> list[MediaLink]:
    """Numbered links, ``Photo 1``, ``Video 2``, in the order given (capped per side)."""
    out: list[MediaLink] = []
    counts = {"photo": 0, "video": 0}
    for media, fragment, ev in items:
        counts[media.kind] = counts.get(media.kind, 0) + 1
        text = f"{_kind_label(media.kind)} {counts[media.kind]}"
        if fragment:
            text += f" at {fragment.removeprefix('#t=')} s"
        out.append(MediaLink(media.id, text, fragment, ev))
        if len(out) >= MEDIA_LINKS_PER_SIDE:
            break
    return out


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(0)


def _list(value: object) -> list[Any]:
    """A stored JSON list, or an empty one if the column holds anything else."""
    return value if isinstance(value, list) else []


def _dicts(value: object) -> list[dict[str, Any]]:
    return [row for row in _list(value) if isinstance(row, dict)]


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _figures(report: QaReport) -> list[Figure]:
    flags = {f for f in _list(report.flags) if isinstance(f, str)}
    return [
        Figure(key, name, f"{_decimal(getattr(report, f'{key}_pct')):.2f}%", key in flags)
        for key, name in FIGURES
    ]


def report_summary(report: QaReport, settings: Settings) -> ReportSummary:
    return ReportSummary(
        id=report.id,
        number=report_number(report.id),
        result_label=label(report.result).capitalize(),
        result_tag=RESULT_TAGS.get(report.result, ""),
        decision=report.decision,
        decision_label=label(report.decision).capitalize(),
        created=stamp(report.created_at, settings),
        figures=_figures(report),
        summary=report.summary,
        review_note=report.review_note or "",
    )


def report_view(s: Session, unit: Unit, report: QaReport, settings: Settings) -> ReportView:
    """Everything the page and the PDF show for one report of ``unit``."""
    verdict_rows = [r for r in _dicts(report.line_verdicts) if isinstance(r.get("line_id"), str)]
    line_ids = [r["line_id"] for r in verdict_rows]
    lines = {
        line.id: line
        for line in s.scalars(
            select(ScopeLine).where(ScopeLine.unit_id == unit.id, ScopeLine.id.in_(line_ids))
        )
    }
    issue_ids = {line.issue_id for line in lines.values() if line.issue_id}
    photo_rows = [r for r in _dicts(report.photo_results) if isinstance(r.get("issue_id"), str)]
    issue_ids |= {r["issue_id"] for r in photo_rows}
    issues = (
        {
            i.id: i
            for i in s.scalars(
                select(Issue).where(Issue.unit_id == unit.id, Issue.id.in_(issue_ids))
            )
        }
        if issue_ids
        else {}
    )
    media = sorted(
        s.scalars(select(Media).where(Media.unit_id == unit.id)), key=lambda m: (m.created_at, m.id)
    )
    media_by_id = {m.id: m for m in media}
    evidence: dict[str, list[IssueEvidence]] = {}
    if issues:
        found = s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id.in_(list(issues))))
        for e in sorted(found, key=lambda e: (e.ts_s is None, e.ts_s or Decimal(0), e.id)):
            if e.media_id in media_by_id:  # only the unit's own media is ever linked
                evidence.setdefault(e.issue_id, []).append(e)

    boxed = boxed_media(s, unit.id)
    views: list[LineView] = []
    for row in verdict_rows:
        line = lines.get(row["line_id"])
        if line is None:  # a line that is gone (or never was this unit's) is not shown
            continue
        verdict = _str(row.get("verdict"))
        room = _room(line, issues)
        key = _room_key(room)
        # The line's issue's own evidence, each with that issue's box; without any, the room's
        # "before" photos with whatever is marked on them. "After" photos have nothing marked.
        before_items: list[tuple[Media, str, str]] = [
            (
                media_by_id[e.media_id],
                f"#t={number(e.ts_s)}" if e.ts_s is not None else "",
                e.id if e.box_x1 is not None else "",
            )
            for e in evidence.get(line.issue_id or "", [])
        ] or [
            (m, "", ALL_BOXES if m.kind == "photo" and m.id in boxed else "")
            for m in media
            if m.phase == "before" and _room_key(m.room) == key
        ]
        after_items = [
            (m, "", "") for m in media if m.phase == "after" and _room_key(m.room) == key
        ]
        views.append(
            LineView(
                line_id=line.id,
                room=room,
                description=line.description,
                tier=line.tier,
                total=line.total,
                verdict=verdict,
                verdict_label=VERDICT_LABELS.get(verdict, label(verdict) or "Unknown"),
                deviates=verdict in _REWORK,
                # the service makes no task for a line that is no longer approved or done
                rework=verdict in _REWORK and line.status in LIVE_LINE,
                zero_cost=line.total == 0,
                note=_str(row.get("note")),
                before=_links(before_items),
                after=_links(after_items),
            )
        )
    views.sort(key=lambda v: (room_rank(v.room), v.description, v.line_id))
    by_id = {v.line_id: v for v in views}
    not_verifiable = [
        by_id[i] for i in _list(report.not_verifiable_line_ids) if isinstance(i, str) and i in by_id
    ]
    rework = [v for v in views if v.rework]

    photos = []
    for row in photo_rows:
        issue = issues.get(row["issue_id"])
        if issue is None:
            continue
        result = row.get("resolved_as_planned")
        outcome = (
            "Resolved as planned"
            if result is True  # only a real boolean counts; 1 or "yes" are not verdicts
            else "Not resolved as planned"
            if result is False
            else "Not verifiable"
        )
        photos.append(PhotoView(issue.room, issue.description, outcome, _str(row.get("note"))))
    photos.sort(key=lambda p: (room_rank(p.room), p.description))

    names = user_names(s, [report.reviewer_id])
    figures = _figures(report)
    zero_cost_deviation = any(v.deviates and v.zero_cost for v in views)
    reviewer = names.get(report.reviewer_id or "", "")
    pdf = QaPdfReport(
        number=report_number(report.id),
        result=report.result,
        decision=report.decision,
        created=stamp(report.created_at, settings),
        scope=report.scope_pct,
        photo=report.photo_pct,
        budget=report.budget_pct,
        timeline=report.timeline_pct,
        flags=tuple(f for f in _list(report.flags) if isinstance(f, str)),
        threshold=settings.qa_deviation_pct,
        budget_spent=report.budget_spent,
        budget_approved=report.budget_approved,
        planned_finish=report.planned_finish,
        actual_finish=report.actual_finish,
        lines=[
            QaPdfLine(v.room, v.description, v.verdict_label, v.note, v.deviates) for v in views
        ],
        not_verifiable=[f"{v.room}: {v.description}" for v in not_verifiable],
        photos_not_verifiable=report.photos_not_verifiable,
        rework=[f"{v.room}: {v.description}" for v in rework],
        summary=report.summary,
        review_note=report.review_note or "",
        reviewer=reviewer,
        model=report.model,
        zero_cost_deviation=zero_cost_deviation,
    )
    return ReportView(
        id=report.id,
        number=pdf.number,
        result=report.result,
        result_label=label(report.result).capitalize(),
        result_tag=RESULT_TAGS.get(report.result, ""),
        decision=report.decision,
        decision_label=label(report.decision).capitalize(),
        created=pdf.created,
        figures=figures,
        threshold=format(settings.qa_deviation_pct.normalize(), "f"),
        budget_spent=money(report.budget_spent),
        budget_approved=money(report.budget_approved),
        planned_finish=report.planned_finish.isoformat(),
        actual_finish=report.actual_finish.isoformat() if report.actual_finish else "—",
        lines=views,
        not_verifiable=not_verifiable,
        photos_not_verifiable=report.photos_not_verifiable,
        rework=rework,
        photos=photos,
        summary=report.summary,
        review_note=report.review_note or "",
        reviewer=reviewer,
        model=report.model,
        zero_cost_deviation=zero_cost_deviation,
        pdf_report=pdf,
    )


def bundle_rows(
    s: Session, unit: Unit, report: QaReport
) -> tuple[list[ScopeCsvRow], list[PoCsvRow], list[MediaCsvRow]]:
    """The rows of the three CSV files in the bundle: the unit's own records, as strings."""
    verdicts = {
        r["line_id"]: _str(r.get("verdict"))
        for r in _dicts(report.line_verdicts)
        if isinstance(r.get("line_id"), str)
    }
    lines = sorted(
        s.scalars(
            select(ScopeLine).where(
                ScopeLine.unit_id == unit.id,
                ScopeLine.included.is_(True),
                ScopeLine.status.in_(LIVE_LINE),
            )
        ),
        key=lambda ln: (ln.created_at, ln.id),
    )
    issue_rooms = {i.id: i.room for i in s.scalars(select(Issue).where(Issue.unit_id == unit.id))}
    scope = [
        ScopeCsvRow(
            line_id=ln.id,
            room=ln.room or issue_rooms.get(ln.issue_id or "", "") or "",
            description=ln.description,
            tier=ln.tier,
            task_code=ln.task_code or "",
            primary_sku=ln.primary_sku or "",
            installed_sku=ln.installed_sku or "",
            quantity=number(ln.measured_qty),
            unit=ln.qty_unit,
            materials=csv_money(ln.materials),
            labor=csv_money(ln.labor),
            total=csv_money(ln.total),
            status=ln.status,
            qa_verdict=verdicts.get(ln.id, ""),
        )
        for ln in lines
    ]

    pos = sorted(
        s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)),
        key=lambda p: (p.created_at, p.id),
    )
    po_rows: list[PoCsvRow] = []
    for po in pos:
        delivery = po.expected_delivery.isoformat() if po.expected_delivery else ""
        po_lines: Sequence[PoLine] = sorted(
            s.scalars(select(PoLine).where(PoLine.po_id == po.id)), key=lambda p: (p.sku, p.id)
        )
        if not po_lines:  # a PO with no lines is still listed
            po_rows.append(PoCsvRow(po.id, po.supplier, po.status, delivery, "", "", "", ""))
        for pl in po_lines:
            po_rows.append(
                PoCsvRow(
                    po.id,
                    po.supplier,
                    po.status,
                    delivery,
                    pl.sku,
                    str(pl.qty),
                    csv_money(pl.unit_cost),
                    csv_money(pl.amount),
                )  # fmt: skip
            )

    media = sorted(
        s.scalars(select(Media).where(Media.unit_id == unit.id)), key=lambda m: (m.created_at, m.id)
    )
    media_rows = [
        MediaCsvRow(m.id, m.phase, m.room or "", m.kind, m.created_at.isoformat()) for m in media
    ]
    return scope, po_rows, media_rows
