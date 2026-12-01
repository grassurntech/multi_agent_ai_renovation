"""CSV exports and the QA evidence bundle.

Every cell of every CSV this app writes goes through ``safe_csv_cell`` (TD-001), so a value that
reached the database (inventory text, a description, a filename) can't run as a spreadsheet
formula when the file is opened. Task 13 adds ``qa_bundle_zip`` here.
"""

import re
import unicodedata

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
