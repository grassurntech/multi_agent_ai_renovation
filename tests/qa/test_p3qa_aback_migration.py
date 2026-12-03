"""Phase 3 adversarial QA (backend): migration 0003 against hostile stored data, and drift.

Attacks: issue rooms written with look-alike whitespace, zero-width and homoglyph characters,
SQL-ish text and megabyte strings; an up/down/up round trip over them; the migration's frozen
room rule drifting from the app's; and the migrated schema drifting from the models.
"""

import importlib.util
import sqlite3
from contextlib import closing
from pathlib import Path
from types import ModuleType

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext

import reno_agents.db.models  # noqa: F401  (registers every table on Base.metadata)
from reno_agents.db import make_engine
from reno_agents.db.base import Base
from reno_agents.media.intake import ROOMS, normalize_room

REPO = Path(__file__).resolve().parents[2]
MIGRATION = REPO / "src" / "reno_agents" / "db" / "migrations" / "versions" / "0003_phase3.py"
TS = "2026-12-01 00:00:00.000000"

HOSTILE_ROOMS = [
    "Bath 1",  # no-break space
    "BATH 1 ROOM",
    "bath 1 room",  # em space
    "Kitchen​",  # zero-width space
    "Kіtchen",  # Cyrillic i
    "‮nehсtik",  # bidi override
    "living room room",
    "'; DROP TABLE issues; --",
    "Living" + " " * 50 + "x",
    "x" * 1_000_000,
    "\t\n\r",
    "Other room",
    "Bedroom 3 Room",
    "bedroom 3 room",
]


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("p3qa_aback_m0003", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cfg(url: str) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.mark.parametrize("room", [*HOSTILE_ROOMS, *ROOMS, "garage", "Living room"])
def test_frozen_room_rule_matches_the_app_rule(room: str) -> None:
    frozen = _migration()._normalize_room(room)
    live = normalize_room(room)
    assert frozen == (live or "Other")
    assert frozen in ROOMS


def test_upgrade_down_up_with_hostile_rooms(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    url = f"sqlite:///{db}"
    cfg = _cfg(url)
    command.upgrade(cfg, "0002")
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at)"
            " VALUES ('u1', 'U-1', 'U', 'planned', ?)",
            (TS,),
        )
        for n, room in enumerate(HOSTILE_ROOMS):
            con.execute(
                "INSERT INTO issues (id, unit_id, room, category, description, severity,"
                " confidence, needs_review, removed, source, created_at)"
                " VALUES (?, 'u1', ?, 'other', 'd', 'minor', 0.9, 0, 0, 'assessor', ?)",
                (f"i{n}", room, TS),
            )
        con.commit()
    command.upgrade(cfg, "0003")
    command.downgrade(cfg, "0002")
    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db)) as con:
        rooms = dict(con.execute("SELECT id, room FROM issues").fetchall())
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "issues" in tables and len(rooms) == len(HOSTILE_ROOMS)
    assert set(rooms.values()) <= set(ROOMS)
    assert rooms["i0"] == "Bath 1" and rooms["i3"] == "Other" and rooms["i9"] == "Other"


def test_migrated_schema_matches_the_models(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'drift.db'}"
    command.upgrade(_cfg(url), "head")
    engine = make_engine(url)
    try:
        with engine.connect() as conn:
            diff = compare_metadata(
                MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata
            )
    finally:
        engine.dispose()
    assert diff == []
