"""CSV exports and the QA evidence bundle.

Every cell of every CSV this app writes goes through ``safe_csv_cell`` (TD-001), so a value that
reached the database (inventory text, a description, a filename) can't run as a spreadsheet
formula when the file is opened.

``qa_bundle_zip`` packs the QA evidence for a unit: the QA report PDF, the approved scope, the
purchase orders and an index of the unit's media. The index holds media ids and rooms, not the
files, to keep the zip small. The rows are plain strings (the route formats them), and every cell
of every CSV, including the header row, is written through ``safe_csv_cell``. The zip is
deterministic: fixed member order, fixed timestamps.
"""

import csv
import io
import re
import unicodedata
import zipfile
from collections.abc import Sequence
from dataclasses import astuple, dataclass, fields

# OWASP CSV-injection triggers plus line feed. A lookalike (fullwidth or small form, such as
# U+FF1D or U+FE66) is checked by its NFKC form, so it counts too.
_TRIGGERS = frozenset("=+-@\t\r\n\u2212")  # U+2212 minus sign has no NFKC form
# A plain number (an exported cost or quantity) can't run as a formula, so it stays a number.
_PLAIN_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")


def _is_trigger(ch: str) -> bool:
    return ch in _TRIGGERS or unicodedata.normalize("NFKC", ch)[:1] in _TRIGGERS


def _first_visible(value: str) -> str:
    """The first character a spreadsheet may act on: blanks and invisible ones are skipped."""
    for ch in value:
        if _is_trigger(ch):
            return ch
        if ch.isspace() or unicodedata.category(ch) in ("Cf", "Cc", "Mn"):
            continue
        return ch
    return ""


def safe_csv_cell(value: str) -> str:
    """``value`` with a leading ``'`` if a spreadsheet could read it as a formula.

    Triggers are ``= + - @``, tab, CR and LF (and their lookalikes) at the start, also behind
    leading spaces or invisible characters. A plain number like ``-5.00`` is left alone.
    """
    if _PLAIN_NUMBER.fullmatch(value):
        return value
    first = _first_visible(value)
    if first and _is_trigger(first):
        return "'" + value
    return value


BUNDLE_FILES = ("qa-report.pdf", "approved-scope.csv", "purchase-orders.csv", "media-index.csv")
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # the earliest a zip can say: no clock, so the bytes repeat


@dataclass(frozen=True)
class ScopeCsvRow:
    """One approved scope line, with the QA verdict the report gave it."""

    line_id: str
    room: str
    description: str
    tier: str
    task_code: str
    primary_sku: str
    installed_sku: str
    quantity: str
    unit: str
    materials: str
    labor: str
    total: str
    status: str
    qa_verdict: str


@dataclass(frozen=True)
class PoCsvRow:
    """One purchase order line. A PO with no lines is one row with the line columns empty."""

    po_id: str
    supplier: str
    status: str
    expected_delivery: str
    sku: str
    qty: str
    unit_cost: str
    amount: str


@dataclass(frozen=True)
class MediaCsvRow:
    """One media item of the unit: where it is, never the file."""

    id: str
    phase: str
    room: str
    kind: str
    created_at: str


def _csv_bytes(header: Sequence[str], rows: Sequence[Sequence[str]]) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow([safe_csv_cell(str(cell)) for cell in header])
    for row in rows:
        writer.writerow([safe_csv_cell(str(cell)) for cell in row])
    return out.getvalue().encode("utf-8")


def _member(name: str, data: bytes) -> tuple[zipfile.ZipInfo, bytes]:
    info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info, data


def qa_bundle_zip(
    *,
    report_pdf: bytes,
    scope: Sequence[ScopeCsvRow],
    purchase_orders: Sequence[PoCsvRow],
    media: Sequence[MediaCsvRow],
) -> bytes:
    """The QA evidence bundle: ``BUNDLE_FILES`` in that order, as zip bytes."""
    parts = [
        _member("qa-report.pdf", report_pdf),
        _member(
            "approved-scope.csv",
            _csv_bytes([f.name for f in fields(ScopeCsvRow)], [astuple(r) for r in scope]),
        ),
        _member(
            "purchase-orders.csv",
            _csv_bytes([f.name for f in fields(PoCsvRow)], [astuple(r) for r in purchase_orders]),
        ),
        _member(
            "media-index.csv",
            _csv_bytes([f.name for f in fields(MediaCsvRow)], [astuple(r) for r in media]),
        ),
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for info, data in parts:
            archive.writestr(info, data)
    return buffer.getvalue()
