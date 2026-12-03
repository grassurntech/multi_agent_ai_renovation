"""P3QA-FWEB unit tests: web/forms.py, web/security.py (+ passwords), web/bundle.py, web/pdf.py,
web/paging.py and the small helpers in web/deps.py and web/routes/auth.py. Boundaries first."""

import csv
import importlib.util
import io
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.web import paging
from reno_agents.web.bundle import (
    BUNDLE_FILES,
    MediaCsvRow,
    PoCsvRow,
    ScopeCsvRow,
    qa_bundle_zip,
    safe_csv_cell,
)
from reno_agents.web.deps import _local_path, login_redirect_target
from reno_agents.web.forms import parse_date, parse_money
from reno_agents.web.pdf import (
    DRAFT_MARK,
    PoPdfLine,
    QaPdfLine,
    QaPdfReport,
    clean_text,
    po_number,
    po_pdf,
    qa_report_pdf,
    wrap_text,
)
from reno_agents.web.routes.auth import safe_next
from reno_agents.web.security import csrf_matches, new_csrf_token

REPO = Path(__file__).resolve().parents[2]


def _load(name: str) -> ModuleType:
    path = REPO / "tests" / "web" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_p3qa_fweb_units_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pdf_text = _load("pdf_text").pdf_text


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


# --- forms.parse_money ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("0", Decimal("0")),
        ("1", Decimal("1")),
        ("0.01", Decimal("0.01")),
        ("12.5", Decimal("12.5")),
        (" 7 ", Decimal("7")),
        ("999999999999", Decimal("999999999999")),
        ("999999999999.99", Decimal("999999999999.99")),
        ("000012", Decimal("12")),
    ],
)
def test_parse_money_accepts(raw: str, expected: Decimal) -> None:
    value = parse_money(raw)
    assert value == expected and isinstance(value, Decimal)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        None,
        "-1",
        "+1",
        "1e3",
        "1,000",
        "$5",
        "1.",
        ".5",
        "1.005",
        "1000000000000",
        "NaN",
        "Infinity",
        "٣",  # an Arabic-Indic digit
        "１",  # a fullwidth digit
        "1_000",
        "1 000",
        "0x10",
    ],
)
def test_parse_money_refuses(raw: str | None) -> None:
    with pytest.raises(ValueError):
        parse_money(raw)


def test_parse_money_message_names_the_field() -> None:
    with pytest.raises(ValueError, match="^invoice total is required$"):
        parse_money("", field="invoice total")
    with pytest.raises(ValueError, match="^split amount must be a number"):
        parse_money("x", field="split amount")


# --- forms.parse_date ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2024-02-29", date(2024, 2, 29)),
        ("0001-01-01", date(1, 1, 1)),
        ("9999-12-31", date(9999, 12, 31)),
        (" 2026-12-02 ", date(2026, 12, 2)),
    ],
)
def test_parse_date_accepts(raw: str, expected: date) -> None:
    assert parse_date(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        None,
        "2026-02-29",
        "0000-01-01",
        "2026-13-01",
        "2026-1-1",
        "26-01-01",
        "2026/01/01",
        "2026-01-01T00:00",
        "20260101",
        "２０２６-01-01",
    ],
)
def test_parse_date_refuses(raw: str | None) -> None:
    with pytest.raises(ValueError, match="^when "):
        parse_date(raw, field="when")


# --- passwords / security ----------------------------------------------------------------------


@pytest.mark.parametrize("length", [12, 13, 255, 256])
def test_password_rule_boundaries_ok(length: int) -> None:
    passwords.check_password_rule("a" * length)
    stored = passwords.hash_password("a" * length)
    assert passwords.verify_password("a" * length, stored)
    assert not passwords.verify_password("a" * (length - 1), stored)


@pytest.mark.parametrize("length", [0, 1, 11, 257, 10_000])
def test_password_rule_boundaries_refused(length: int) -> None:
    with pytest.raises(ValueError, match="12 to 256"):
        passwords.hash_password("a" * length)


def test_password_rule_counts_characters_not_bytes() -> None:
    passwords.check_password_rule("é" * 12)  # 24 bytes, 12 characters
    with pytest.raises(ValueError):
        passwords.check_password_rule("\U0001f600" * 11)


