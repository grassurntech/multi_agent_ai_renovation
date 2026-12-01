from decimal import Decimal

import pytest

from reno_agents.calc.money import parse_money, to_money
from reno_agents.inventory.loader import load_inventory, load_labor_rates

HEADER = (
    "sku,category,subcategory,item_name,brand,model,spec,unit,unit_cost,currency,supplier,"
    "lead_time_days,grade,substitution_group,coverage_per_unit,coverage_unit,waste_pct,approved,"
    "approved_until"
)
PAINT = (
    "PNT-001,Paint,Interior wall,Eggshell wall paint,Northfield,NF-200,Eggshell white,gallon,"
    "38.00,USD,Acme Supply,2,better,PAINT-INT-WALL,350,sq_ft,10,Y,2027-12-31"
)
LABOR_HEADER = "task_code,category,task_name,unit,rate,currency,typical_hours_per_unit,trade"


def test_loads_valid_row() -> None:
    r = load_inventory(f"{HEADER}\n{PAINT}\n", currency="USD")
    assert r.ok and r.items[0].unit_cost == Decimal("38.00") and r.items[0].approved is True


def test_excel_quirks_accepted() -> None:
    row = PAINT.replace("38.00", '"$1,038.50"').replace(",Y,", ",y,")
    r = load_inventory(f"﻿{HEADER}\n{row}\n,,,,,,,,,,,,,,,,,,\n\n", currency="USD")
    assert r.ok and r.items[0].unit_cost == Decimal("1038.50")


def test_bad_cost_is_row_error_not_guess() -> None:
    r = load_inventory(f"{HEADER}\n{PAINT.replace('38.00', 'thirty')}\n", currency="USD")
    assert r.items == [] and r.errors[0].row == 2 and r.errors[0].field == "unit_cost"


def test_duplicate_sku_flagged_on_later_row() -> None:
    r = load_inventory(f"{HEADER}\n{PAINT}\n{PAINT}\n", currency="USD")
    assert len(r.items) == 1 and r.errors[0].row == 3 and r.errors[0].field == "sku"


def test_missing_column_rejects_file() -> None:
    r = load_inventory(HEADER.replace(",waste_pct", "") + "\n", currency="USD")
    assert r.items == [] and r.errors[0].row == 1 and "waste_pct" in r.errors[0].message


def test_currency_mismatch_is_error() -> None:
    r = load_inventory(f"{HEADER}\n{PAINT.replace('USD', 'EUR')}\n", currency="USD")
    assert r.errors[0].field == "currency"


def test_labor_trade_must_be_known() -> None:
    r = load_labor_rates(
        f"{LABOR_HEADER}\nL-PNT,Paint,Paint walls,sq_ft,1.25,USD,0.02,paint\n"
        "L-XXX,Other,Mystery,each,5,USD,1,plumbing_magic\n",
        currency="USD",
    )
    assert len(r.items) == 1 and r.errors[0].field == "trade"


@pytest.mark.parametrize("value", ["maybe", "true", "1", ""])
def test_approved_accepts_only_yes_no(value: str) -> None:
    r = load_inventory(f"{HEADER}\n{PAINT.replace(',Y,', f',{value},')}\n", currency="USD")
    assert r.items == [] and r.errors[0].field == "approved"


@pytest.mark.parametrize("value", ["yes", "NO", "n"])
def test_approved_yes_no_any_case(value: str) -> None:
    r = load_inventory(f"{HEADER}\n{PAINT.replace(',Y,', f',{value},')}\n", currency="USD")
    assert r.ok


def test_unquoted_thousands_comma_shifts_columns_and_is_rejected() -> None:
    r = load_inventory(f"{HEADER}\n{PAINT.replace('38.00', '$1,038.50')}\n", currency="USD")
    assert r.items == [] and r.errors and r.errors[0].row == 2


def test_formula_like_text_cell_rejected() -> None:
    row = PAINT.replace("Eggshell wall paint", '"=HYPERLINK(""http://x.invalid"",""x"")"')
    r = load_inventory(f"{HEADER}\n{row}\n", currency="USD")
    assert r.items == [] and r.errors[0].field == "item_name"


def test_nan_coverage_rejected() -> None:
    r = load_inventory(f"{HEADER}\n{PAINT.replace(',350,', ',NaN,')}\n", currency="USD")
    assert r.items == [] and r.errors[0].field == "coverage_per_unit"


def test_header_names_tolerate_case_and_spaces() -> None:
    header = HEADER.replace("sku,", " SKU ,")
    assert load_inventory(f"{header}\n{PAINT}\n", currency="USD").ok


