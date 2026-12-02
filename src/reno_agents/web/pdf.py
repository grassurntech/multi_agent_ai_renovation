"""PDFs built from stored rows: the purchase order (Task 10) and the QA report (Task 13).

Everything is **drawn as text** with ``Canvas.drawString``. Nothing is parsed as markup, so a
description such as ``<b>x</b>`` or ``(a) \\ /JS`` is printed as typed and can't become a PDF
object. Text is cleaned first (control and invisible characters removed, one line) and limited to
what the PDF's standard fonts can show (Windows-1252); other characters print as ``?``. Long text
is wrapped to its column, and a word longer than the column is split.

Fonts: the Grassurn tokens call for Montserrat, but reportlab can only embed TrueType files and
the vendored Montserrat is WOFF2, so the PDFs use the standard Helvetica. Dropping TrueType
Montserrat files into ``static/fonts/`` and registering them in ``_FONT``/``_BOLD`` below is the
only change a fork needs.

The output is deterministic (``invariant=1``: no timestamp or random id), so the same input gives
the same bytes.
"""

import io
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from reportlab.lib.colors import Color, white  # type: ignore[import-untyped]
from reportlab.lib.pagesizes import A4  # type: ignore[import-untyped]
from reportlab.pdfbase.pdfmetrics import stringWidth  # type: ignore[import-untyped]
from reportlab.pdfgen.canvas import Canvas  # type: ignore[import-untyped]

from reno_agents.config import Settings
from reno_agents.db.models import PurchaseOrder, Unit

_FONT = "Helvetica"
_BOLD = "Helvetica-Bold"

PAGE_W, PAGE_H = A4
MARGIN = 40.0
BAND_H = 64.0
FOOTER_Y = 24.0
BLACK = Color(0, 0, 0)
INK = Color(0.04, 0.04, 0.04)  # --black
GRAY = Color(0.294, 0.333, 0.388)  # --gray-600
RULE = Color(0.898, 0.906, 0.922)  # --gray-200
TEAL_LIGHT = Color(0.482, 0.71, 0.694)  # --teal-light
WATERMARK = Color(0.9, 0.9, 0.9)

DRAFT_MARK = "Draft — not issued"
_BODY = 9.0
_LEADING = 12.0


@dataclass(frozen=True)
class PoPdfLine:
    """One PO line as the PDF shows it. Plain values: the PDF is built before the session ends."""

    sku: str
    description: str
    qty: int
    unit_cost: Decimal
    amount: Decimal


def clean_text(text: object) -> str:
    """One printable line the standard fonts can show.

    Control, format (zero-width, bidi) and line-break characters are removed or turned into a
    space; anything outside Windows-1252 becomes ``?``.
    """
    out: list[str] = []
    for ch in str(text):
        category = unicodedata.category(ch)
        if ch.isspace() or category in {"Zl", "Zp"}:
            out.append(" ")
        elif category in {"Cc", "Cf", "Cs", "Co", "Cn"}:
            continue
        else:
            out.append(ch)
    line = " ".join("".join(out).split())
    return line.encode("cp1252", errors="replace").decode("cp1252")


def wrap_text(text: str, font: str, size: float, width: float) -> list[str]:
    """``text`` as lines no wider than ``width`` points. Always at least one (possibly empty).

    Words wrap at spaces; a single word wider than the line is split between characters.
    """
    lines: list[str] = []
    current = ""
    for word in clean_text(text).split(" "):
        if not word:
            continue
        while stringWidth(word, font, size) > width:
            fit = 1
            while fit < len(word) and stringWidth(word[: fit + 1], font, size) <= width:
                fit += 1
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:fit])
            word = word[fit:]
        candidate = f"{current} {word}" if current else word
        if current and stringWidth(candidate, font, size) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current or not lines:
        lines.append(current)
    return lines


