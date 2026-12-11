"""Migration 0008: a unit's ready-to-lease, move-in and leased dates."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from reno_agents.db import make_engine, make_session_factory
from reno_agents.db.models import Unit

REPO = Path(__file__).resolve().parents[2]
NEW = {"ready_by", "move_in_on", "leased_on"}


def _cfg(db: Path) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _names(db: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as con:
        return {row[1] for row in con.execute("PRAGMA table_info(units)")}


def _old_unit(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at)"
            " VALUES ('u1', 'U-1', 'Unit', 'in_progress', '2026-12-01 00:00:00.000000')"
        )
        con.commit()


def test_0008_adds_unit_dates(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0007")
    _old_unit(db)

    command.upgrade(_cfg(db), "head")

    assert _names(db) >= NEW
    engine = make_engine(f"sqlite:///{db}")
    with make_session_factory(engine)() as s:
        unit = s.scalars(select(Unit)).one()
        assert (unit.ready_by, unit.move_in_on, unit.leased_on) == (None, None, None)
    engine.dispose()


def test_0008_downgrade_drops_them(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0007")
    _old_unit(db)
    command.upgrade(_cfg(db), "0008")

    command.downgrade(_cfg(db), "0007")

    assert not NEW & _names(db)
    with closing(sqlite3.connect(db)) as con:  # the row itself survives
        assert con.execute("SELECT code FROM units").fetchone() == ("U-1",)
    command.upgrade(_cfg(db), "head")
    assert _names(db) >= NEW
