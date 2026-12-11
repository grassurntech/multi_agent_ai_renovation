"""Migration 0010: "must finish before" links between a unit's tasks."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from reno_agents.db import make_engine, make_session_factory
from reno_agents.db.models import TaskLink

REPO = Path(__file__).resolve().parents[2]


def _cfg(db: Path) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _tables(db: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as con:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _old_unit_with_tasks(db: Path) -> None:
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
        for task_id in ("t1", "t2"):
            con.execute(
                "INSERT INTO tasks (id, unit_id, scope_line_id, trade, hours, remaining_hours,"
                " status, planned_start, planned_finish, rework)"
                f" VALUES ('{task_id}', 'u1', 'l1', 'paint', '8', '8', 'not_started',"
                " '2026-12-01', '2026-12-01', 0)"
            )
        con.commit()


def test_0010_adds_task_links_and_one_link_per_pair(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0009")
    _old_unit_with_tasks(db)

    command.upgrade(_cfg(db), "head")

    assert "task_links" in _tables(db)
    engine = make_engine(f"sqlite:///{db}")
    factory = make_session_factory(engine)
    with factory() as s:
        s.add(TaskLink(unit_id="u1", before_task_id="t1", after_task_id="t2"))
        s.commit()
    with factory() as s:  # the other way round is a different link
        s.add(TaskLink(unit_id="u1", before_task_id="t2", after_task_id="t1"))
        s.commit()
    with factory() as s, pytest.raises(IntegrityError):
        s.add(TaskLink(unit_id="u1", before_task_id="t1", after_task_id="t2"))
        s.flush()
    with factory() as s, pytest.raises(IntegrityError):  # and the tasks must exist
        s.add(TaskLink(unit_id="u1", before_task_id="t1", after_task_id="no-such-task"))
        s.flush()
    engine.dispose()


def test_0010_downgrade_drops_the_table(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "0009")
    _old_unit_with_tasks(db)
    command.upgrade(_cfg(db), "0010")

    command.downgrade(_cfg(db), "0009")

    assert "task_links" not in _tables(db)
    with closing(sqlite3.connect(db)) as con:  # the tasks themselves survive
        assert con.execute("SELECT count(*) FROM tasks").fetchone() == (2,)
    command.upgrade(_cfg(db), "head")
    assert "task_links" in _tables(db)