@pytest.mark.parametrize(
    "text,expected",
    [
        ("38", "38"),
        (" $1,234.50 ", "1234.50"),
        ("€0.99", "0.99"),
        ("£12", "12"),
        ("₹1,000", "1000"),
    ],
)
def test_parse_money_accepts(text: str, expected: str) -> None:
    assert parse_money(text) == Decimal(expected)


@pytest.mark.parametrize("text", ["thirty", "1,2,3", "12,34", "NaN", "Infinity", "1e5", "$$5", ""])
def test_parse_money_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        parse_money(text)


def test_to_money_rounds_half_up() -> None:
    assert to_money(Decimal("2.345")) == Decimal("2.35")
    assert to_money(Decimal("2.344")) == Decimal("2.34")


# --- TD-001: the CSV text guard -------------------------------------------------------------
def _with_spec(spec: str) -> str:
    cells = PAINT.split(",")
    cells[6] = '"' + spec.replace('"', '""') + '"'
    return f"{HEADER}\n{','.join(cells)}\n"


@pytest.mark.parametrize(
    "payload",
    [
        "​=HYPERLINK(1)",  # zero-width space
        "﻿=1+1",  # BOM
        "‮=cmd",  # right-to-left override
        "‎‏=1",  # bidi marks
        "⁠=1",  # word joiner
        "‍=1",  # zero-width joiner at the start
        "\U000e0041=1",  # tag character
        " ​ ​@SUM(A1)",
        "​-HYPERLINK(1)",
    ],
)
def test_zero_width_prefixed_formula_refused(payload: str) -> None:
    r = load_inventory(_with_spec(payload), currency="USD")
    assert r.items == [] and r.errors[0].field == "spec"


@pytest.mark.parametrize(
    "spec",
    [
        "-20F rated",
        "-20F rated outdoor",
        "+5% sheen",
        "- see note",
        "-20F rated (outdoor)",
        "- see note [2]",
        "-20/+40C range",
        "-",
        "@Home series",
        '-20F rated, 2" thick',
    ],
)
def test_minus_twenty_f_rated_accepted(spec: str) -> None:
    r = load_inventory(_with_spec(spec), currency="USD")
    assert r.ok and r.items[0].spec == spec


@pytest.mark.parametrize(
    "spec",
    [
        "=1",
        "+1+1",
        "-2+3+cmd|' /C calc'!A0",
        "-2 +cmd|' /C calc'!A0",
        "- 1+1",
        "-HYPERLINK(1)",
        "+cmd",
        "-(1)",
        "@SUM(A1)",
        "@",
        "@1",
        "-[book.xlsx]Sheet1!A1",
        "+5 =1",
        "-.5",
        "-20 SUM(A1)",
        "-1 HYPERLINK(1)",
        "@Home (series)",
        "@Home[1]",
        "+5% sheen (eggshell)",  # "fix the file": a word then a bracket after +/-
        "- see note (2)",
        "- HYPERLINK (1)",
        "+ WEBSERVICE\u00a0(1)",
        "-1/HYPERLINK (1)",
        "-1/\u0413\u0418\u041f\u0415\u0420\u0421\u0421\u042b\u041b\u041a\u0410(1)",
        "-1 \u0412\u0415\u0411\u0421\u041b\u0423\u0416\u0411\u0410(1)",
        "-1E5 SUM (1)",
        '-1,WEBSERVICE("x")',
        '+1,B2,WEBSERVICE("x")',
        '-1,A1:A2 WEBSERVICE("x")',
        '-1.WEBSERVICE("x")',
        '-1\uff255/WEBSERVICE("x")',  # fullwidth E
        '-1\u00b2/WEBSERVICE("x")',
    ],
)
def test_formula_like_leading_symbol_refused(spec: str) -> None:
    r = load_inventory(_with_spec(spec), currency="USD")
    assert r.items == [] and r.errors[0].field == "spec"


@pytest.mark.parametrize("spec", ["line1 line2", "line1 line2", "trailing "])
def test_unicode_line_separators_refused(spec: str) -> None:
    r = load_inventory(_with_spec(spec), currency="USD")
    assert r.items == [] and "line break" in r.errors[0].message


def test_invisible_characters_removed_from_stored_text() -> None:
    r = load_inventory(_with_spec("​Egg‮shell﻿ white​"), currency="USD")
    assert r.ok and r.items[0].spec == "Eggshell white"


def test_joiner_inside_text_is_kept() -> None:
    # A zero-width joiner or non-joiner between characters is part of some scripts and emoji.
    r = load_inventory(_with_spec("Tile क्‍ष pattern"), currency="USD")
    assert r.ok and "‍" in r.items[0].spec


