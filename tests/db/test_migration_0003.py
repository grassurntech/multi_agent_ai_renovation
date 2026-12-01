"""Migration 0003 (phase 3): auth columns, heartbeat, scope-line room, outbox, activity,
reference uploads, media dedupe by phase, and the issue-room normalisation (TD-017)."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reno_agents.db import make_engine
from reno_agents.db.models import Media, Outbox, ReferenceUpload, Unit

REPO = Path(__file__).resolve().parents[2]
TS = "2026-12-01 00:00:00.000000"


def _cfg(url: str) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _columns(url: str, table: str) -> set[str]:
    engine = make_engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _tables(url: str) -> set[str]:
    engine = make_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _seed_at_0002(db: Path) -> None:
    """Rows written the Phase 2 way: free-text issue rooms and scope lines with no room."""
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO units (id, code, label, stage, created_at) VALUES (?, ?, ?, ?, ?)",
            ("u1", "U-1", "Unit", "planned", TS),
        )
        issues = [
            ("i1", "living room"),
            ("i2", "  KITCHEN "),
            ("i3", "Garage"),
            ("i4", "Bath 2"),
            ("i5", "   "),
        ]
        for issue_id, room in issues:
            con.execute(
                "INSERT INTO issues (id, unit_id, room, category, description, severity,"
                " confidence, needs_review, removed, source, created_at)"
                " VALUES (?, 'u1', ?, 'flooring', 'd', 'minor', 0.9, 0, 0, 'assessor', ?)",
                (issue_id, room, TS),
            )
        for line_id, issue_id in [("l1", "i1"), ("l2", "i2"), ("l3", None)]:
            con.execute(
                "INSERT INTO scope_lines (id, unit_id, issue_id, tier, description,"
                " fallback_skus, fallback_shortfall, measured_qty, qty_unit, materials, labor,"
                " total, procurement_needed, flags, included, is_change_request, status,"
                " created_at) VALUES (?, 'u1', ?, 'high', 'line', '[]', 0, '1.000000', 'ea',"
                " '0.000000', '0.000000', '0.000000', 0, '[]', 1, 0, 'proposed', ?)",
                (line_id, issue_id, TS),
            )
        con.commit()


def test_migration_0003_up_down_up(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    url = f"sqlite:///{db}"
    cfg = _cfg(url)
    command.upgrade(cfg, "0002")
    _seed_at_0002(db)

    command.upgrade(cfg, "0003")
    assert {"failed_logins", "locked_until", "session_epoch"} <= _columns(url, "users")
    assert "heartbeat_at" in _columns(url, "jobs")
    assert "room" in _columns(url, "scope_lines")
    assert {"outbox", "activity", "reference_uploads"} <= _tables(url)

    command.downgrade(cfg, "0002")
    assert not {"failed_logins", "locked_until", "session_epoch"} & _columns(url, "users")
    assert "heartbeat_at" not in _columns(url, "jobs")
    assert "room" not in _columns(url, "scope_lines")
    assert not {"outbox", "activity", "reference_uploads"} & _tables(url)
    with closing(sqlite3.connect(db)) as con:  # data survives the round trip
        assert con.execute("SELECT count(*) FROM scope_lines").fetchone() == (3,)

    command.upgrade(cfg, "head")
    assert {"outbox", "activity", "reference_uploads"} <= _tables(url)


def test_issue_rooms_normalised_by_migration(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = _cfg(f"sqlite:///{db}")
    command.upgrade(cfg, "0002")
    _seed_at_0002(db)
    command.upgrade(cfg, "0003")
    with closing(sqlite3.connect(db)) as con:
        rooms = dict(con.execute("SELECT id, room FROM issues").fetchall())
    assert rooms == {
        "i1": "Living",
        "i2": "Kitchen",
        "i3": "Other",
        "i4": "Bath 2",
        "i5": "Other",  # issues.room is not nullable: a blank room becomes Other
    }


def test_scope_line_room_backfilled(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = _cfg(f"sqlite:///{db}")
    command.upgrade(cfg, "0002")
    _seed_at_0002(db)
    command.upgrade(cfg, "0003")
    with closing(sqlite3.connect(db)) as con:
        rooms = dict(con.execute("SELECT id, room FROM scope_lines").fetchall())
    # Back-filled from the line's issue, after that issue's room was normalised.
    assert rooms == {"l1": "Living", "l2": "Kitchen", "l3": None}


def test_new_user_columns_default_on_existing_rows(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    cfg = _cfg(f"sqlite:///{db}")
    command.upgrade(cfg, "0002")
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO users (id, email, display_name, roles, active, created_at)"
            " VALUES ('a', 'a@example.com', 'A', '[]', 1, ?)",
            (TS,),
        )
        con.commit()
    command.upgrade(cfg, "0003")
    with closing(sqlite3.connect(db)) as con:
        row = con.execute(
            "SELECT failed_logins, locked_until, session_epoch FROM users WHERE id = 'a'"
        ).fetchone()
    assert row == (0, None, 0)


def test_same_media_hash_allowed_in_two_phases(session: Session, unit: Unit) -> None:
    def media(phase: str) -> Media:
        return Media(
            unit_id=unit.id,
            phase=phase,
            kind="photo",
            mime="image/jpeg",
            storage_key="k/shared",
            sha256="e" * 64,
            bytes=10,
        )

    session.add_all([media("before"), media("after")])
    session.flush()
    session.add(media("after"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_media_unique_is_by_unit_hash_and_phase_after_migration(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    command.upgrade(_cfg(url), "head")
    engine = make_engine(url)
    uniques = {tuple(u["column_names"]) for u in inspect(engine).get_unique_constraints("media")}
    engine.dispose()
    assert ("unit_id", "sha256", "phase") in uniques
    assert ("unit_id", "sha256") not in uniques


def _upload(kind: str, *, active: bool) -> ReferenceUpload:
    return ReferenceUpload(kind=kind, content="x", sha256="0" * 64, row_count=1, active=active)


def test_one_active_reference_upload_per_kind(session: Session) -> None:
    session.add_all(
        [
            _upload("inventory", active=True),
            _upload("labor", active=True),
            _upload("inventory", active=False),
            _upload("inventory", active=False),
        ]
    )
    session.flush()
    session.add(_upload("inventory", active=True))
    with pytest.raises(IntegrityError):
        session.flush()


def test_outbox_dedupe_key_unique_when_set(session: Session) -> None:
    def row(key: str | None) -> Outbox:
        return Outbox(to=["pm@example.com"], subject="s", body="b", dedupe_key=key)

    session.add_all([row(None), row(None), row("summary:2026-12-01:pm@example.com")])
    session.flush()
    session.add(row("summary:2026-12-01:pm@example.com"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_outbox_defaults(session: Session) -> None:
    row = Outbox(to=["pm@example.com"], subject="s", body="b")
    session.add(row)
    session.flush()
    assert (row.status, row.attempts, row.sent_at, row.last_error) == ("pending", 0, None, None)
    assert row.next_attempt_at.tzinfo is not None and row.created_at.tzinfo is not None


def _media_sql(con: sqlite3.Connection, media_id: str, phase: str, sha: str) -> None:
    con.execute(
        "INSERT INTO media (id, unit_id, phase, kind, mime, storage_key, sha256, bytes, created_at)"
        " VALUES (?, 'u1', ?, 'photo', 'image/jpeg', ?, ?, 10, ?)",
        (media_id, phase, f"k/{media_id}", sha, TS),
    )


def test_media_rows_and_old_constraint_survive_down_and_up(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    url = f"sqlite:///{db}"
    cfg = _cfg(url)
    command.upgrade(cfg, "0002")
    _seed_at_0002(db)
    with closing(sqlite3.connect(db)) as con:
        _media_sql(con, "m1", "before", "a" * 64)
        con.commit()
    command.upgrade(cfg, "0003")
    command.downgrade(cfg, "0002")
    engine = make_engine(url)
    uniques = {tuple(u["column_names"]) for u in inspect(engine).get_unique_constraints("media")}
    engine.dispose()
    assert ("unit_id", "sha256") in uniques
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT id FROM media").fetchall() == [("m1",)]


def test_downgrade_refused_before_any_change_when_hash_is_in_two_phases(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    url = f"sqlite:///{db}"
    cfg = _cfg(url)
    command.upgrade(cfg, "0002")
    _seed_at_0002(db)
    command.upgrade(cfg, "0003")
    with closing(sqlite3.connect(db)) as con:
        _media_sql(con, "m1", "before", "b" * 64)
        _media_sql(con, "m2", "after", "b" * 64)
        con.commit()
    with pytest.raises(RuntimeError, match="two phases"):
        command.downgrade(cfg, "0002")
    # Nothing changed: still at 0003 with every table, and upgrade/downgrade still work.
    assert {"outbox", "activity", "reference_uploads"} <= _tables(url)
    assert "_alembic_tmp_media" not in _tables(url)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT version_num FROM alembic_version").fetchone() == ("0003",)
        con.execute("DELETE FROM media WHERE id = 'm2'")
        con.commit()
    command.downgrade(cfg, "0002")
    assert "outbox" not in _tables(url)


def test_offline_upgrade_through_0003_refused(tmp_path: Path) -> None:
    cfg = _cfg(f"sqlite:///{tmp_path / 'm.db'}")
    with pytest.raises(RuntimeError, match="online"):
        command.upgrade(cfg, "0002:0003", sql=True)
