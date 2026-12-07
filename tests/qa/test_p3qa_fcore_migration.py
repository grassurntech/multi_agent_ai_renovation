"""P3 functional QA (core): migration 0003 against models.py and against 0002 data.

- the migrated schema equals ``Base.metadata`` (alembic autogenerate finds nothing to do);
- down to 0002 gives back the 0002 schema (columns, uniques, indexes, foreign keys);
- rows that reference users, jobs, media and scope lines survive up/down/up with their
  foreign keys intact;
- the migration's frozen room rule agrees with ``media.intake.normalize_room``.
"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect

import reno_agents.db.models  # noqa: F401  (registers the tables)
from reno_agents.db import make_engine
from reno_agents.db.base import Base
from reno_agents.media.intake import ROOM_ALIASES, normalize_room

REPO = Path(__file__).resolve().parents[2]
TS = "2026-12-01 00:00:00.000000"


def _cfg(url: str) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _schema(url: str) -> dict[str, Any]:
    """Everything that matters about the schema, in a form that ignores SQL text and order."""
    engine = make_engine(url)
    try:
        ins = inspect(engine)
        out: dict[str, Any] = {}
        for table in sorted(ins.get_table_names()):
            if table == "alembic_version":
                continue
            out[table] = {
                "columns": sorted(
                    (c["name"], str(c["type"]), bool(c["nullable"])) for c in ins.get_columns(table)
                ),
                "uniques": sorted(
                    tuple(u["column_names"]) for u in ins.get_unique_constraints(table)
                ),
                "indexes": sorted(
                    (i["name"], tuple(i["column_names"]), bool(i["unique"]))
                    for i in ins.get_indexes(table)
                ),
                "fks": sorted(
                    (tuple(f["constrained_columns"]), f["referred_table"])
                    for f in ins.get_foreign_keys(table)
                ),
                "pk": tuple(ins.get_pk_constraint(table)["constrained_columns"]),
            }
        return out
    finally:
        engine.dispose()


def _seed(db: Path) -> None:
    """0002-shaped rows that point at each other through every table 0003 rebuilds."""
    with closing(sqlite3.connect(db)) as con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO users (id, email, display_name, roles, active, created_at, password_hash)"
            " VALUES ('pm', 'pm@example.com', 'PM', '[\"pm\"]', 1, ?, 'scrypt$x')",
            (TS,),
        )
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at, pm_user_id)"
            " VALUES ('u1', 'U-1', 'Unit', 'planned', ?, 'pm')",
            (TS,),
        )
        con.execute(
            "INSERT INTO media (id, unit_id, phase, kind, mime, storage_key, sha256, bytes,"
            " created_at, uploaded_by, room) VALUES ('m1', 'u1', 'before', 'photo', 'image/jpeg',"
            " 'u1/m1.jpg', ?, 10, ?, 'pm', 'Kitchen')",
            ("a" * 64, TS),
        )
        con.execute(
            "INSERT INTO issues (id, unit_id, room, category, description, severity, confidence,"
            " needs_review, removed, source, created_at, edited_by) VALUES ('i1', 'u1',"
            " 'Bedroom 2 room', 'flooring', 'd', 'minor', 0.9, 0, 0, 'assessor', ?, 'pm')",
            (TS,),
        )
        con.execute("INSERT INTO issue_evidence (id, issue_id, media_id) VALUES ('e1', 'i1', 'm1')")
        con.execute(
            "INSERT INTO scope_lines (id, unit_id, issue_id, tier, description, fallback_skus,"
            " fallback_shortfall, measured_qty, qty_unit, materials, labor, total,"
            " procurement_needed, flags, included, is_change_request, status, created_at)"
            " VALUES ('l1', 'u1', 'i1', 'high', 'line', '[]', 0, '1.000000', 'ea', '1.000000',"
            " '1.000000', '2.000000', 0, '[]', 1, 0, 'proposed', ?)",
            (TS,),
        )
        con.execute(
            "INSERT INTO jobs (id, kind, unit_id, payload, status, attempts, max_attempts,"
            " run_after, created_at, locked_by, locked_at) VALUES ('j1', 'plan_unit', 'u1', '{}',"
            " 'running', 1, 3, ?, ?, 'w1', ?)",
            (TS, TS, TS),
        )
        con.commit()


def _fk_problems(db: Path) -> list[Any]:
    with closing(sqlite3.connect(db)) as con:
        return con.execute("PRAGMA foreign_key_check").fetchall()


def test_migrated_schema_matches_models(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = _cfg(url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0002")
    command.upgrade(cfg, "head")  # a round trip must land on the same schema too
    engine = make_engine(url)
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": True})
            diffs = compare_metadata(ctx, Base.metadata)
    finally:
        engine.dispose()
    assert diffs == []


def test_downgrade_restores_the_0002_schema_exactly(tmp_path: Path) -> None:
    fresh = f"sqlite:///{tmp_path / 'fresh.db'}"
    command.upgrade(_cfg(fresh), "0002")
    trip = f"sqlite:///{tmp_path / 'trip.db'}"
    command.upgrade(_cfg(trip), "head")
    command.downgrade(_cfg(trip), "0002")
    assert _schema(trip) == _schema(fresh)


def test_round_trip_keeps_rows_and_foreign_keys(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = _cfg(f"sqlite:///{db}")
    command.upgrade(cfg, "0002")
    _seed(db)
    command.upgrade(cfg, "0003")
    assert _fk_problems(db) == []
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT room FROM issues").fetchone() == ("Bedroom 2",)
        assert con.execute("SELECT room FROM scope_lines").fetchone() == ("Bedroom 2",)
        assert con.execute(
            "SELECT failed_logins, session_epoch, password_hash FROM users"
        ).fetchone() == (0, 0, "scrypt$x")
        assert con.execute("SELECT heartbeat_at, locked_by FROM jobs").fetchone() == (None, "w1")
        # rows written by Phase 3 code, dropped again by the downgrade
        con.execute(
            "INSERT INTO activity (id, unit_id, actor_user_id, action, detail, at)"
            " VALUES ('a1', 'u1', 'pm', 'x', '{}', ?)",
            (TS,),
        )
        con.commit()
    command.downgrade(cfg, "0002")
    assert _fk_problems(db) == []
    with closing(sqlite3.connect(db)) as con:
        counts = {
            t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]  # noqa: S608
            for t in ("users", "units", "media", "issues", "issue_evidence", "scope_lines", "jobs")
        }
        assert set(counts.values()) == {1}
        assert con.execute("SELECT pm_user_id FROM units").fetchone() == ("pm",)
    command.upgrade(cfg, "head")
    assert _fk_problems(db) == []
    with closing(sqlite3.connect(db)) as con:
        # normalised rooms are a fixed point of a second upgrade
        assert con.execute("SELECT room FROM issues").fetchone() == ("Bedroom 2",)
        assert con.execute("SELECT room FROM scope_lines").fetchone() == ("Bedroom 2",)


@pytest.mark.parametrize(
    "room",
    [
        "living room",
        "Living Room",
        "  KITCHEN ",
        "bath   1",
        "Bath 1 room",
        "Garage",
        "x" * 80,
        "kitchen" + " " * 50 + "x",
        "Entry room room",
        "ＫＩＴＣＨＥＮ",
        "İstanbul",
    ],
)
def test_frozen_room_rule_matches_the_app(room: str) -> None:
    from importlib import import_module

    mig = import_module("reno_agents.db.migrations.versions.0003_phase3")
    assert mig._normalize_room(room) == normalize_room(room)


@pytest.mark.parametrize("room", ["Bathroom", "bath", "Bedroom"])
def test_frozen_room_rule_predates_the_aliases(room: str) -> None:
    """The one intended difference: the app now maps these words, the shipped migration doesn't."""
    from importlib import import_module

    mig = import_module("reno_agents.db.migrations.versions.0003_phase3")
    assert mig._normalize_room(room) == "Other"
    assert normalize_room(room) == ROOM_ALIASES[room.casefold()]


def test_frozen_room_rule_blank_is_other() -> None:
    from importlib import import_module

    mig = import_module("reno_agents.db.migrations.versions.0003_phase3")
    assert mig._normalize_room("   ") == "Other"
    assert mig._normalize_room(None) == "Other"
    assert normalize_room("   ") is None
