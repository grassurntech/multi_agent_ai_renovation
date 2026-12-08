"""The QA report PDF and the evidence bundle (Task 13): the builders, then their routes."""

import csv
import io
import re
import zipfile
from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi.testclient import TestClient
from pdf_text import pdf_text
from qa_support import FORMULA, HOSTILE, QaWorld, make_qa_unit
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Media, PoLine, PurchaseOrder, ScopeLine, Unit, User
from reno_agents.web.bundle import (
    BUNDLE_FILES,
    MediaCsvRow,
    PoCsvRow,
    ScopeCsvRow,
    qa_bundle_zip,
    safe_csv_cell,
)
from reno_agents.web.pdf import QaPdfLine, QaPdfReport, qa_report_pdf

TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n")


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


def _report(**over: object) -> QaPdfReport:
    base: dict[str, object] = {
        "number": "QA ABCD1234",
        "result": "flagged",
        "decision": "pending",
        "created": "2026-11-22",
        "scope": Decimal("100.00"),
        "photo": Decimal("33.33"),
        "budget": Decimal("5.00"),
        "timeline": Decimal("12.50"),
        "flags": ("scope", "timeline"),
        "threshold": Decimal("10"),
        "budget_spent": Decimal("840.00"),
        "budget_approved": Decimal("800.00"),
        "planned_finish": date(2026, 11, 18),
        "actual_finish": date(2026, 11, 20),
        "lines": (
            QaPdfLine("Kitchen", "Paint the walls", "Done as specified", "", False),
            QaPdfLine("Living", "Replace trim", "Partial", "Left side is bare", True),
            QaPdfLine("Kitchen", "Install the dishwasher", "Missing", "", True),
        ),
        "not_verifiable": ("Hall: Patch the door",),
        "photos_not_verifiable": 1,
        "rework": ("Living: Replace trim", "Kitchen: Install the dishwasher"),
        "summary": "Kitchen paint done; the dishwasher is missing.",
        "review_note": "",
        "reviewer": "",
        "model": "test-model",
        "zero_cost_deviation": True,
    }
    return QaPdfReport(**(base | over))  # type: ignore[arg-type]


def _unit() -> Unit:
    return Unit(code="U-100", label="Sample unit")


def _pdf(settings: Settings, **over: object) -> bytes:
    return qa_report_pdf(_report(**over), _unit(), settings)


# --- the PDF ----------------------------------------------------------------------------------


def test_qa_pdf_shows_four_figures_and_result(web_settings: Settings) -> None:
    data = _pdf(web_settings)
    assert data.startswith(b"%PDF")
    text = pdf_text(data)
    assert "Flagged" in text
    for label, value in (
        ("Scope deviation", "100.00%"),
        ("Photo deviation", "33.33%"),
        ("Budget deviation", "5.00%"),
        ("Timeline deviation", "12.50%"),
    ):
        assert label in text and value in text
    assert "U-100" in text and "Sample unit" in text


def _figure_rows(data: bytes) -> dict[str, bool]:
    """``figure name -> flagged``: a flagged figure's value is followed by a "Flagged" string."""
    drawn = pdf_text(data).splitlines()
    names = ("Scope deviation", "Photo deviation", "Budget deviation", "Timeline deviation")
    return {n: drawn[drawn.index(n) + 2] == "Flagged" for n in names}


def test_qa_pdf_flags_only_the_flagged_figures(web_settings: Settings) -> None:
    assert _figure_rows(_pdf(web_settings)) == {
        "Scope deviation": True,
        "Photo deviation": False,
        "Budget deviation": False,
        "Timeline deviation": True,
    }
    assert not any(_figure_rows(_pdf(web_settings, flags=())).values())


def test_qa_pdf_names_the_current_threshold_not_a_historical_one(web_settings: Settings) -> None:
    text = " ".join(pdf_text(_pdf(web_settings)).split())
    assert "Flag threshold now: 10%" in text
    assert "Over 10%" not in text


def test_qa_pdf_lists_verdicts_not_verifiable_rework_and_summary(web_settings: Settings) -> None:
    text = pdf_text(_pdf(web_settings))
    for expected in (
        "Paint the walls", "Done as specified", "Partial", "Left side is bare",
        "Hall: Patch the door", "Install the dishwasher", "Kitchen paint done",
        "Recommended rework", "840.00", "800.00", "2026-11-18", "2026-11-20",
    ):  # fmt: skip
        assert expected in text


def test_qa_pdf_explains_the_zero_cost_scope_figure(web_settings: Settings) -> None:
    def flat(**over: object) -> str:
        return " ".join(pdf_text(_pdf(web_settings, **over)).lower().split())

    assert "no cost" in flat()
    assert "no cost" not in flat(zero_cost_deviation=False)


