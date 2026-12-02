"""``safe_csv_cell``: every CSV export neutralises spreadsheet formulas (TD-001)."""

import pytest

from reno_agents.web.bundle import safe_csv_cell


@pytest.mark.parametrize(
    "value",
    [
        '=HYPERLINK("http://attacker.example")',
        "+1+1",
        "-2+3+cmd|' /C calc'!A0",
        "@SUM(A1)",
        "\t=1",
        "\r=1",
        "\n=1",
        "-20F rated",
        " =1",
        "​=1",
        "﻿@SUM(A1)",
        "＝1+1",  # fullwidth equals sign
        "\ufe661+1",  # small equals sign
        "\ufe62cmd",  # small plus sign
        "\ufe63cmd",  # small hyphen-minus
        "\x1c=1",
        "\u00a0=1",
        "-5\n",
        "\u2212HYPERLINK(1)",  # minus sign
    ],
)
def test_safe_csv_cell_neutralises_formula(value: str) -> None:
    out = safe_csv_cell(value)
    assert out == "'" + value


@pytest.mark.parametrize("value", ["", "Eggshell white", "PNT-001", "a=b", "12", "38.00", "-5.00"])
def test_safe_csv_cell_leaves_plain_text_and_numbers(value: str) -> None:
    assert safe_csv_cell(value) == value
