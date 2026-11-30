from datetime import date
from pathlib import Path

import pytest

from reno_agents.config import Settings
from reno_agents.reference import Reference, ReferenceError, load_reference

REPO = Path(__file__).resolve().parents[1]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings read RENO_* variables; keep the developer's shell out of these tests.
    import os

    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_sample_data_loads_without_errors() -> None:
    ref = load_reference(_settings())
    assert isinstance(ref, Reference)
    assert ref.catalog.groups(date(2026, 11, 30))
    assert ref.labor
    assert all(code == rate.task_code for code, rate in ref.labor.items())
    assert ref.tier_rules.rules


def test_default_settings_point_at_the_sample_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(REPO)
    ref = load_reference(Settings())
    assert ref.labor


def test_every_labor_task_code_is_a_key() -> None:
    text = (SAMPLE / "labor_rates.csv").read_text()
    codes = {line.split(",")[0] for line in text.splitlines()[1:] if line.strip()}
    ref = load_reference(_settings())
    assert set(ref.labor) == codes


def test_reference_is_frozen() -> None:
    ref = load_reference(_settings())
    with pytest.raises(AttributeError):
        ref.labor = {}  # type: ignore[misc]


def test_broken_labor_csv_raises_with_row_numbers(tmp_path: Path) -> None:
    lines = (SAMPLE / "labor_rates.csv").read_text().splitlines()
    # Line 3 (second data row) gets a negative rate.
    cells = lines[2].split(",")
    cells[4] = "-5"
    lines[2] = ",".join(cells)
    bad = tmp_path / "labor_rates.csv"
    bad.write_text("\n".join(lines) + "\n")

    with pytest.raises(ReferenceError) as info:
        load_reference(_settings(labor_csv=bad))

    err = info.value
    assert err.labor_errors and not err.inventory_errors
    assert [e.row for e in err.labor_errors] == [3]
    assert err.errors == err.labor_errors
    assert "labor" in str(err) and "row 3" in str(err)


def test_broken_inventory_csv_raises_with_row_numbers(tmp_path: Path) -> None:
    lines = (SAMPLE / "inventory.csv").read_text().splitlines()
    lines[1] = lines[1].replace(",good,", ",superb,", 1)
    bad = tmp_path / "inventory.csv"
    bad.write_text("\n".join(lines) + "\n")

    with pytest.raises(ReferenceError) as info:
        load_reference(_settings(inventory_csv=bad))

    err = info.value
    assert [e.row for e in err.inventory_errors] == [2]
    assert not err.labor_errors
    assert "inventory" in str(err) and "row 2" in str(err)


def test_both_files_broken_reports_both(tmp_path: Path) -> None:
    inv = tmp_path / "inventory.csv"
    inv.write_text("not,a,header\n")
    lab = tmp_path / "labor_rates.csv"
    lab.write_text("")

    with pytest.raises(ReferenceError) as info:
        load_reference(_settings(inventory_csv=inv, labor_csv=lab))

    err = info.value
    assert [e.row for e in err.inventory_errors] == [1]
    assert [e.row for e in err.labor_errors] == [1]
    assert len(err.errors) == 2


def test_currency_setting_is_applied() -> None:
    with pytest.raises(ReferenceError) as info:
        load_reference(_settings(currency="EUR"))
    assert any(e.field == "currency" for e in info.value.inventory_errors)
    assert any(e.field == "currency" for e in info.value.labor_errors)
