"""Migration 0004 (user testing batch 2): issue boxes, removal reasons and ignore lists."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from reno_agents.db import make_engine

REPO = Path(__file__).resolve().parents[2]
TS = "2026-12-01 00:00:00.000000"

ADDED = {
    "issue_evidence": {"box_x1", "box_y1", "box_x2", "box_y2"},
    "issues": {"removed_reason", "removed_note", "removed_at", "kept_despite_ignore"},
    "units": {"ignore_categories", "ignore_rooms"},
}
NOT_NULL = {"kept_despite_ignore", "ignore_categories", "ignore_rooms"}


def _cfg(url: str) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _columns(url: str, table: str) -> dict[str, Any]:
    engine = make_engine(url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _seed_at_0003(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at) VALUES (?, ?, ?, ?, ?)",
            ("u1", "U-1", "Unit", "assessed", TS),
        )
        con.execute(
            "INSERT INTO issues (id, unit_id, room, category, description, severity,"
            " confidence, needs_review, removed, source, created_at)"
            " VALUES ('i1', 'u1', 'Kitchen', 'paint', 'd', 'minor', 0.9, 0, 1, 'assessor', ?)",
            (TS,),
        )
        con.commit()


def test_migration_0004_up_down_up(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    url = f"sqlite:///{db}"
    cfg = _cfg(url)
    command.upgrade(cfg, "0003")
    _seed_at_0003(db)

    command.upgrade(cfg, "0004")
    for table, names in ADDED.items():
        columns = _columns(url, table)
        assert names <= set(columns)
        for name in names:
            assert columns[name]["nullable"] is (name not in NOT_NULL), name
    with closing(sqlite3.connect(db)) as con:
        assert con.execute(
            "SELECT removed, removed_reason, removed_note, removed_at, kept_despite_ignore"
            " FROM issues"
        ).fetchone() == (1, None, None, None, 0)
        assert con.execute("SELECT ignore_categories, ignore_rooms FROM units").fetchone() == (
            "[]",
            "[]",
        )

    command.downgrade(cfg, "0003")
    for table, names in ADDED.items():
        assert not names & set(_columns(url, table)), table
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT count(*) FROM issues").fetchone() == (1,)

    command.upgrade(cfg, "head")
    assert ADDED["units"] <= set(_columns(url, "units"))