def po_number(po: PurchaseOrder) -> str:
    """The short number printed on the PO: the first 8 characters of its id."""
    return "PO " + clean_text(po.id).replace("-", "")[:8].upper()


def money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _date(value: object) -> str:
    return value.date().isoformat() if isinstance(value, datetime) else str(value or "—")


class _Page:
    """The cursor over a PDF's pages: the header band, the draft watermark and the footer."""

    def __init__(self, canvas: Canvas, *, draft: bool, on_new_page: Callable[["_Page"], None]):
        self.c = canvas
        self.draft = draft
        self.on_new_page = on_new_page
        self.number = 0
        self.y = 0.0
        self.new_page()

    def new_page(self) -> None:
        if self.number:
            self._footer()
            self.c.showPage()
        self.number += 1
        self._decorate()
        self.y = PAGE_H - BAND_H - 28
        self.on_new_page(self)

    def finish(self) -> None:
        self._footer()
        self.c.showPage()
        self.c.save()

    def ensure(self, height: float) -> None:
        if self.y - height < FOOTER_Y + 24:
            self.new_page()

    def _decorate(self) -> None:
        c = self.c
        if self.draft:  # first, so the page's text sits on top of it
            c.saveState()
            c.setFillColor(WATERMARK)
            c.setFont(_BOLD, 52)
            c.translate(PAGE_W / 2, PAGE_H / 2)
            c.rotate(40)
            c.drawCentredString(0, 0, DRAFT_MARK)
            c.restoreState()
        c.setFillColor(BLACK)
        c.rect(0, PAGE_H - BAND_H, PAGE_W, BAND_H, stroke=0, fill=1)
        c.setFillColor(white)
        c.setFont(_BOLD, 15)
        c.drawString(MARGIN, PAGE_H - BAND_H / 2 - 5, "GRASSURN TECH")
        c.setFillColor(TEAL_LIGHT)
        c.setFont(_FONT, 9)
        c.drawRightString(PAGE_W - MARGIN, PAGE_H - BAND_H / 2 - 3, "Reno Agents")

    def _footer(self) -> None:
        self.c.setFillColor(GRAY)
        self.c.setFont(_FONT, 8)
        self.c.drawRightString(PAGE_W - MARGIN, FOOTER_Y, f"Page {self.number}")


def po_pdf(po: PurchaseOrder, lines: Sequence[PoPdfLine], unit: Unit, settings: Settings) -> bytes:
    """The purchase order as an A4 PDF: supplier, lines, total and status.

    A draft PO carries the "Draft — not issued" watermark on every page. ``lines`` are plain
    values; ``po`` and ``unit`` are read here, so build the PDF while the session is open.
    """
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=A4, pageCompression=1, invariant=1)
    number = po_number(po)
    canvas.setTitle(f"Purchase order {number}")
    canvas.setAuthor("Reno Agents")
    draft = po.status != "issued"

    columns = _columns()

    def table_head(page: _Page) -> None:
        if page.number == 1:
            return
        _table_header(page, columns, settings)

    page = _Page(canvas, draft=draft, on_new_page=table_head)
    c = page.c

    c.setFillColor(INK)
    c.setFont(_BOLD, 18)
    c.drawString(MARGIN, page.y, "Purchase order")
    c.setFont(_FONT, 11)
    c.setFillColor(GRAY)
    c.drawRightString(PAGE_W - MARGIN, page.y, number)
    page.y -= 26

    status = "Issued" if po.status == "issued" else "Draft"
    meta: list[tuple[str, str]] = [
        ("Supplier", po.supplier),
        ("Unit", f"{unit.code} · {unit.label}"),
        ("Status", status),
        ("Created", _date(po.created_at)),
        ("Expected delivery", _date(po.expected_delivery)),
    ]
    if po.status == "issued":
        meta.append(("Signed", _date(po.signed_at)))
    label_w = 110.0
    value_w = PAGE_W - 2 * MARGIN - label_w
    for label, value in meta:
        value_lines = wrap_text(value, _FONT, 10, value_w)
        page.ensure(_LEADING * len(value_lines) + 4)
        c.setFillColor(GRAY)
        c.setFont(_FONT, 9)
        c.drawString(MARGIN, page.y, label)
        c.setFillColor(INK)
        c.setFont(_FONT, 10)
        for piece in value_lines:
            c.drawString(MARGIN + label_w, page.y, piece)
            page.y -= _LEADING + 1
        page.y -= 2

    page.y -= 10
    page.ensure(60)
    _table_header(page, columns, settings)
    for line in lines:
        _table_row(page, columns, line)

    page.ensure(46)
    c.setStrokeColor(INK)
    c.setLineWidth(1)
    c.line(MARGIN, page.y + 8, PAGE_W - MARGIN, page.y + 8)
    page.y -= 10
    c.setFillColor(INK)
    c.setFont(_BOLD, 11)
    c.drawString(MARGIN, page.y, f"Total ({clean_text(settings.currency)})")
    c.drawRightString(PAGE_W - MARGIN, page.y, money(po.total))
    page.finish()
    return buffer.getvalue()


