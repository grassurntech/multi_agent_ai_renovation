"""Parsers for form fields people type: amounts and dates. Strict, with plain messages.

Money: ASCII digits with at most two decimals, not negative, at most 12 integer digits, no
currency symbols, thousands separators or exponents ("fix what you typed", core belief 3).
The plan's fields (``parse_amount``) also accept ``$``, commas and spaces, as people paste them.
Dates: ``YYYY-MM-DD`` only, which is what ``<input type="date">`` sends.
"""

import re
from datetime import date
from decimal import Decimal

_MONEY = re.compile(r"(\d{1,12})(\.\d{1,2})?")
_TYPED = re.compile(r"(\d{1,12})?(\.\d{1,6})?")
AMOUNT_HELP = "Enter an amount, for example 1,250.50."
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


def parse_amount(raw: str | None, *, places: int = 2) -> Decimal | None:
    """An amount as people type it on the plan: ``$``, commas and spaces are fine.

    ``None`` for a blank field; ``ValueError(AMOUNT_HELP)`` for anything that isn't a
    non-negative number with at most ``places`` decimals.
    """
    text = re.sub(r"[$,\s]", "", raw or "")
    if not text:
        if (raw or "").strip():  # a lone "$" or "," is a slip, not an empty field
            raise ValueError(AMOUNT_HELP)
        return None
    found = _TYPED.fullmatch(text) if text.isascii() else None
    if found is None or len(found.group(2) or "") > places + 1:
        raise ValueError(AMOUNT_HELP)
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
