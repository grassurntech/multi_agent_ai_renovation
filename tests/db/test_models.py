import importlib.util
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import UniqueConstraint, inspect, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from reno_agents.db import (
    Base,
    make_engine,
    make_session_factory,
    new_id,
    sqlite_foreign_keys_off,
    utc_param,
    utcnow,
)
from reno_agents.db.models import (
    Baseline,
    EscalationSent,
    Job,
    Lock,
    Media,
    MediaFrame,
    Unit,
    User,
)
from reno_agents.db.schema_doc import render_schema_markdown

REPO = Path(__file__).resolve().parents[2]


def test_decimal_round_trips_exactly_on_sqlite(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 't.db'}")
    Base.metadata.create_all(engine)
    with make_session_factory(engine)() as s:
        u = Unit(code="U-1", label="Sample unit")
        s.add(u)
        s.flush()
        b = Baseline(
            unit_id=u.id,
            version=1,
            start_on=date(2026, 11, 30),
            planned_finish=date(2026, 12, 4),
            approved_budget=Decimal("1234567.891234"),
        )
        s.add(b)
        s.commit()
        assert s.get(Baseline, b.id).approved_budget == Decimal("1234567.891234")  # type: ignore[union-attr]
    engine.dispose()


def test_decimal_rejects_float(session: Session, unit: Unit) -> None:
    session.add(
        Baseline(
            unit_id=unit.id,
            version=1,
            start_on=date(2026, 11, 30),
            planned_finish=date(2026, 12, 4),
            approved_budget=1234.5,  # type: ignore[arg-type]
        )
    )
    with pytest.raises(StatementError, match="Decimal only"):
        session.flush()


def _media(unit_id: str, sha: str) -> Media:
    return Media(
        unit_id=unit_id,
        phase="before",
        kind="photo",
        mime="image/jpeg",
        storage_key=f"k/{sha}",
        sha256=sha,
        bytes=10,
    )


def test_duplicate_media_hash_rejected_per_unit(session: Session, unit: Unit) -> None:
    session.add(_media(unit.id, "a" * 64))
    session.flush()
    session.add(_media(unit.id, "a" * 64))
    with pytest.raises(IntegrityError):
        session.flush()


def test_same_media_hash_allowed_in_other_unit(session: Session, unit: Unit) -> None:
    other = Unit(code="U-TEST-2", label="Other")
    session.add(other)
    session.flush()
    session.add_all([_media(unit.id, "b" * 64), _media(other.id, "b" * 64)])
    session.flush()