@dataclass(frozen=True)
class _Columns:
    sku: float
    description: float
    qty_right: float
    cost_right: float
    amount_right: float
    description_width: float


def _columns() -> _Columns:
    right = PAGE_W - MARGIN
    amount_right = right
    cost_right = right - 82
    qty_right = cost_right - 76
    description_x = MARGIN + 64
    return _Columns(
        sku=MARGIN,
        description=description_x,
        qty_right=qty_right,
        cost_right=cost_right,
        amount_right=amount_right,
        description_width=qty_right - 34 - description_x,
    )


def _table_header(page: _Page, cols: _Columns, settings: Settings) -> None:
    c = page.c
    page.ensure(30)
    c.setFillColor(GRAY)
    c.setFont(_BOLD, 8)
    c.drawString(cols.sku, page.y, "SKU")
    c.drawString(cols.description, page.y, "Description")
    c.drawRightString(cols.qty_right, page.y, "Qty")
    c.drawRightString(cols.cost_right, page.y, f"Unit cost ({clean_text(settings.currency)})")
    c.drawRightString(cols.amount_right, page.y, f"Amount ({clean_text(settings.currency)})")
    page.y -= 6
    c.setStrokeColor(RULE)
    c.setLineWidth(0.8)
    c.line(MARGIN, page.y, PAGE_W - MARGIN, page.y)
    page.y -= _LEADING + 2


def _table_row(page: _Page, cols: _Columns, line: PoPdfLine) -> None:
    c = page.c
    sku_lines = wrap_text(line.sku, _FONT, _BODY, cols.description - cols.sku - 6)
    text_lines = wrap_text(line.description, _FONT, _BODY, cols.description_width)
    height = max(len(sku_lines), len(text_lines)) * _LEADING
    page.ensure(height + 6)
    top = page.y
    c.setFillColor(INK)
    c.setFont(_FONT, _BODY)
    for i, piece in enumerate(sku_lines):
        c.drawString(cols.sku, top - i * _LEADING, piece)
    for i, piece in enumerate(text_lines):
        c.drawString(cols.description, top - i * _LEADING, piece)
    c.drawRightString(cols.qty_right, top, str(line.qty))
    c.drawRightString(cols.cost_right, top, money(line.unit_cost))
    c.drawRightString(cols.amount_right, top, money(line.amount))
    page.y = top - height - 4
    c.setStrokeColor(RULE)
    c.setLineWidth(0.4)
    c.line(MARGIN, page.y + 2, PAGE_W - MARGIN, page.y + 2)
    page.y -= 6


# --- the QA report -----------------------------------------------------------------------------

_ZERO_COST_NOTE = (
    "Some lines that deviate have no cost on file (for example parts still to be sourced). The "
    "scope figure is the larger of the cost-weighted share of deviating lines and the share of "
    "no-cost lines that deviate, so a single such line can show 100%."
)