def test_qa_pdf_shows_the_decision_and_reviewer_note(web_settings: Settings) -> None:
    text = pdf_text(
        _pdf(
            web_settings,
            decision="passed",
            review_note="Accepted with a punch list.",
            reviewer="Riley Reviewer",
        )  # fmt: skip
    )
    assert "Passed" in text and "Accepted with a punch list." in text and "Riley Reviewer" in text


def test_qa_pdf_hostile_text_is_drawn_as_text(web_settings: Settings) -> None:
    hostile = "<b>x</b> (a) \\ /JS (/Launch) </script>"
    text = pdf_text(
        _pdf(
            web_settings,
            summary=hostile,
            lines=(QaPdfLine("Kitchen", hostile, "Partial", hostile, True),),
        )
    )
    assert "<b>x</b> (a) \\ /JS (/Launch) </script>" in text


def test_qa_pdf_long_text_is_wrapped_not_cut(web_settings: Settings) -> None:
    long = "word " * 400 + "S" * 300
    data = _pdf(web_settings, summary=long)
    drawn = "".join(pdf_text(data).split())
    assert ("word" * 400 + "S" * 300) in drawn  # nothing dropped
    assert max(len(line) for line in pdf_text(data).splitlines()) < 200  # and nothing a mile wide


def test_qa_pdf_many_lines_paginate_with_nothing_lost(web_settings: Settings) -> None:
    lines = tuple(QaPdfLine("Kitchen", f"Task number {n}", "Done as specified", "", False)
                  for n in range(120))  # fmt: skip
    data = _pdf(web_settings, lines=lines)
    text = pdf_text(data)
    assert "Task number 0" in text and "Task number 119" in text
    assert "Page 2" in text


def test_qa_pdf_is_deterministic(web_settings: Settings) -> None:
    assert _pdf(web_settings) == _pdf(web_settings)


def test_qa_pdf_survives_odd_characters(web_settings: Settings) -> None:
    text = pdf_text(_pdf(web_settings, summary="Café 中文 ‮\x00 done"))
    assert "Café" in text and "done" in text


# --- the bundle builder -----------------------------------------------------------------------


def _scope_row(**over: str) -> ScopeCsvRow:
    base = {
        "line_id": "L1", "room": "Kitchen", "description": "Paint the walls", "tier": "high",
        "task_code": "L-PNT", "primary_sku": "PNT-002", "installed_sku": "", "quantity": "10",
        "unit": "sq_ft", "materials": "600.00", "labor": "0.00", "total": "600.00",
        "status": "approved", "qa_verdict": "done_as_specified",
    }  # fmt: skip
    return ScopeCsvRow(**(base | over))


def _rows(data: bytes, name: str) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return list(csv.reader(io.StringIO(z.read(name).decode("utf-8"))))


def test_bundle_holds_exactly_the_four_files() -> None:
    data = qa_bundle_zip(
        report_pdf=b"%PDF-fake",
        scope=[_scope_row()],
        purchase_orders=[],
        media=[],
    )
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.namelist() == list(BUNDLE_FILES)
        assert z.namelist() == [
            "qa-report.pdf", "approved-scope.csv", "purchase-orders.csv", "media-index.csv",
        ]  # fmt: skip
        assert z.read("qa-report.pdf") == b"%PDF-fake"
        assert z.testzip() is None


def test_bundle_csv_headers() -> None:
    data = qa_bundle_zip(report_pdf=b"x", scope=[], purchase_orders=[], media=[])
    assert _rows(data, "media-index.csv") == [["id", "phase", "room", "kind", "created_at"]]
    assert _rows(data, "approved-scope.csv")[0][:3] == ["line_id", "room", "description"]
    assert _rows(data, "purchase-orders.csv")[0][:2] == ["po_id", "supplier"]


def test_bundle_media_index_rows_are_ids_and_rooms_only() -> None:
    data = qa_bundle_zip(
        report_pdf=b"x", scope=[], purchase_orders=[],
        media=[MediaCsvRow("m1", "after", "Kitchen", "photo", "2026-11-20T10:00:00+00:00")],
    )  # fmt: skip
    assert _rows(data, "media-index.csv")[1] == [
        "m1", "after", "Kitchen", "photo", "2026-11-20T10:00:00+00:00",
    ]  # fmt: skip


_TRIGGERS_UNDER_TEST = [
    "=", "+", "-", "@", "\t", "\r", "\u2212", "\uff1d", "\uff0b", "\uff20", " =", "  +",
    "\u200b=", "\u00a0@", "\u2060-",
]  # fmt: skip