def test_hash_format_and_salt_is_random() -> None:
    a = passwords.hash_password("correct horse battery")
    b = passwords.hash_password("correct horse battery")
    assert a != b
    parts = a.split("$")
    assert parts[0] == "scrypt" and parts[2:4] == ["8", "1"] and len(parts) == 6


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "",
        "plain",
        "scrypt$x$8$1$AAAA$AAAA",
        "scrypt$3$8$1$AAAAAAAAAAA=$" + "A" * 88,  # n not a power of two
        "scrypt$1048576$8$1$AAAAAAAAAAA=$" + "A" * 88,  # n over the cap
        "bcrypt$2b$12$abc",
    ],
)
def test_verify_password_rejects_unusable_hashes(stored: str | None) -> None:
    assert passwords.verify_password("whatever password", stored) is False


def test_verify_password_over_long_input_is_false_not_error() -> None:
    stored = passwords.hash_password("a" * 256)
    assert passwords.verify_password("a" * 257, stored) is False
    assert passwords.verify_password("a" * 100_000, stored) is False


def test_needs_rehash() -> None:
    assert passwords.needs_rehash(None)
    assert passwords.needs_rehash("garbage")
    current = passwords.hash_password("correct horse battery")
    assert not passwords.needs_rehash(current)


def _req(session: dict[str, Any]) -> Any:
    return SimpleNamespace(session=session)


@pytest.mark.parametrize(
    "session, sent, ok",
    [
        ({"csrf": "abc"}, "abc", True),
        ({"csrf": "abc"}, "abd", False),
        ({"csrf": "abc"}, "", False),
        ({"csrf": "abc"}, None, False),
        ({"csrf": ""}, "", False),
        ({}, "abc", False),
        ({"csrf": 123}, "123", False),
        ({"csrf": "abc"}, "abc ", False),
    ],
)
def test_csrf_matches(session: dict[str, Any], sent: str | None, ok: bool) -> None:
    assert csrf_matches(_req(session), sent) is ok  # type: ignore[arg-type]


def test_csrf_token_is_long_and_random() -> None:
    tokens = {new_csrf_token() for _ in range(50)}
    assert len(tokens) == 50 and all(len(t) >= 40 for t in tokens)


# --- safe redirects -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target, expected",
    [
        (None, "/"),
        ("", "/"),
        ("/", "/"),
        ("/units/1", "/units/1"),
        ("units/1", "/"),
        ("//evil.example.com", "/"),
        ("/\\evil.example.com", "/"),
        ("https://evil.example.com/", "/"),
        ("/a\tb", "/"),
        ("/a\x7fb", "/"),
        ("/a\\b", "/"),
    ],
)
def test_safe_next(target: str | None, expected: str) -> None:
    assert safe_next(target) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        (None, None),
        ("", None),
        ("http://testserver/units/1?x=1", "/units/1?x=1"),
        ("https://evil.example.com//evil", None),
        ("/units/1", "/units/1"),
        ("javascript:alert(1)", None),
    ],
)
def test_local_path(url: str | None, expected: str | None) -> None:
    assert _local_path(url) == expected


def test_login_redirect_target_quotes_everything() -> None:
    assert login_redirect_target("/a?b=c&d=e") == "/login?next=%2Fa%3Fb%3Dc%26d%3De"


# --- paging -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "total, page, pages, prev_url, next_url",
    [
        (0, 1, 1, None, None),
        (1, 1, 1, None, None),
        (50, 1, 1, None, None),
        (51, 1, 2, None, "/?page=2"),
        (51, 2, 2, "/", None),
        (100, 3, 2, "/?page=2", None),  # past the end: previous goes to the last page
        (101, 2, 3, "/", "/?page=3"),
    ],
)
def test_make_pager(
    total: int, page: int, pages: int, prev_url: str | None, next_url: str | None
) -> None:
    pager = paging.make_pager("/", {}, page, total)
    assert (pager.pages, pager.prev_url, pager.next_url) == (pages, prev_url, next_url)


def test_pager_keeps_filters_and_page_slice() -> None:
    pager = paging.make_pager("/", {"stage": "draft", "at_risk": "1"}, 1, 120)
    assert pager.next_url == "/?stage=draft&at_risk=1&page=2"
    items = list(range(120))
    assert paging.page_slice(items, 1) == items[:50]
    assert paging.page_slice(items, 3) == items[100:]
    assert paging.page_slice(items, 4) == []