@dataclass(frozen=True)
class QaPdfLine:
    """One approved line's verdict as the QA PDF shows it (``verdict`` is already a label)."""

    room: str
    description: str
    verdict: str
    note: str
    deviates: bool


@dataclass(frozen=True)
class QaPdfReport:
    """A stored QA report as plain values, so the PDF can be built without the ORM rows.

    ``result`` and ``decision`` are the stored values (``flagged``, ``pending`` ...); the PDF
    turns them into words. ``flags`` names the figures over ``threshold`` percent. Lines in
    ``not_verifiable`` and ``rework`` are one-line descriptions. ``zero_cost_deviation`` is true
    when a deviating line has no cost, which adds the note on how the scope figure is worked out.
    """

    number: str
    result: str
    decision: str
    created: str
    scope: Decimal
    photo: Decimal
    budget: Decimal
    timeline: Decimal
    flags: tuple[str, ...]
    threshold: Decimal
    budget_spent: Decimal
    budget_approved: Decimal
    planned_finish: date
    actual_finish: date | None
    lines: Sequence[QaPdfLine]
    not_verifiable: Sequence[str]
    photos_not_verifiable: int
    rework: Sequence[str]
    summary: str
    review_note: str
    reviewer: str
    model: str
    zero_cost_deviation: bool


def _words(value: str) -> str:
    """``needs_evidence`` -> ``Needs evidence``."""
    return value.replace("_", " ").capitalize()


def _pct(value: Decimal) -> str:
    return f"{value:.2f}%"


def _heading(page: _Page, title: str) -> None:
    page.ensure(54)
    page.y -= 10
    page.c.setFillColor(INK)
    page.c.setFont(_BOLD, 12)
    page.c.drawString(MARGIN, page.y, title)
    page.y -= 8
    page.c.setStrokeColor(RULE)
    page.c.setLineWidth(0.8)
    page.c.line(MARGIN, page.y, PAGE_W - MARGIN, page.y)
    page.y -= _LEADING + 2


def _paragraph(
    page: _Page,
    text: str,
    *,
    x: float = MARGIN,
    width: float = PAGE_W - 2 * MARGIN,
    color: Color = INK,
) -> None:
    page.c.setFillColor(color)
    page.c.setFont(_FONT, 10)
    for piece in wrap_text(text, _FONT, 10, width):
        page.ensure(_LEADING + 2)
        page.c.drawString(x, page.y, piece)
        page.y -= _LEADING + 1
    page.y -= 2


