"""Migration 0002: at most one unfinished job per (unit, kind), enforced by the database."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reno_agents.db import make_engine
from reno_agents.db.models import Job, Unit

REPO = Path(__file__).resolve().parents[2]


def _job(unit_id: str | None, kind: str = "assess_unit", status: str = "queued") -> Job:
    return Job(kind=kind, unit_id=unit_id, payload={}, status=status)


@pytest.mark.parametrize("second_status", ["queued", "running"])
def test_second_unfinished_job_for_unit_and_kind_rejected(
    session: Session, unit: Unit, second_status: str
) -> None:
    session.add(_job(unit.id, status="running"))
    session.flush()
    session.add(_job(unit.id, status=second_status))
    with pytest.raises(IntegrityError):
        session.flush()


def test_finished_jobs_do_not_block_a_new_one(session: Session, unit: Unit) -> None:
    session.add_all([_job(unit.id, status="done"), _job(unit.id, status="failed")])
    session.add(_job(unit.id, status="queued"))
    session.flush()


def test_other_kind_and_unitless_jobs_are_not_constrained(session: Session, unit: Unit) -> None:
    session.add_all([_job(unit.id), _job(unit.id, kind="plan_unit")])
    session.add_all([_job(None, kind="daily_run"), _job(None, kind="daily_run")])
    session.flush()


def test_migration_0002_creates_and_drops_the_partial_index(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0002")
    engine = make_engine(url)
    ix = {i["name"]: i for i in inspect(engine).get_indexes("jobs")}
    engine.dispose()
    found = ix["uq_jobs_unit_id_kind_unfinished"]
    assert found["unique"] and found["column_names"] == ["unit_id", "kind"]
    assert "status IN ('queued', 'running')" in str(found["dialect_options"]["sqlite_where"])

    command.downgrade(cfg, "0001")
    engine = make_engine(url)
    assert "uq_jobs_unit_id_kind_unfinished" not in {
        i["name"] for i in inspect(engine).get_indexes("jobs")
    }
    engine.dispose()
