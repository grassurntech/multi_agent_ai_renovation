"""Form field parsers: money and dates typed by people."""

from datetime import date
from decimal import Decimal

import pytest

from reno_agents.web.forms import parse_date, parse_money


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("12", "12"), (" 12.5 ", "12.5"), ("0.01", "0.01"), ("1000000.00", "1000000.00"), ("0", "0")],
)
def test_parse_money_accepts_plain_amounts(raw: str, expected: str) -> None:
    assert parse_money(raw) == Decimal(expected)


@pytest.mark.parametrize(
    "raw",
    ["", "  ", "-5", "abc", "1e3", "NaN", "Infinity", "1,000", "$5", "12.345", "１２", "1 000",
     "9" * 13, "0x10", "+5", ".5.", None],
)  # fmt: skip
def test_parse_money_refuses_bad_input(raw: str | None) -> None:
    with pytest.raises(ValueError):
        parse_money(raw)


def test_parse_money_message_names_the_field() -> None:
    with pytest.raises(ValueError, match="amount"):
        parse_money("abc", field="amount")


def test_parse_date_accepts_iso() -> None:
    assert parse_date(" 2026-12-01 ") == date(2026, 12, 1)


@pytest.mark.parametrize(
    "raw", ["", "2026-13-01", "2026-02-30", "12/01/2026", "2026-12-01T00:00", "1767225600", None]
)
def test_parse_date_refuses_bad_input(raw: str | None) -> None:
    with pytest.raises(ValueError):
        parse_date(raw)