def test_sku_dedupe_is_nfkc_and_lowercase() -> None:
    fullwidth = PAINT.replace("PNT-001", "ＰＮＴ-001")
    r = load_inventory(f"{HEADER}\n{PAINT}\n{fullwidth}\n", currency="USD")
    assert len(r.items) == 1 and r.errors[0].field == "sku"
    sharp = PAINT.replace("PNT-001", "STRAßE")
    plain = PAINT.replace("PNT-001", "STRASSE")
    assert len(load_inventory(f"{HEADER}\n{sharp}\n{plain}\n", currency="USD").items) == 2


def test_sku_dedupe_ignores_invisible_characters() -> None:
    hidden = PAINT.replace("PNT-001", "​PNT-001")
    r = load_inventory(f"{HEADER}\n{PAINT}\n{hidden}\n", currency="USD")
    assert len(r.items) == 1 and r.errors[0].field == "sku"


@pytest.mark.parametrize(
    "old,new,field",
    [
        ("2027-12-31", "2027-12-31T00:00", "approved_until"),  # a date with a time
        (",350,", ',"1,000",', "coverage_per_unit"),  # thousands comma in a plain number
        ("Eggshell white", '"Eggshell\nwhite"', "spec"),  # Alt+Enter line break
    ],
)
def test_other_td001_refusals_stay_refused(old: str, new: str, field: str) -> None:
    # Core belief 3: these are "fix the file", not guessed at (admin upload help text says so).
    r = load_inventory(f"{HEADER}\n{PAINT.replace(old, new)}\n", currency="USD")
    assert r.items == [] and r.errors[0].field == field


def test_dollar_sign_for_an_unlisted_dollar_currency_stays_refused() -> None:
    row = PAINT.replace("38.00", "$38.00").replace("USD", "MXN")
    r = load_inventory(f"{HEADER}\n{row}\n", currency="MXN")
    assert r.items == [] and r.errors[0].field == "unit_cost"


def test_errors_capped_at_max_errors() -> None:
    from reno_agents.inventory.loader import MAX_ERRORS

    bad = PAINT.replace("38.00", "x").replace(",350,", ",y,")  # two errors per row
    rows = "\n".join(bad.replace("PNT-001", f"PNT-{i}") for i in range(MAX_ERRORS + 10))
    r = load_inventory(f"{HEADER}\n{rows}\n", currency="USD")
    assert len(r.errors) == MAX_ERRORS
    assert "too many errors" in r.errors[-1].message


def test_exactly_max_errors_are_all_kept() -> None:
    from reno_agents.inventory.loader import MAX_ERRORS

    bad = PAINT.replace("38.00", "x")
    rows = "\n".join(bad.replace("PNT-001", f"PNT-{i}") for i in range(MAX_ERRORS))
    r = load_inventory(f"{HEADER}\n{rows}\n", currency="USD")
    assert len(r.errors) == MAX_ERRORS and all(e.field == "unit_cost" for e in r.errors)


@pytest.mark.parametrize(
    "spec,stored",
    [
        ("Paint \U0001f642" + "\ufe01\ufe02\ufe03" * 30, "Paint \U0001f642"),  # variation selectors
        ("Paint" + "\U000e0101" * 20, "Paint"),
        ("Egg\u034fshell", "Eggshell"),  # combining grapheme joiner
        ("Egg\u180bshell\u17b4", "Eggshell"),  # Mongolian and Khmer invisible marks
    ],
)
def test_hidden_payload_characters_removed(spec: str, stored: str) -> None:
    r = load_inventory(_with_spec(spec), currency="USD")
    assert r.ok and r.items[0].spec == stored


@pytest.mark.parametrize("filler", ["\u3164", "\u115f", "\uffa0", "\u2800"])
def test_filler_prefixed_formula_refused(filler: str) -> None:
    r = load_inventory(_with_spec(filler + "=HYPERLINK(1)"), currency="USD")
    assert r.items == [] and r.errors[0].field == "spec"


def test_sku_dedupe_ignores_inner_joiners() -> None:
    joined = PAINT.replace("PNT-001", "PNT\u200d-001")
    r = load_inventory(f"{HEADER}\n{PAINT}\n{joined}\n", currency="USD")
    assert len(r.items) == 1 and r.errors[0].field == "sku"


def test_cap_keeps_the_errors_it_shows_honest() -> None:
    from reno_agents.inventory.loader import MAX_ERRORS

    one = PAINT.replace("38.00", "x")
    three = PAINT.replace("38.00", "x").replace(",350,", ",y,").replace(",Y,", ",maybe,")
    rows = [one.replace("PNT-001", f"PNT-{i}") for i in range(MAX_ERRORS - 2)]
    rows.append(three.replace("PNT-001", "PNT-LAST"))
    r = load_inventory(f"{HEADER}\n" + "\n".join(rows) + "\n", currency="USD")
    assert len(r.errors) == MAX_ERRORS
    assert r.errors[-1].field is None and "only the first" in r.errors[-1].message
