"""Migration 0006: a field inspector and a QA reviewer on each unit."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config

REPO = Path(__file__).resolve().parents[2]
NEW = ("inspector_user_id", "qa_user_id")


def _names(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as con:
        return [row[1] for row in con.execute("PRAGMA table_info(units)")]


def _links(db: Path) -> set[tuple[str, str]]:
    with closing(sqlite3.connect(db)) as con:
        return {(row[3], row[2]) for row in con.execute("PRAGMA foreign_key_list(units)")}


def test_migration_0006_up_down_up(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, "0005")
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at)"
            " VALUES ('u1', 'U-1', 'Unit', 'qa_review', '2026-12-01 00:00:00.000000')"
        )
        con.commit()

    command.upgrade(cfg, "0006")
    with closing(sqlite3.connect(db)) as con:  # no backfill
        assert con.execute(f"SELECT {', '.join(NEW)} FROM units").fetchone() == (None, None)
    assert {(name, "users") for name in NEW} <= _links(db)

    command.downgrade(cfg, "0005")
    assert not set(NEW) & set(_names(db))
    assert ("pm_user_id", "users") in _links(db)
    command.upgrade(cfg, "head")
    assert set(NEW) <= set(_names(db))
