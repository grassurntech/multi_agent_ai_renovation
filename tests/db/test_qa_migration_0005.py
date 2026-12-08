"""Functional QA: migration 0005 on a database that has child rows.

The downgrade rebuilds ``units`` on SQLite, so the rows that point at it and the table's own
constraints must survive the round trip.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config

REPO = Path(__file__).resolve().parents[2]


def _shape(db: Path) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]], int]:
    """Columns and foreign keys of ``units``, and how many indexes it has."""
    with closing(sqlite3.connect(db)) as con:
        cols = [tuple(r[1:]) for r in con.execute("PRAGMA table_info(units)")]
        keys = sorted(tuple(r[2:]) for r in con.execute("PRAGMA foreign_key_list(units)"))
        indexes = len(list(con.execute("PRAGMA index_list(units)")))
    return cols, keys, indexes


def test_migration_0005_round_trip_keeps_child_rows_and_the_table_shape(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, "0004")
    before = _shape(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at, ignore_rooms)"
            " VALUES ('u1', 'U-1', 'Unit', 'assessed', '2026-12-01 00:00:00.000000',"
            " '[\"Kitchen\"]')"
        )
        con.execute(
            "INSERT INTO stage_events (id, unit_id, from_stage, to_stage, event, at)"
            " VALUES ('e1', 'u1', 'draft', 'assessed', 'assessor_run',"
            " '2026-12-01 00:00:00.000000')"
        )
        con.commit()

    command.upgrade(cfg, "0005")
    with closing(sqlite3.connect(db)) as con:
        con.execute("UPDATE units SET ignore_note = 'floors stay'")
        con.commit()
    command.downgrade(cfg, "0004")

    assert _shape(db) == before
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT id, ignore_rooms FROM units").fetchall() == [
            ("u1", '["Kitchen"]')
        ]
        assert con.execute("SELECT unit_id FROM stage_events").fetchall() == [("u1",)]
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT ignore_note FROM units").fetchall() == [("",)]
