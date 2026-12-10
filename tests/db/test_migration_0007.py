"""Migration 0007: editing a scope line, pricing it two ways, and a unit budget."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from reno_agents.db import make_engine, make_session_factory
from reno_agents.db.models import ScopeLine, Unit

REPO = Path(__file__).resolve().parents[2]
NEW_LINE = {
    "supply_install",
    "si_price",
    "labor_rate",
    "labor_rate_overridden",
    "source",
    "planner_original",
    "edited_by",
    "edited_at",
}


def _cfg(db: Path) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _names(db: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(db)) as con:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _old_rows(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at)"
            " VALUES ('u1', 'U-1', 'Unit', 'planned', '2026-12-01 00:00:00.000000')"
        )
        con.execute(
            "INSERT INTO scope_lines (id, unit_id, tier, description, fallback_skus,"
            " fallback_shortfall, measured_qty, qty_unit, materials, labor, total,"
            " procurement_needed, flags, included, is_change_request, status, created_at)"
            " VALUES ('l1', 'u1', 'high', 'Paint', '[]', 0, '1.000000', 'each', '1.000000',"
            " '0.000000', '1.000000', 0, '[]', 1, 0, 'proposed', '2026-12-01 00:00:00.000000')"
        )
        con.commit()


def test_0007_upgrade_adds_columns_with_defaults(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0006")
    _old_rows(db)

    command.upgrade(_cfg(db), "head")

    engine = make_engine(f"sqlite:///{db}")
    with make_session_factory(engine)() as s:
        line = s.scalars(select(ScopeLine)).one()
        assert line.source == "planner"
        assert line.supply_install is False
        assert line.labor_rate_overridden is False
        assert line.planner_original is None
        assert (line.si_price, line.labor_rate, line.edited_by, line.edited_at) == (None,) * 4
        assert s.scalars(select(Unit)).one().budget is None
    engine.dispose()
    assert "budget" in _names(db, "approvals")
    with closing(sqlite3.connect(db)) as con:
        links = {(row[3], row[2]) for row in con.execute("PRAGMA foreign_key_list(scope_lines)")}
    assert ("edited_by", "users") in links


def test_0007_downgrade_drops_columns(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0006")
    _old_rows(db)
    command.upgrade(_cfg(db), "0007")

    command.downgrade(_cfg(db), "0006")

    assert not NEW_LINE & _names(db, "scope_lines")
    assert "budget" not in _names(db, "units")
    assert "budget" not in _names(db, "approvals")
    with closing(sqlite3.connect(db)) as con:  # the row itself survives
        assert con.execute("SELECT description FROM scope_lines").fetchone() == ("Paint",)
    command.upgrade(_cfg(db), "head")
    assert _names(db, "scope_lines") >= NEW_LINE