def test_media_frame_unique_per_media_timestamp(session: Session, unit: Unit) -> None:
    m = _media(unit.id, "c" * 64)
    session.add(m)
    session.flush()
    session.add(MediaFrame(media_id=m.id, ts_s=Decimal("1.5"), storage_key="f1"))
    session.flush()
    session.add(MediaFrame(media_id=m.id, ts_s=Decimal("1.5"), storage_key="f2"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_escalation_unique_per_unit_kind_key(session: Session, unit: Unit) -> None:
    def esc() -> EscalationSent:
        return EscalationSent(unit_id=unit.id, kind="slip", key="k", magnitude=Decimal("3"))

    session.add(esc())
    session.flush()
    session.add(esc())
    with pytest.raises(IntegrityError):
        session.flush()


def test_foreign_keys_enforced(session: Session) -> None:
    session.add(_media("no-such-unit", "d" * 64))
    with pytest.raises(IntegrityError):
        session.flush()


def test_defaults(session: Session, unit: Unit) -> None:
    assert unit.stage == "draft"
    assert len(unit.id) == 36
    session.refresh(unit)
    assert unit.created_at.tzinfo is not None
    u = User(email="a@example.com", display_name="A", roles=["pm"])
    j = Job(kind="x")
    session.add_all([u, j])
    session.flush()
    assert u.active is True and u.password_hash is None
    assert (j.status, j.attempts, j.payload) == ("queued", 0, {})
    assert j.max_attempts >= 1


def test_timestamp_reads_back_utc(session: Session, unit: Unit, engine) -> None:  # type: ignore[no-untyped-def]
    when = datetime(2026, 11, 27, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    session.add(Lock(name="n", holder="h", expires_at=when))
    session.commit()
    session.expire_all()
    got = session.get(Lock, "n")
    assert got is not None
    assert got.expires_at.tzinfo == UTC
    assert got.expires_at == when
    session.refresh(unit)
    assert unit.created_at.tzinfo == UTC


def test_naive_datetime_rejected(session: Session) -> None:
    session.add(Lock(name="n", holder="h", expires_at=datetime(2026, 1, 1)))  # noqa: DTZ001
    with pytest.raises(StatementError, match="timezone-aware"):
        session.flush()


def test_lock_primary_key_is_name() -> None:
    assert [c.name for c in Lock.__table__.primary_key.columns] == ["name"]
    assert "id" not in Lock.__table__.c


def test_nullability_and_indexes() -> None:
    t = Base.metadata.tables
    assert t["users"].c.password_hash.nullable
    assert not t["users"].c.display_name.nullable
    assert t["scope_lines"].c.procurement_note.nullable
    assert t["scope_lines"].c.approval_id.nullable
    assert not t["qa_reports"].c.budget_spent.nullable
    assert t["qa_reports"].c.actual_finish.nullable
    assert not t["qa_reports"].c.planned_finish.nullable
    for table in t.values():
        indexed = {c.name for i in table.indexes for c in i.columns}
        for col in table.c:
            if col.foreign_keys:
                assert col.name in indexed, f"{table.name}.{col.name} FK not indexed"
    for tbl, col in [("jobs", "status"), ("jobs", "run_after"), ("units", "stage")]:
        assert t[tbl].c[col].index


def test_ids_are_uuid4_strings() -> None:
    import uuid

    assert uuid.UUID(new_id()).version == 4
    assert utcnow().tzinfo == UTC


def _alembic_config(url: str) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _uniques(inspector, table: str) -> set[tuple[str, ...]]:  # type: ignore[no-untyped-def]
    out = {tuple(sorted(u["column_names"])) for u in inspector.get_unique_constraints(table)}
    out |= {
        tuple(sorted(i["column_names"])) for i in inspector.get_indexes(table) if i.get("unique")
    }
    return out


def test_alembic_upgrade_matches_models(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    command.upgrade(_alembic_config(url), "head")
    engine = make_engine(url)
    insp = inspect(engine)
    assert set(insp.get_table_names()) - {"alembic_version"} == set(Base.metadata.tables)
    for name, table in Base.metadata.tables.items():
        assert [c["name"] for c in insp.get_columns(name)] == [c.name for c in table.columns], name
        by_name = {c["name"]: c for c in insp.get_columns(name)}
        for col in table.columns:
            assert by_name[col.name]["nullable"] == col.nullable, f"{name}.{col.name}"
        model_unique = {tuple(sorted(col.name for col in table.columns if col.unique))}
        model_unique -= {()}
        model_unique |= {
            tuple(sorted(c.name for c in uc.columns))
            for uc in table.constraints
            if isinstance(uc, UniqueConstraint)
        }
        model_unique |= {
            tuple(sorted(c.name for c in i.columns)) for i in table.indexes if i.unique
        }
        assert model_unique == _uniques(insp, name), name
        model_fks = {(fk.parent.name, fk.column.table.name) for fk in table.foreign_keys}
        db_fks = {
            (fk["constrained_columns"][0], fk["referred_table"])
            for fk in insp.get_foreign_keys(name)
        }
        assert model_fks == db_fks, name
        model_ix = {c.name for i in table.indexes if not i.unique for c in i.columns}
        db_ix = {
            c for i in insp.get_indexes(name) if not i.get("unique") for c in i["column_names"]
        }
        assert model_ix == db_ix, name
    engine.dispose()

    command.downgrade(_alembic_config(url), "base")
    engine = make_engine(url)
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    engine.dispose()


def test_alembic_does_not_touch_default_database(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'x.db'}"
    command.upgrade(_alembic_config(url), "head")
    assert (tmp_path / "x.db").exists()
    with closing(sqlite3.connect(tmp_path / "x.db")) as con:
        assert con.execute("select version_num from alembic_version").fetchone()


def test_schema_doc_is_current() -> None:
    doc = (REPO / "docs" / "generated" / "db-schema.md").read_text(encoding="utf-8")
    assert doc == render_schema_markdown(Base.metadata)


def test_schema_doc_is_deterministic_and_lists_everything() -> None:
    out = render_schema_markdown(Base.metadata)
    assert out == render_schema_markdown(Base.metadata)
    assert out.startswith("# Database Schema (generated)")
    assert "uv run python scripts/gen_db_schema.py" in out
    for name in Base.metadata.tables:
        assert f"## `{name}`" in out


def test_marker_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("gate_conftest", REPO / "tests" / "conftest.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    skip_reason = mod.skip_reason

    monkeypatch.delenv("RENO_LIVE_TESTS", raising=False)
    assert skip_reason({"live"}) is not None
    monkeypatch.setenv("RENO_LIVE_TESTS", "1")
    assert skip_reason({"live"}) is None
    assert skip_reason(set()) is None
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert skip_reason({"requires_ffmpeg"}) is not None
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}")
    assert skip_reason({"requires_ffmpeg"}) is None


def test_select_works(session: Session, unit: Unit) -> None:
    assert session.scalar(select(Unit).where(Unit.code == "U-TEST-1")) is unit
    assert session.scalar(text("select 1")) == 1


def test_text_claim_query_with_typed_param_claims_job_due_exactly_now(
    session: Session, engine
) -> None:  # type: ignore[no-untyped-def]
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    job = Job(kind="x", run_after=now)
    session.add(job)
    session.commit()
    claim = text(
        "UPDATE jobs SET status='running', locked_by=:w, locked_at=:now, attempts=attempts+1 "
        "WHERE id = (SELECT id FROM jobs WHERE status='queued' AND run_after<=:now "
        "ORDER BY created_at LIMIT 1) AND status='queued' RETURNING id"
    ).bindparams(utc_param("now"))
    row = session.execute(claim, {"w": "worker-1", "now": now}).first()
    session.commit()
    assert row is not None and row[0] == job.id
    session.expire_all()
    got = session.get(Job, job.id)
    assert got is not None
    assert (got.status, got.attempts, got.locked_by) == ("running", 1, "worker-1")
    assert got.locked_at == now


def test_decimal_has_one_canonical_form(session: Session, unit: Unit) -> None:
    m = _media(unit.id, "e" * 64)
    session.add(m)
    session.flush()
    session.add(MediaFrame(media_id=m.id, ts_s=Decimal("1.5"), storage_key="f1"))
    session.flush()
    session.add(MediaFrame(media_id=m.id, ts_s=Decimal("1.50"), storage_key="f2"))
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_decimal_equality_lookup_across_exponent_forms(session: Session, unit: Unit) -> None:
    m = _media(unit.id, "f" * 64)
    session.add(m)
    session.flush()
    session.add(MediaFrame(media_id=m.id, ts_s=Decimal("1E+1"), storage_key="f"))
    session.flush()
    for form in ("10", "10.0", "1E+1", "10.000000"):
        hit = session.scalar(select(MediaFrame).where(MediaFrame.ts_s == Decimal(form)))
        assert hit is not None, form
        assert hit.ts_s == Decimal(10)
    session.expire_all()
    stored = session.scalar(text("select ts_s from media_frames"))
    assert stored == "10.000000"


@pytest.mark.parametrize("bad", ["0.0000001", "1000000000000", "-1000000000000", "NaN"])
def test_decimal_rejects_out_of_range_or_precision(session: Session, unit: Unit, bad: str) -> None:
    session.add(
        Baseline(
            unit_id=unit.id,
            version=1,
            start_on=date(2026, 11, 30),
            planned_finish=date(2026, 12, 4),
            approved_budget=Decimal(bad),
        )
    )
    with pytest.raises(StatementError, match="DecimalType"):
        session.flush()
    session.rollback()


def test_decimal_boundary_values_accepted(session: Session, unit: Unit) -> None:
    top = Decimal("999999999999.999999")
    session.add(
        Baseline(
            unit_id=unit.id,
            version=1,
            start_on=date(2026, 11, 30),
            planned_finish=date(2026, 12, 4),
            approved_budget=top,
        )
    )
    session.flush()
    session.expire_all()
    assert session.scalar(select(Baseline.approved_budget)) == top


def test_migration_batch_recreate_survives_fk_rows(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'fk.db'}"
    command.upgrade(_alembic_config(url), "head")
    engine = make_engine(url)
    with make_session_factory(engine)() as s:
        u = Unit(code="U-FK", label="FK unit")
        s.add(u)
        s.flush()
        s.add(_media(u.id, "9" * 64))
        s.commit()
    with engine.connect() as conn:
        with sqlite_foreign_keys_off(conn):
            op = Operations(MigrationContext.configure(conn))
            with op.batch_alter_table("units", recreate="always") as batch:
                batch.alter_column("label", existing_type=sa_string(), nullable=False)
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("select count(*) from units").scalar() == 1
        assert conn.exec_driver_sql("select count(*) from media").scalar() == 1
    engine.dispose()


def sa_string():  # type: ignore[no-untyped-def]
    from sqlalchemy import String  # noqa: PLC0415

    return String()
