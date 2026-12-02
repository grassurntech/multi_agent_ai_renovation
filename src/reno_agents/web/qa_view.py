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
from reno_agents.web.unit_view import label, money, number, room_rank, user_names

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


def _links(items: Iterable[tuple[Media, str]]) -> list[MediaLink]:
    """Numbered links, ``Photo 1``, ``Video 2``, in the order given (capped per side)."""
    out: list[MediaLink] = []
    counts = {"photo": 0, "video": 0}
    for media, fragment in items:
        counts[media.kind] = counts.get(media.kind, 0) + 1
        text = f"{_kind_label(media.kind)} {counts[media.kind]}"
        if fragment:
            text += f" at {fragment.removeprefix('#t=')} s"
        out.append(MediaLink(media.id, text, fragment))
        if len(out) >= MEDIA_LINKS_PER_SIDE:
            break
    return out


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(0)


def report_view(s: Session, unit: Unit, report: QaReport, settings: Settings) -> ReportView:
    """Everything the page and the PDF show for one report of ``unit``."""
    verdict_rows = [
        r for r in (report.line_verdicts or []) if isinstance(r, dict) and r.get("line_id")
    ]
    line_ids = [str(r["line_id"]) for r in verdict_rows]
    lines = {
        line.id: line
        for line in s.scalars(
            select(ScopeLine).where(ScopeLine.unit_id == unit.id, ScopeLine.id.in_(line_ids))
        )
    }
    issue_ids = {line.issue_id for line in lines.values() if line.issue_id}
    photo_rows = [
        r for r in (report.photo_results or []) if isinstance(r, dict) and r.get("issue_id")
    ]
    issue_ids |= {str(r["issue_id"]) for r in photo_rows}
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

    views: list[LineView] = []
    for row in verdict_rows:
        line = lines.get(str(row["line_id"]))
        if line is None:  # a line that is gone (or never was this unit's) is not shown
            continue
        verdict = str(row.get("verdict", ""))
        room = _room(line, issues)
        key = _room_key(room)
        before_items: list[tuple[Media, str]] = [
            (media_by_id[e.media_id], f"#t={number(e.ts_s)}" if e.ts_s is not None else "")
            for e in evidence.get(line.issue_id or "", [])
        ] or [(m, "") for m in media if m.phase == "before" and _room_key(m.room) == key]
        after_items = [(m, "") for m in media if m.phase == "after" and _room_key(m.room) == key]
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
                zero_cost=line.total == 0,
                note=str(row.get("note") or ""),
                before=_links(before_items),
                after=_links(after_items),
            )
        )
    views.sort(key=lambda v: (room_rank(v.room), v.description, v.line_id))
    by_id = {v.line_id: v for v in views}
    not_verifiable = [by_id[i] for i in report.not_verifiable_line_ids or [] if i in by_id]
    rework = [v for v in views if v.deviates]

    photos = []
    for row in photo_rows:
        issue = issues.get(str(row["issue_id"]))
        if issue is None:
            continue
        result = row.get("resolved_as_planned")
        outcome = (
            "Not verifiable"
            if result is None
            else "Resolved as planned"
            if result
            else "Not resolved as planned"
        )
        photos.append(PhotoView(issue.room, issue.description, outcome, str(row.get("note") or "")))
    photos.sort(key=lambda p: (room_rank(p.room), p.description))

    names = user_names(s, [report.reviewer_id])
    figures = [
        Figure(key, name, f"{_decimal(getattr(report, f'{key}_pct')):.2f}%", key in report.flags)
        for key, name in FIGURES
    ]
    zero_cost_deviation = any(v.deviates and v.zero_cost for v in views)
    reviewer = names.get(report.reviewer_id or "", "")
    pdf = QaPdfReport(
        number=report_number(report.id),
        result=report.result,
        decision=report.decision,
        created=report.created_at.date().isoformat(),
        scope=report.scope_pct,
        photo=report.photo_pct,
        budget=report.budget_pct,
        timeline=report.timeline_pct,
        flags=tuple(str(f) for f in report.flags or []),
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
        str(r["line_id"]): str(r.get("verdict", ""))
        for r in (report.line_verdicts or [])
        if isinstance(r, dict) and r.get("line_id")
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
            materials=str(ln.materials),
            labor=str(ln.labor),
            total=str(ln.total),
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
                    str(pl.unit_cost),
                    str(pl.amount),
                )  # fmt: skip
            )

    media = sorted(
        s.scalars(select(Media).where(Media.unit_id == unit.id)), key=lambda m: (m.created_at, m.id)
    )
    media_rows = [
        MediaCsvRow(m.id, m.phase, m.room or "", m.kind, m.created_at.isoformat()) for m in media
    ]
    return scope, po_rows, media_rows