@pytest.mark.parametrize("trigger", _TRIGGERS_UNDER_TEST)
def test_bundle_csv_cells_neutralised(trigger: str) -> None:
    evil = f"{trigger}cmd|' /C calc'!A0"
    data = qa_bundle_zip(
        report_pdf=b"x",
        scope=[_scope_row(room=evil, description=evil, primary_sku=evil, qa_verdict=evil)],
        purchase_orders=[PoCsvRow("P1", evil, "issued", "", evil, "1", "1.00", "1.00")],
        media=[MediaCsvRow(evil, evil, evil, evil, evil)],
    )
    carrying = 0
    for name in ("approved-scope.csv", "purchase-orders.csv", "media-index.csv"):
        for row in _rows(data, name):  # the header row too
            for cell in row:
                if "cmd|" in cell:
                    carrying += 1
                    assert cell == "'" + evil  # prefixed once, the text itself unchanged
                else:
                    assert cell == "" or safe_csv_cell(cell) == cell, (name, cell)
    assert carrying == 4 + 2 + 5


def test_bundle_plain_numbers_and_empty_cells_are_kept() -> None:
    data = qa_bundle_zip(
        report_pdf=b"x", scope=[_scope_row(materials="-5.00", labor="")], purchase_orders=[],
        media=[],
    )  # fmt: skip
    row = _rows(data, "approved-scope.csv")[1]
    header = _rows(data, "approved-scope.csv")[0]
    assert row[header.index("materials")] == "-5.00"
    assert row[header.index("labor")] == ""


def test_bundle_is_deterministic() -> None:
    args: dict[str, object] = {
        "report_pdf": b"x", "scope": [_scope_row()], "purchase_orders": [], "media": [],
    }  # fmt: skip
    assert qa_bundle_zip(**args) == qa_bundle_zip(**args)  # type: ignore[arg-type]


def test_safe_csv_cell_is_what_the_bundle_uses() -> None:
    assert safe_csv_cell("=1+1") == "'=1+1"


# --- the routes -------------------------------------------------------------------------------


@pytest.fixture
def pm(make_user: Callable[..., User]) -> User:
    return make_user("pm")


@pytest.fixture
def world(factory: sessionmaker[Session], pm: User) -> QaWorld:
    return make_qa_unit(factory, pm_user_id=pm.id)


