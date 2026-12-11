"""Migration 0009: vendors, commissions and invoices against them."""

import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from reno_agents.db import make_engine, make_session_factory
from reno_agents.db.models import Commission, CommissionTask, CostEntry, Vendor

REPO = Path(__file__).resolve().parents[2]
NEW_TABLES = {"vendors", "commissions", "commission_tasks"}


def _cfg(db: Path) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _tables(db: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as con:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(db: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(db)) as con:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}


def _old_rows(db: Path) -> None:
    """A unit with a line, a task and a recorded cost, as a 0008 database holds them."""
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at)"
            " VALUES ('u1', 'U-1', 'Unit', 'in_progress', '2026-12-01 00:00:00.000000')"
        )
        con.execute(
            "INSERT INTO scope_lines (id, unit_id, tier, description, fallback_skus,"
            " fallback_shortfall, measured_qty, qty_unit, materials, labor, total,"
            " procurement_needed, flags, included, is_change_request, status, created_at)"
            " VALUES ('l1', 'u1', 'high', 'Paint', '[]', 0, '1.000000', 'each', '1.000000',"
            " '0.000000', '1.000000', 0, '[]', 1, 0, 'approved', '2026-12-01 00:00:00.000000')"
        )
        con.execute(
            "INSERT INTO cost_entries (id, scope_line_id, kind, amount, at)"
            " VALUES ('c1', 'l1', 'labor', '5.000000', '2026-12-02 00:00:00.000000')"
        )
        con.commit()


def test_0009_tables_and_unique_vendor_name_key(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0008")
    _old_rows(db)

    command.upgrade(_cfg(db), "head")

    assert _tables(db) >= NEW_TABLES
    engine = make_engine(f"sqlite:///{db}")
    factory = make_session_factory(engine)
    with factory() as s:
        assert s.scalars(select(CostEntry)).one().commission_id is None
        vendor = Vendor(name="Bright Paint Co", name_key="bright paint co", trades=["paint"])
        s.add(vendor)
        s.flush()
        assert vendor.active is True
        assert (vendor.contact_name, vendor.phone, vendor.email, vendor.note) == ("", "", "", "")
        job = Commission(
            unit_id="u1",
            vendor_id=vendor.id,
            quote=Decimal("100"),
            plan_cost=Decimal("90"),
            status="pending",
        )
        s.add(job)
        s.flush()
        assert (job.budget_raise, job.approval_id, job.replaces_id) == (Decimal("0"), None, None)
        s.commit()
    with factory() as s, pytest.raises(IntegrityError):
        s.add(Vendor(name="BRIGHT PAINT CO", name_key="bright paint co", trades=["paint"]))
        s.flush()
    with factory() as s:  # a task is listed once per commission
        job_id = s.scalars(select(Commission.id)).one()
        s.add(CommissionTask(commission_id=job_id, task_id="no-such-task"))
        with pytest.raises(IntegrityError):  # and it must be a real one
            s.flush()
    engine.dispose()


def test_0009_downgrade_drops_them(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0008")
    _old_rows(db)
    command.upgrade(_cfg(db), "0009")

    command.downgrade(_cfg(db), "0008")

    assert not NEW_TABLES & _tables(db)
    assert "commission_id" not in _columns(db, "cost_entries")
    with closing(sqlite3.connect(db)) as con:  # the cost itself survives
        assert con.execute("SELECT amount FROM cost_entries").fetchone() == ("5.000000",)
    command.upgrade(_cfg(db), "head")
    assert _tables(db) >= NEW_TABLES