# --- bundle.safe_csv_cell -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "=1+1",
        "+1",
        "+",
        "-",
        "-x",
        "--1",
        "-1e5",
        "@SUM(A1)",
        "\t=1",
        "\r=1",
        "\n=1",
        " =1",
        " =1",
        "﻿=1",
        "​=1",
        "‮=1",
        "＝1",  # fullwidth equals sign
        "﹦1",  # small form equals sign
        "−1",  # minus sign
        '=HYPERLINK("http://example.com","x")',
    ],
)
def test_safe_csv_cell_neutralises(value: str) -> None:
    assert safe_csv_cell(value) == "'" + value


@pytest.mark.parametrize(
    "value", ["", "plain", "-5", "-5.00", "0", "12.50", "Kitchen", "a=b", "1-2", "|cmd"]
)
def test_safe_csv_cell_leaves_harmless_alone(value: str) -> None:
    assert safe_csv_cell(value) == value


def test_safe_csv_cell_is_idempotent_on_its_output() -> None:
    once = safe_csv_cell("=1")
    assert safe_csv_cell(once) == once


def _scope(**kw: str) -> ScopeCsvRow:
    base = dict.fromkeys((f.name for f in ScopeCsvRow.__dataclass_fields__.values()), "")
    base.update(kw)
    return ScopeCsvRow(**base)


def test_bundle_zip_members_order_and_determinism() -> None:
    scope = [_scope(line_id="L1", description="=cmd|' /C calc'!A0", total="-5.00")]
    pos = [PoCsvRow("P1", "@Supplier", "issued", "", "SKU-1", "2", "1.00", "2.00")]
    media = [MediaCsvRow("M1", "after", "+Kitchen", "photo", "2026-12-01T00:00:00")]
    a = qa_bundle_zip(report_pdf=b"%PDF-1.4", scope=scope, purchase_orders=pos, media=media)
    b = qa_bundle_zip(report_pdf=b"%PDF-1.4", scope=scope, purchase_orders=pos, media=media)
    assert a == b
    with zipfile.ZipFile(io.BytesIO(a)) as zf:
        assert tuple(zf.namelist()) == BUNDLE_FILES
        assert zf.testzip() is None
        assert zf.read("qa-report.pdf") == b"%PDF-1.4"
        rows = {
            name: list(csv.reader(io.StringIO(zf.read(name).decode("utf-8"))))
            for name in BUNDLE_FILES[1:]
        }
    scope_rows = rows["approved-scope.csv"]
    assert scope_rows[0][0] == "line_id"
    assert scope_rows[1][2] == "'=cmd|' /C calc'!A0"
    assert scope_rows[1][11] == "-5.00"
    assert rows["purchase-orders.csv"][1][1] == "'@Supplier"
    assert rows["media-index.csv"][1][2] == "'+Kitchen"
    assert rows["media-index.csv"][0] == ["id", "phase", "room", "kind", "created_at"]


def test_bundle_zip_with_no_rows_has_headers_only() -> None:
    data = qa_bundle_zip(report_pdf=b"", scope=[], purchase_orders=[], media=[])
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for name in BUNDLE_FILES[1:]:
            assert zf.read(name).decode().count("\r\n") == 1


def test_bundle_cell_with_newline_stays_one_record() -> None:
    scope = [_scope(line_id="L1", description="line one\n=2+2")]
    data = qa_bundle_zip(report_pdf=b"", scope=scope, purchase_orders=[], media=[])
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        rows = list(csv.reader(io.StringIO(zf.read("approved-scope.csv").decode())))
    assert len(rows) == 2 and rows[1][2] == "line one\n=2+2"


# --- pdf ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", ""),
        ("a\nb\tc", "a b c"),
        ("x​y", "xy"),
        ("a b", "a b"),
        ("‮evil", "evil"),
        ("café", "café"),
        ("中", "?"),
        ("  lots   of   space ", "lots of space"),
        ("(a) \\ /JS <b>", "(a) \\ /JS <b>"),
        (None, "None"),
    ],
)
def test_pdf_clean_text(raw: object, expected: str) -> None:
    assert clean_text(raw) == expected


@pytest.mark.parametrize("width", [1.0, 20.0, 100.0, 500.0])
def test_wrap_text_never_exceeds_width_except_single_chars(width: float) -> None:
    from reportlab.pdfbase.pdfmetrics import stringWidth  # type: ignore[import-untyped]

    text = "W" * 200 + " short words here " + "x" * 50
    lines = wrap_text(text, "Helvetica", 9, width)
    assert "".join(lines).replace(" ", "") == text.replace(" ", "")
    for line in lines:
        assert len(line) == 1 or stringWidth(line, "Helvetica", 9) <= width