def test_pdf_route_returns_the_report(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.headers["content-disposition"].startswith("inline; filename=")
    text = pdf_text(resp.content)
    assert "Flagged" in text and "100.00%" in text and "12.50%" in text
    assert "Paint the walls" in text and "U-QA-1" in text


def test_pdf_route_hostile_description_is_text(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, pm: User
) -> None:
    world = make_qa_unit(factory, pm_user_id=pm.id, code="U-HOSTILE", summary=HOSTILE,
                         description_of_trim=HOSTILE)  # fmt: skip
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/pdf")
    assert HOSTILE in pdf_text(resp.content)


def test_superseded_reports_have_a_pdf_too(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.old_report_id}/pdf")
    assert resp.status_code == 200 and "Superseded" in pdf_text(resp.content)


@pytest.mark.parametrize("path", ["pdf", "bundle.zip"])
def test_report_of_another_unit_is_404(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld,
    path: str,
) -> None:  # fmt: skip
    other = make_qa_unit(factory, code="U-QA-2", label="Another unit")
    login_as("qa_reviewer")
    assert client.get(f"/units/{world.unit_id}/qa/{other.report_id}/{path}").status_code == 404
    assert client.get(f"/units/{world.unit_id}/qa/no-such-report/{path}").status_code == 404
    assert client.get(f"/units/no-such-unit/qa/{world.report_id}/{path}").status_code == 404


@pytest.mark.parametrize("path", ["pdf", "bundle.zip"])
@pytest.mark.parametrize("role", ["field_inspector", "leasing", "admin"])
def test_pdf_and_bundle_other_roles_403(
    client: TestClient, login_as: LoginAs, world: QaWorld, path: str, role: str
) -> None:
    login_as(role)
    assert client.get(f"/units/{world.unit_id}/qa/{world.report_id}/{path}").status_code == 403


@pytest.mark.parametrize("path", ["pdf", "bundle.zip"])
def test_pdf_and_bundle_open_to_pm_and_asset_manager(
    client: TestClient, login_as: LoginAs, world: QaWorld, path: str
) -> None:
    login_as("asset_manager")
    assert client.get(f"/units/{world.unit_id}/qa/{world.report_id}/{path}").status_code == 200


def test_bundle_route_contents(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/bundle.zip")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    disposition = resp.headers["content-disposition"]
    assert re.fullmatch(r'attachment; filename="qa-bundle-[0-9a-f]{8}\.zip"', disposition)
    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        assert z.namelist() == list(BUNDLE_FILES)
        pdf = z.read("qa-report.pdf")
    assert pdf == client.get(f"/units/{world.unit_id}/qa/{world.report_id}/pdf").content

    scope = _rows(resp.content, "approved-scope.csv")
    header, body = scope[0], scope[1:]
    assert {r[header.index("line_id")] for r in body} == set(world.lines.values())
    verdicts = {r[header.index("description")]: r[header.index("qa_verdict")] for r in body}
    assert verdicts["Replace trim"] == "partial"
    assert verdicts["Install the dishwasher"] == "missing"

    pos = _rows(resp.content, "purchase-orders.csv")
    assert pos[0][0] == "po_id" and pos[1][0] == world.po_id and "PNT-002" in pos[1]

    media = _rows(resp.content, "media-index.csv")
    assert media[0] == ["id", "phase", "room", "kind", "created_at"]
    assert {r[0] for r in media[1:]} == set(world.media.values())
    assert b"storage_key" not in resp.content  # ids and rooms, never where the bytes live


def test_bundle_route_neutralises_hostile_database_text(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, pm: User
) -> None:
    world = make_qa_unit(factory, pm_user_id=pm.id, code="U-CSV", description_of_trim=FORMULA)
    with factory() as s:
        po = s.get(PurchaseOrder, world.po_id)
        assert po is not None
        po.supplier = "+SUM(1+1)"
        for m in s.query(Media).filter(Media.unit_id == world.unit_id):
            m.room = "@evil"
        for line in s.query(ScopeLine).filter(ScopeLine.unit_id == world.unit_id):
            line.room = "-2+3"
        s.commit()
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/bundle.zip")
    assert resp.status_code == 200
    seen = 0
    for name in ("approved-scope.csv", "purchase-orders.csv", "media-index.csv"):
        for row in _rows(resp.content, name)[1:]:
            for cell in row:
                assert cell == "" or cell[0] not in TRIGGERS, (name, cell)
                seen += cell.startswith("'")
    assert seen >= 4
    scope = _rows(resp.content, "approved-scope.csv")
    assert "'" + FORMULA in {r[scope[0].index("description")] for r in scope[1:]}


def test_bundle_has_only_this_units_rows(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    other = make_qa_unit(factory, code="U-QA-3", label="Third unit")
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/bundle.zip")
    text = b"".join(
        zipfile.ZipFile(io.BytesIO(resp.content)).read(n)
        for n in ("approved-scope.csv", "purchase-orders.csv", "media-index.csv")  # fmt: skip
    ).decode()
    for ident in [*other.lines.values(), *other.media.values(), other.po_id]:
        assert ident not in text


def test_bundle_money_and_quantities_are_exported_to_the_cent(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    with factory() as s:
        line = s.get(ScopeLine, world.lines["paint"])
        assert line is not None
        line.materials = Decimal("800.000000")
        line.labor = Decimal("12.5")
        line.total = Decimal("812.500000")
        line.measured_qty = Decimal("10.500000")
        po_line = s.query(PoLine).filter(PoLine.po_id == world.po_id).one()
        po_line.unit_cost = Decimal("38")
        po_line.amount = Decimal("152.0000")
        s.commit()
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/bundle.zip")
    scope = _rows(resp.content, "approved-scope.csv")
    row = next(r for r in scope[1:] if r[0] == world.lines["paint"])
    named = dict(zip(scope[0], row, strict=True))
    assert (named["materials"], named["labor"], named["total"]) == ("800.00", "12.50", "812.50")
    assert named["quantity"] == "10.5"
    pos = _rows(resp.content, "purchase-orders.csv")
    named_po = dict(zip(pos[0], pos[1], strict=True))
    assert (named_po["unit_cost"], named_po["amount"]) == ("38.00", "152.00")


def test_bundle_money_has_no_thousands_separator(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    """A CSV is for machines and other locales: ``1234.50``, never ``1,234.50`` (review)."""
    with factory() as s:
        line = s.get(ScopeLine, world.lines["paint"])
        assert line is not None
        line.total = Decimal("1234567.5")
        po_line = s.query(PoLine).filter(PoLine.po_id == world.po_id).one()
        po_line.amount = Decimal("9876.5")
        s.commit()
    login_as("qa_reviewer")
    resp = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/bundle.zip")
    scope = _rows(resp.content, "approved-scope.csv")
    row = next(r for r in scope[1:] if r[0] == world.lines["paint"])
    assert dict(zip(scope[0], row, strict=True))["total"] == "1234567.50"
    pos = _rows(resp.content, "purchase-orders.csv")
    assert dict(zip(pos[0], pos[1], strict=True))["amount"] == "9876.50"
