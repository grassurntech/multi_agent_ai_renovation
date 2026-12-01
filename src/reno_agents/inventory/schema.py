"""Row models for ``inventory.csv`` and ``labor_rates.csv`` (design §6).

Every cell is either read exactly or refused with an error. Nothing is guessed.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from reno_agents.calc.money import parse_money
from reno_agents.calc.schedule import TRADE_ORDER
from reno_agents.domain.enums import Grade

TEXT_MAX_LENGTH = 300
# Upper bounds keep every later calculation finite and fast; real inventory is far below them.
MAX_UNIT_COST = Decimal("1000000")
MAX_RATE = Decimal("100000")
MAX_COVERAGE = Decimal("1000000")
MAX_HOURS_PER_UNIT = Decimal("1000")
MAX_LEAD_TIME_DAYS = 3650
_YES = {"y", "yes"}
_NO = {"n", "no"}
_DECIMAL_TEXT = re.compile(r"^[0-9]+(?:\.[0-9]{1,6})?$")
_INT_TEXT = re.compile(r"^[0-9]+$")
_DATE_TEXT = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


# --- Text cells (TD-001) ---------------------------------------------------------------------
# Format characters (Unicode category Cf: zero-width space, word joiner, BOM, bidi marks and
# overrides, tag characters) are invisible. They could hide a formula behind an "empty" first
# character or smuggle text to a model, so they are removed. A zero-width joiner or non-joiner
# between two characters is kept: some scripts and emoji need it.
_JOINERS = frozenset("\u200c\u200d")
# Other invisible characters that aren't Cf: variation selectors (they can carry hidden bytes
# after an emoji), the combining grapheme joiner and the blank "filler" letters.
_INVISIBLE_OTHER = frozenset(
    {chr(c) for c in range(0xFE00, 0xFE10)}
    | {chr(c) for c in range(0xE0100, 0xE01F0)}
    | set("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0")
)
# U+2028/U+2029 (categories Zl/Zp) are line breaks that aren't control characters.
_LINE_BREAK_CATEGORIES = frozenset({"Zl", "Zp"})
# Characters a formula needs for DDE (cmd|...), an external reference ([book]Sheet!A1) or a
# comparison. A cell starting with + - or @ is refused if it holds any of them.
_FORMULA_ACTIVE = frozenset("|!=")
# A function call: a name (in any script: localized spreadsheets translate function names), then
# "(" with or without spaces between.
_FUNCTION_CALL = re.compile(r"\w\s*\(")
# A leading number whose last ASCII digit has an ASCII letter stuck to it (-20F, not the exponent
# e) can't be parsed as a formula by any spreadsheet, so a function-like bracket later in the
# cell is harmless. "1," "1." and non-ASCII letters (fullwidth E) don't qualify.
_UNPARSEABLE_START = re.compile(r"^[+-]\s*[0-9](?:[0-9.,]*[0-9])?[A-DF-Za-df-z]")
# A signed number followed by an operator reads as arithmetic: +1+1, -2 +3. Not "/": a range
# like -20/+40C is common, and division alone can't do harm.
_SIGNED_ARITHMETIC = re.compile(r"^[+-]\s*[0-9.,]*[0-9]\s*[-+*^&<>]")
_DIGITS = frozenset("0123456789")
FORMULA_MESSAGE = (
    "text looks like a spreadsheet formula: it must not start with =, and + - or @ at the start "
    "may only come before a number or a word (like -20F rated or +5% sheen)"
)


def _is_invisible(ch: str) -> bool:
    return ch in _INVISIBLE_OTHER or unicodedata.category(ch) == "Cf"


def _is_edge_noise(ch: str) -> bool:
    return ch.isspace() or _is_invisible(ch)


def _trim(value: str) -> str:
    """Strip whitespace and format characters from both ends."""
    start, end = 0, len(value)
    while start < end and _is_edge_noise(value[start]):
        start += 1
    while end > start and _is_edge_noise(value[end - 1]):
        end -= 1
    return value[start:end]


def drop_invisible(value: str) -> str:
    """Remove invisible characters (except an inner joiner) and trim the ends."""
    kept = "".join(ch for ch in value if ch in _JOINERS or not _is_invisible(ch))
    return _trim(kept)


def text_key(value: str) -> str:
    """The key two cells are duplicates under: invisible characters (joiners too) dropped, NFKC,
    lowercase.

    NFKC folds fullwidth and compatibility forms (``ＰＮＴ`` is ``PNT``); ``lower`` (not
    ``casefold``) keeps ``STRAßE`` and ``STRASSE`` apart.
    """
    visible = "".join(ch for ch in drop_invisible(value) if ch not in _JOINERS)
    return unicodedata.normalize("NFKC", visible).lower()


def formula_problem(value: str) -> str | None:
    """Why ``value`` (already trimmed) could run as a spreadsheet formula, or ``None``.

    Refused: a leading ``=``; ``+``/``-``/``@`` with ``|``, ``!`` or ``=`` anywhere, or arithmetic
    after a leading number (``+1+1``); a function call (a word then ``(``, in any script, spaces
    allowed) unless the cell starts with a number glued to a letter (``-20F``), which no
    spreadsheet parses; ``+``/``-`` before a letter or ``(``; ``@`` before anything but a letter,
    or with any bracket. Accepted: ``-20F rated``, ``-20F rated (outdoor)``, ``+5% sheen``,
    ``- see note [2]``, ``-`` alone, ``@Home series``. Refused, "fix the file":
    ``+5% sheen (eggshell)``. Exports still escape every cell (``web.bundle.safe_csv_cell``).
    """
    first = value[:1]
    if first == "=":
        return FORMULA_MESSAGE
    if first not in ("+", "-", "@"):
        return None
    if any(ch in _FORMULA_ACTIVE for ch in value) or _SIGNED_ARITHMETIC.match(value):
        return FORMULA_MESSAGE
    if _FUNCTION_CALL.search(value) and not _UNPARSEABLE_START.match(value):
        return FORMULA_MESSAGE
    rest = value[1:]
    if first == "@":
        ok = rest[:1].isalpha() and not any(ch in "()[]" for ch in value)
        return None if ok else FORMULA_MESSAGE
    if rest == "" or rest[0] in _DIGITS or rest[0] == " ":
        return None
    return FORMULA_MESSAGE


def check_text(value: str) -> str:
    """Refuse formula-like, multi-line and control-character text; return it cleaned.

    Invisible format characters are removed first (``drop_invisible``), so they can't hide a
    formula, and the result is what gets stored.
    """
    if any(unicodedata.category(ch) in _LINE_BREAK_CATEGORIES for ch in value):
        raise ValueError("text must not contain line breaks")
    value = drop_invisible(value)
    problem = formula_problem(value)
    if problem:
        raise ValueError(problem)
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError("text must not contain control characters or line breaks")
    if len(value) > TEXT_MAX_LENGTH:
        raise ValueError(f"text is longer than {TEXT_MAX_LENGTH} characters")
    return value


class _Row(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Fields whose text is money (may carry a currency symbol).
    MONEY_FIELDS: ClassVar[tuple[str, ...]] = ()

    @field_validator("*", mode="before")
    @classmethod
    def _strict_cells(cls, value: Any, info: ValidationInfo) -> Any:
        if not isinstance(value, str) or info.field_name is None:
            return value
        annotation = cls.model_fields[info.field_name].annotation
        if info.field_name in cls.MONEY_FIELDS:
            return parse_money(value)
        if annotation is str:
            return check_text(value)
        text = value.strip()
        if annotation is Decimal and not _DECIMAL_TEXT.match(text):
            raise ValueError("must be a plain number like 350 or 0.25")
        if annotation is int and not _INT_TEXT.match(text):
            raise ValueError("must be a whole number like 3")
        if annotation is date:
            if not _DATE_TEXT.match(text):
                raise ValueError("must be a date written YYYY-MM-DD")
            return date.fromisoformat(text)
        return text


class InventoryItem(_Row):
    """One approved (or formerly approved) inventory item."""

    MONEY_FIELDS: ClassVar[tuple[str, ...]] = ("unit_cost",)

    sku: str = Field(min_length=1)
    category: str = Field(min_length=1)
    subcategory: str
    item_name: str = Field(min_length=1)
    brand: str
    model: str
    spec: str
    unit: str = Field(min_length=1)
    unit_cost: Decimal = Field(ge=0, le=MAX_UNIT_COST, decimal_places=6, allow_inf_nan=False)
    currency: str = Field(min_length=1)
    supplier: str = Field(min_length=1)
    lead_time_days: int = Field(ge=0, le=MAX_LEAD_TIME_DAYS)
    grade: Grade
    substitution_group: str = Field(min_length=1)
    coverage_per_unit: Decimal = Field(gt=0, le=MAX_COVERAGE, decimal_places=6, allow_inf_nan=False)
    coverage_unit: str = Field(min_length=1)
    waste_pct: Decimal = Field(ge=0, le=100, decimal_places=6, allow_inf_nan=False)
    approved: bool
    approved_until: date

    @field_validator("currency", mode="after")
    @classmethod
    def _upper_currency(cls, value: str) -> str:
        return value.upper()

    @field_validator("grade", mode="before")
    @classmethod
    def _lower_grade(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("approved", mode="before")
    @classmethod
    def _parse_approved(cls, value: Any) -> Any:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in _YES:
            return True
        if text in _NO:
            return False
        raise ValueError("approved must be Y or N")


class LaborRate(_Row):
    """Labor price per unit of work, plus typical hours per unit for durations."""

    MONEY_FIELDS: ClassVar[tuple[str, ...]] = ("rate",)

    task_code: str = Field(min_length=1)
    category: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    rate: Decimal = Field(ge=0, le=MAX_RATE, decimal_places=6, allow_inf_nan=False)
    currency: str = Field(min_length=1)
    typical_hours_per_unit: Decimal = Field(
        ge=0, le=MAX_HOURS_PER_UNIT, decimal_places=6, allow_inf_nan=False
    )
    trade: str

    @field_validator("currency", mode="after")
    @classmethod
    def _upper_currency(cls, value: str) -> str:
        return value.upper()

    @field_validator("trade", mode="after")
    @classmethod
    def _known_trade(cls, value: str) -> str:
        trade = value.lower()
        if trade not in TRADE_ORDER:
            raise ValueError(f"trade must be one of {', '.join(TRADE_ORDER)}")
        return trade


@dataclass(frozen=True)
class RowError:
    """A problem in one CSV row. ``row`` is the 1-based line the row starts on; header = 1."""

    row: int
    field: str | None
    message: str


T = TypeVar("T")


@dataclass
class LoadResult(Generic[T]):
    """Valid rows plus every row error. Rows with any error are left out of ``items``."""

    items: list[T]
    errors: list[RowError]

    @property
    def ok(self) -> bool:
        return not self.errors