def test_wrap_text_empty_gives_one_empty_line() -> None:
    assert wrap_text("", "Helvetica", 9, 100) == [""]
    assert wrap_text("   ", "Helvetica", 9, 100) == [""]


def _settings() -> Settings:
    return Settings(media_root=Path("/nonexistent-p3qa"))


def _po(status: str = "draft", supplier: str = "Supplier A") -> Any:
    return SimpleNamespace(
        id="abcdef12-3456-7890-abcd-ef1234567890",
        status=status,
        supplier=supplier,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        expected_delivery=None,
        signed_at=datetime(2026, 12, 2, tzinfo=UTC) if status == "issued" else None,
        total=Decimal("1234.50"),
    )


def _unit() -> Any:
    return SimpleNamespace(code="U-PDF-1", label="Sample label")


def test_po_number_is_eight_hex() -> None:
    assert po_number(_po()) == "PO ABCDEF12"


def test_po_pdf_draft_watermark_on_every_page_and_lines() -> None:
    lines = [
        PoPdfLine(f"SKU-{i}", f"Kitchen: line {i} " + "word " * 30, 2, Decimal("1.5"), Decimal(3))
        for i in range(80)
    ]
    data = po_pdf(_po(), lines, _unit(), _settings())  # type: ignore[arg-type]
    assert data.startswith(b"%PDF")
    pages = _load("pdf_text").page_texts(data)
    assert len(pages) > 1
    assert all(DRAFT_MARK in page for page in pages)
    text = pdf_text(data)
    assert "SKU-0" in text and "SKU-79" in text and "1,234.50" in text
    assert po_pdf(_po(), lines, _unit(), _settings()) == data  # type: ignore[arg-type]


def test_po_pdf_issued_has_no_watermark_and_signed_date() -> None:
    data = po_pdf(_po("issued"), [], _unit(), _settings())  # type: ignore[arg-type]
    text = pdf_text(data)
    assert DRAFT_MARK not in text and "Issued" in text and "2026-12-02" in text


def test_po_pdf_hostile_text_is_text() -> None:
    hostile = "(x) Tj /JavaScript <script>\\ ) ( ‮\x00"
    data = po_pdf(
        _po(supplier=hostile),
        [PoPdfLine(hostile, hostile, 1, Decimal(1), Decimal(1))],
        _unit(),
        _settings(),  # type: ignore[arg-type]
    )
    assert b"/JavaScript" not in data.replace(b"\\/JavaScript", b"")
    assert "<script>" in pdf_text(data)


def _report(**kw: Any) -> QaPdfReport:
    base: dict[str, Any] = {
        "number": "QA 1",
        "result": "flagged",
        "decision": "pending",
        "created": "2026-12-01",
        "scope": Decimal("12.5"),
        "photo": Decimal("0"),
        "budget": Decimal("-3.25"),
        "timeline": Decimal("100"),
        "flags": ("scope", "timeline"),
        "threshold": Decimal("10.00"),
        "budget_spent": Decimal("100"),
        "budget_approved": Decimal("200"),
        "planned_finish": date(2026, 12, 1),
        "actual_finish": None,
        "lines": [],
        "not_verifiable": [],
        "photos_not_verifiable": 0,
        "rework": [],
        "summary": "",
        "review_note": "",
        "reviewer": "",
        "model": "fake",
        "zero_cost_deviation": False,
    }
    base.update(kw)
    return QaPdfReport(**base)


def test_qa_pdf_shows_four_figures_result_and_flags() -> None:
    text = pdf_text(qa_report_pdf(_report(), _unit(), _settings()))  # type: ignore[arg-type]
    for fragment in ("12.50%", "0.00%", "-3.25%", "100.00%", "Flagged", "Flag threshold now: 10%"):
        assert fragment in text, fragment
    assert "No lines." in text


def test_qa_pdf_many_long_lines_paginate() -> None:
    lines = [QaPdfLine("Kitchen", "x " * 150, "Partial", "n " * 200, True) for _ in range(40)]
    report = _report(lines=lines, rework=["r"] * 30, not_verifiable=["v"] * 30)
    data = qa_report_pdf(report, _unit(), _settings())  # type: ignore[arg-type]
    assert len(_load("pdf_text").page_texts(data)) > 2
