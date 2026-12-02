"""``po_pdf``: what is drawn, the draft watermark, hostile text and long text (Task 10)."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pdf_text import page_texts, pdf_text

from reno_agents.config import Settings
from reno_agents.db.models import PurchaseOrder, Unit
from reno_agents.web.pdf import PoPdfLine, po_pdf, wrap_text


def _po(**kw: object) -> PurchaseOrder:
    values: dict[str, object] = {
        "id": "0123abcd-0000-4000-8000-000000000000",
        "unit_id": "u1",
        "supplier": "Acme Supply",
        "status": "draft",
        "total": Decimal("1260.50"),
        "created_at": datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
        "expected_delivery": None,
        "signed_at": None,
    }
    values.update(kw)
    return PurchaseOrder(**values)


def _unit() -> Unit:
    return Unit(id="u1", code="U-100", label="Maple St 4B")


def _lines(n: int = 2, **kw: object) -> list[PoPdfLine]:
    return [
        PoPdfLine(
            sku=f"PNT-{i:03d}",
            description=str(kw.get("description", f"Paint walls, line {i}")),
            qty=3 + i,
            unit_cost=Decimal("38.00"),
            amount=Decimal("38.00") * (3 + i),
        )
        for i in range(1, n + 1)
    ]


@pytest.fixture
def settings() -> Settings:
    return Settings()


def test_po_pdf_contains_lines_and_draft_watermark(settings: Settings) -> None:
    pdf = po_pdf(_po(), _lines(), _unit(), settings)
    assert pdf.startswith(b"%PDF-")
    text = pdf_text(pdf)
    for expected in (
        "GRASSURN TECH",
        "Purchase order",
        "Acme Supply",
        "U-100",
        "Maple St 4B",
        "PNT-001",
        "PNT-002",
        "Paint walls, line 1",
        "1,260.50",
        "Draft",
        "Draft — not issued",
    ):
        assert expected in text, expected
    assert "USD" in text
    # the line amounts: 38.00 x 4 = 152.00 and 38.00 x 5 = 190.00
    assert "152.00" in text and "190.00" in text


def test_issued_po_has_no_watermark_and_shows_the_signature(settings: Settings) -> None:
    po = _po(
        status="issued",
        signed_at=datetime(2026, 12, 2, 8, 0, tzinfo=UTC),
        expected_delivery=date(2026, 12, 9),
    )
    text = pdf_text(po_pdf(po, _lines(), _unit(), settings))
    assert "Draft — not issued" not in text
    assert "Issued" in text
    assert "2026-12-09" in text


def test_po_pdf_hostile_description_is_text(settings: Settings) -> None:
    hostile = (
        r"<b>bold</b> <font color=red>x</font> <img src=x/> (parens) \) \\ "
        r"%PDF-1.4 /JS (app.alert(1))"
    )
    lines = _lines(1, description=hostile)
    po = _po(supplier="<script>alert(1)</script>")
    unit = Unit(id="u1", code="U-<i>1", label="<para>boo</para>")
    pdf = po_pdf(po, lines, unit, settings)
    text = pdf_text(pdf).replace("\n", " ")
    # each markup-looking piece is on the page as typed
    assert "<b>bold</b>" in text
    assert "<font color=red>x</font>" in text
    assert "(parens)" in text
    assert "<script>alert(1)</script>" in text
    assert "U-<i>1" in text
    # and nothing became a PDF object: no JavaScript or action dictionaries
    for piece in (r"\)", r"\\", "%PDF-1.4", "/JS", "(app.alert(1))"):
        assert piece in text, piece  # the typed characters are on the page, as text
    for needle in (b"/JavaScript", b"/OpenAction", b"/Launch", b"/URI"):
        assert needle not in pdf


def test_text_outside_the_font_is_replaced_not_crashing(settings: Settings) -> None:
    lines = _lines(1, description="Kitchen ‮\u0000 \U0001f600 中文 café\nnew line")
    text = pdf_text(po_pdf(_po(), lines, _unit(), settings))
    assert "café" in text
    assert "‮" not in text and "\x00" not in text
    assert "new line" in text.replace("\n", " ")


def test_long_text_wraps_inside_the_page(settings: Settings) -> None:
    long_word = "W" * 400
    long_sentence = " ".join(["renovation"] * 60)
    lines = _lines(2)
    lines[0] = PoPdfLine("PNT-001", long_word, 1, Decimal("1.00"), Decimal("1.00"))
    lines[1] = PoPdfLine("PNT-002", long_sentence, 1, Decimal("1.00"), Decimal("1.00"))
    pdf = po_pdf(_po(supplier="S" * 300), lines, _unit(), settings)
    drawn = [s for page in page_texts(pdf) for s in page]
    assert "".join(s for s in drawn if set(s) == {"W"}) == long_word  # nothing lost
    assert max(len(s) for s in drawn) < 120  # every drawn string is a short wrapped piece
    assert " ".join(" ".join(drawn).split()).count("renovation") == 60


def test_many_lines_paginate_and_keep_the_header_and_total(settings: Settings) -> None:
    pdf = po_pdf(_po(), _lines(120), _unit(), settings)
    pages = page_texts(pdf)
    assert len(pages) >= 3
    for page in pages:
        assert "GRASSURN TECH" in page
        assert "Draft — not issued" in page
    everything = pdf_text(pdf)
    assert "PNT-120" in everything and "PNT-001" in everything
    assert pages[-1].count("1,260.50") >= 1  # the total is on the last page


def test_wrap_text_never_exceeds_the_width_and_keeps_every_character() -> None:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    text = "alpha " + "X" * 90 + " beta   gamma " + "y" * 7
    pieces = wrap_text(text, "Helvetica", 9, 120)
    assert all(stringWidth(p, "Helvetica", 9) <= 120 for p in pieces)
    assert "".join(pieces).replace(" ", "") == text.replace(" ", "")
    assert wrap_text("", "Helvetica", 9, 120) == [""]


def test_the_pdf_is_the_same_for_the_same_input(settings: Settings) -> None:
    a = po_pdf(_po(), _lines(), _unit(), settings)
    b = po_pdf(_po(), _lines(), _unit(), settings)
    assert a == b  # no timestamp or random id inside
