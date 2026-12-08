"""QA: migration 0006 rebuilds ``units`` on SQLite, so rows that point at it must survive."""

import sqlite3
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config

REPO = Path(__file__).resolve().parents[2]
NOW = "2026-12-01 00:00:00.000000"


def _insert(con: sqlite3.Connection, table: str, **values: object) -> None:
    """Insert a row, filling any other required column with a harmless value."""
    for _, name, kind, notnull, default, _ in con.execute(f"PRAGMA table_info({table})"):
        if name not in values and notnull and default is None:
            numeric = any(t in kind.upper() for t in ("INT", "NUMERIC", "BOOL", "FLOAT"))
            if "JSON" in kind.upper():
                values[name] = "[]"
            elif "DATE" in kind.upper():
                values[name] = NOW
            else:
                values[name] = 0 if numeric else "x"
    columns = ", ".join(f'"{c}"' for c in values)
    marks = ", ".join("?" for _ in values)
    con.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(values.values()))


def _rows(db: Path) -> dict[str, list[str]]:
    with closing(sqlite3.connect(db)) as con:
        out = {}
        for table in ("units", "users", "media", "approvals", "jobs"):
            names = [
                row[1]
                for row in con.execute(f"PRAGMA table_info({table})")
                if row[1] not in ("inspector_user_id", "qa_user_id")
            ]
            columns = ", ".join(f'"{c}"' for c in names)
            out[table] = sorted(map(repr, con.execute(f"SELECT {columns} FROM {table}")))
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        return out


def test_upgrade_keeps_units_their_pm_and_the_rows_under_them(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, "0005")
    with closing(sqlite3.connect(db)) as con:
        _insert(con, "users", id="p1", email="p@example.com", display_name="P", active=1)
        _insert(con, "units", id="u1", code="U-1", label="One", stage="qa_review", pm_user_id="p1")
        _insert(con, "media", id="m1", unit_id="u1")
        _insert(con, "approvals", id="a1", unit_id="u1", decision="auto", decided_by="p1")
        _insert(con, "jobs", id="j1", unit_id="u1", status="queued", kind="qa_unit")
        con.commit()
    before = _rows(db)
    assert all(before.values())

    command.upgrade(cfg, "0006")
    assert _rows(db) == before
    command.downgrade(cfg, "0005")
    assert _rows(db) == before
