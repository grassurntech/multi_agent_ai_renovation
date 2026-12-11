"""QA: migration 0008 down and up again keeps a unit's child rows (the downgrade rebuilds
``units`` on SQLite, which must not cascade or fail on the foreign keys)."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from alembic import command
from alembic.config import Config

from reno_agents.db import make_engine, make_session_factory
from reno_agents.db.models import Activity, StageEvent, Unit

REPO = Path(__file__).resolve().parents[2]


def _counts(db: Path) -> tuple[int, ...]:
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        return tuple(
            con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("units", "stage_events", "activity")
        )


def test_0008_round_trip_keeps_child_rows(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    command.upgrade(cfg, "head")
    engine = make_engine(f"sqlite:///{db}")
    with make_session_factory(engine)() as s:
        unit = Unit(code="U-1", label="Unit", ready_by=date(2027, 1, 1))
        s.add(unit)
        s.flush()
        s.add(
            StageEvent(
                unit_id=unit.id,
                event="assessor_run",
                from_stage="draft",
                to_stage="assessed",
                at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
        s.add(Activity(unit_id=unit.id, action="ready_by_changed", detail={}))
        s.commit()
    engine.dispose()

    command.downgrade(cfg, "0007")
    assert _counts(db) == (1, 1, 1)
    command.upgrade(cfg, "head")
    assert _counts(db) == (1, 1, 1)
