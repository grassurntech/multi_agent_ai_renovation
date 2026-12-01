"""Parsers for form fields people type: amounts and dates. Strict, with plain messages.

Money: ASCII digits with at most two decimals, not negative, at most 12 integer digits, no
currency symbols, thousands separators or exponents ("fix what you typed", core belief 3).
Dates: ``YYYY-MM-DD`` only, which is what ``<input type="date">`` sends.
"""

import re
from datetime import date
from decimal import Decimal

_MONEY = re.compile(r"(\d{1,12})(\.\d{1,2})?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_money(raw: str | None, *, field: str = "amount") -> Decimal:
    """A non-negative amount such as ``12`` or ``12.50``; ``ValueError`` naming ``field``."""
    text = (raw or "").strip()
    if not text:
        raise ValueError(f"{field} is required")
    if not text.isascii() or not _MONEY.fullmatch(text):
        raise ValueError(
            f"{field} must be a number like 1250 or 1250.50 (no symbols, commas or minus sign)"
        )
    return Decimal(text)


def parse_date(raw: str | None, *, field: str = "date") -> date:
    """A calendar date written ``YYYY-MM-DD``; ``ValueError`` naming ``field``."""
    text = (raw or "").strip()
    if not _DATE.fullmatch(text):
        raise ValueError(f"{field} must be a date written YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} is not a real date") from exc
