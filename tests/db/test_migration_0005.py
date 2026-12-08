"""Migration 0005: the written note on what is not being renovated."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config

REPO = Path(__file__).resolve().parents[2]


def _names(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as con:
        return [row[1] for row in con.execute("PRAGMA table_info(units)")]


def test_migration_0005_up_down_up(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, "0004")
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at)"
            " VALUES ('u1', 'U-1', 'Unit', 'assessed', '2026-12-01 00:00:00.000000')"
        )
        con.commit()

    command.upgrade(cfg, "0005")
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT ignore_note FROM units").fetchone() == ("",)

    command.downgrade(cfg, "0004")
    assert "ignore_note" not in _names(db)
    command.upgrade(cfg, "head")
    assert "ignore_note" in _names(db)