def qa_report_pdf(report: QaPdfReport, unit: Unit, settings: Settings) -> bytes:
    """The QA report as an A4 PDF: result, the four deviation figures, verdicts and notes.

    Same look and rules as ``po_pdf`` (text only, wrapped, Windows-1252, deterministic).
    """
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=A4, pageCompression=1, invariant=1)
    canvas.setTitle(f"QA report {report.number}")
    canvas.setAuthor("Reno Agents")
    page = _Page(canvas, draft=False, on_new_page=lambda _page: None)
    c = page.c

    c.setFillColor(INK)
    c.setFont(_BOLD, 18)
    c.drawString(MARGIN, page.y, "QA report")
    c.setFont(_FONT, 11)
    c.setFillColor(GRAY)
    c.drawRightString(PAGE_W - MARGIN, page.y, report.number)
    page.y -= 26

    meta: list[tuple[str, str]] = [
        ("Unit", f"{unit.code} · {unit.label}"),
        ("Result", _words(report.result)),
        ("Decision", _words(report.decision)),
        ("Report date", report.created),
        ("Checked by", report.model),
    ]
    if report.reviewer:
        meta.append(("Reviewer", report.reviewer))
    label_w = 110.0
    for label, value in meta:
        value_lines = wrap_text(value, _FONT, 10, PAGE_W - 2 * MARGIN - label_w)
        page.ensure(_LEADING * len(value_lines) + 4)
        c.setFillColor(GRAY)
        c.setFont(_FONT, 9)
        c.drawString(MARGIN, page.y, label)
        c.setFillColor(INK)
        c.setFont(_BOLD if label == "Result" else _FONT, 10)
        for piece in value_lines:
            c.drawString(MARGIN + label_w, page.y, piece)
            page.y -= _LEADING + 1
        page.y -= 2

    _heading(page, "Deviation figures")
    limit = format(report.threshold.normalize(), "f")
    for name, key, figure in (
        ("Scope deviation", "scope", report.scope),
        ("Photo deviation", "photo", report.photo),
        ("Budget deviation", "budget", report.budget),
        ("Timeline deviation", "timeline", report.timeline),
    ):
        page.ensure(_LEADING + 4)
        c.setFillColor(INK)
        c.setFont(_FONT, 10)
        c.drawString(MARGIN, page.y, name)
        c.setFont(_BOLD, 10)
        c.drawString(MARGIN + 130, page.y, _pct(figure))
        if key in report.flags:
            c.setFont(_FONT, 9)
            c.drawString(MARGIN + 200, page.y, "Flagged")
        page.y -= _LEADING + 2
    page.y -= 4
    currency = clean_text(settings.currency)
    _paragraph(
        page,
        f"Spent {money(report.budget_spent)} of {money(report.budget_approved)} {currency} "
        f"approved. Planned finish {report.planned_finish.isoformat()}, "
        f"actual finish {report.actual_finish.isoformat() if report.actual_finish else '—'}. "
        f"Flag threshold now: {limit}%.",
        color=GRAY,
    )
    if report.zero_cost_deviation:
        _paragraph(page, _ZERO_COST_NOTE, color=GRAY)

    if report.summary:
        _heading(page, "Summary")
        _paragraph(page, report.summary)
    if report.review_note:
        _heading(page, "Reviewer's note")
        _paragraph(page, report.review_note)

    _heading(page, "Line verdicts")
    cols = (MARGIN, MARGIN + 66, MARGIN + 250, MARGIN + 350)
    widths = (60.0, 178.0, 94.0, PAGE_W - MARGIN - (MARGIN + 350))
    c.setFillColor(GRAY)
    c.setFont(_BOLD, 8)
    for x, title in zip(cols, ("Room", "Line", "Verdict", "Note"), strict=True):
        c.drawString(x, page.y, title)
    page.y -= _LEADING + 2
    if not report.lines:
        _paragraph(page, "No lines.", color=GRAY)
    for line in report.lines:
        cells = [
            wrap_text(text, _FONT, _BODY, width)
            for text, width in zip(
                (line.room, line.description, line.verdict, line.note), widths, strict=True
            )
        ]
        height = max(len(cell) for cell in cells) * _LEADING
        page.ensure(height + 6)
        top = page.y
        c.setFillColor(INK)
        for x, cell in zip(cols, cells, strict=True):
            c.setFont(_BOLD if line.deviates and x == cols[2] else _FONT, _BODY)
            for i, piece in enumerate(cell):
                c.drawString(x, top - i * _LEADING, piece)
        page.y = top - height - 4
        c.setStrokeColor(RULE)
        c.setLineWidth(0.4)
        c.line(MARGIN, page.y + 2, PAGE_W - MARGIN, page.y + 2)
        page.y -= 6

    if report.not_verifiable or report.photos_not_verifiable:
        _heading(page, "Not verifiable")
        for item in report.not_verifiable:
            _paragraph(page, f"- {item}")
        if report.photos_not_verifiable:
            _paragraph(page, f"{report.photos_not_verifiable} photo comparison(s) not verifiable.")
    if report.rework:
        _heading(page, "Recommended rework")
        for item in report.rework:
            _paragraph(page, f"- {item}")
    page.finish()
    return buffer.getvalue()
