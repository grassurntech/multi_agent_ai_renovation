"""CSV exports and the QA evidence bundle.

Every cell of every CSV this app writes goes through ``safe_csv_cell`` (TD-001), so a value that
reached the database (inventory text, a description, a filename) can't run as a spreadsheet
formula when the file is opened. Task 13 adds ``qa_bundle_zip`` here.
"""

import re
import unicodedata

# OWASP CSV-injection triggers, plus line feed and the fullwidth forms some spreadsheets accept.
_TRIGGERS = frozenset("=+-@\t\r\n＝＋－＠")
# A plain number (an exported cost or quantity) can't run as a formula, so it stays a number.
_PLAIN_NUMBER = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")


def _first_visible(value: str) -> str:
    for ch in value:
        if ch in _TRIGGERS:
            return ch
        if ch.isspace() or unicodedata.category(ch) == "Cf":
            continue  # some spreadsheets skip leading blanks and invisible characters
        return ch
    return ""


def safe_csv_cell(value: str) -> str:
    """``value`` with a leading ``'`` if a spreadsheet could read it as a formula.

    Triggers are ``= + - @``, tab, CR and LF at the start, also behind leading spaces or
    invisible characters. A plain number like ``-5.00`` is left alone.
    """
    if _PLAIN_NUMBER.match(value):
        return value
    if _first_visible(value) in _TRIGGERS:
        return "'" + value
    return value
