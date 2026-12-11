"""Functional QA, user testing batch 4 PR 2: two writers at once on a file database, and
migration 0009 against the models and against rows that use it. Every name is made up."""

import threading
from collections.abc import Callable
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from commission_support import TODAY, D, make_job
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db import make_engine, make_session_factory
from reno_agents.db.models import Base, Baseline, Commission, CostEntry, Unit
from reno_agents.services.commissions import commission_tasks, decide_commission
from reno_agents.services.coordination import record_commission_invoice

REPO = Path(__file__).resolve().parents[2]


def _cfg(db: Path) -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _setup(tmp_path: Path) -> tuple[sessionmaker[Session], dict[str, str]]:
    db = tmp_path / "race.db"
    command.upgrade(_cfg(db), "head")
    factory = make_session_factory(make_engine(f"sqlite:///{db}"))
    with factory() as s:
        unit = Unit(code="U-RACE", label="Race unit")
        s.add(unit)
        s.flush()
        job = make_job(s, unit)
        ids = {
            "unit": unit.id,
            "pm": job.pm.id,
            "am": job.am.id,
            "painter": job.painter.id,
            "floorer": job.floorer.id,
            "paint": job.paint.id,
        }
        s.commit()
    return factory, ids


def _race(factory: sessionmaker[Session], actions: list[Callable[[Session], object]]) -> list[str]:
    barrier = threading.Barrier(len(actions))
    results: list[str] = []

    def run(action: Callable[[Session], object]) -> None:
        barrier.wait()
        try:
            with factory() as s:
                action(s)
                s.commit()
            results.append("ok")
        except Exception as exc:  # noqa: BLE001 - the test reads what was raised
            results.append(type(exc).__name__)

    threads = [threading.Thread(target=run, args=(a,)) for a in actions]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return sorted(results)


def test_two_vendors_racing_for_one_task_give_one_commission(tmp_path: Path) -> None:
    factory, ids = _setup(tmp_path)

    def give(vendor: str) -> Callable[[Session], object]:
        return lambda s: commission_tasks(
            s,
            ids["unit"],
            vendor_id=ids[vendor],
            task_ids=[ids["paint"]],
            quote=D("1200"),
            actor_id=ids["pm"],
            today=TODAY,
        )

    assert _race(factory, [give("painter"), give("floorer")]) == ["TaskTaken", "ok"]
    with factory() as s:
        assert len(list(s.scalars(select(Commission)))) == 1


def test_two_decisions_racing_raise_the_budget_once(tmp_path: Path) -> None:
    factory, ids = _setup(tmp_path)
    with factory() as s:
        given = commission_tasks(
            s,
            ids["unit"],
            vendor_id=ids["painter"],
            task_ids=[ids["paint"]],
            quote=D("1500"),
            actor_id=ids["pm"],
            today=TODAY,
        )
        approval_id = given.approval_id
        s.commit()

    def decide(s: Session) -> object:
        return decide_commission(
            s, approval_id, approver_id=ids["am"], approve=True, note=None, today=TODAY
        )

    assert _race(factory, [decide, decide]) == ["ValueError", "ok"]
    with factory() as s:
        budgets = sorted(b.approved_budget for b in s.scalars(select(Baseline)))
    assert budgets == [D("4400"), D("4700")]


def test_one_invoice_reference_racing_itself_is_stored_once(tmp_path: Path) -> None:
    factory, ids = _setup(tmp_path)
    with factory() as s:
        given = commission_tasks(
            s,
            ids["unit"],
            vendor_id=ids["painter"],
            task_ids=[ids["paint"]],
            quote=D("1200"),
            actor_id=ids["pm"],
            today=TODAY,
        )
        commission_id = given.id
        s.commit()

    def invoice(s: Session) -> object:
        return record_commission_invoice(
            s, commission_id, invoice_ref="BP-1", total=D("100"), actor_id=ids["pm"]
        )

    assert _race(factory, [invoice, invoice]) == ["ValueError", "ok"]
    with factory() as s:
        assert [e.amount for e in s.scalars(select(CostEntry))] == [D("100")]


def test_the_migrated_schema_matches_the_new_models(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    command.upgrade(_cfg(db), "head")
    engine = make_engine(f"sqlite:///{db}")
    with engine.connect() as con:
        diff = compare_metadata(MigrationContext.configure(con), Base.metadata)
    engine.dispose()
    mine = ("vendors", "commissions", "commission_tasks", "commission_id")
    assert [d for d in diff if any(name in str(d) for name in mine)] == []


def test_0009_downgrade_with_commissions_in_use_keeps_the_costs(tmp_path: Path) -> None:
    factory, ids = _setup(tmp_path)
    with factory() as s:
        given = commission_tasks(
            s,
            ids["unit"],
            vendor_id=ids["painter"],
            task_ids=[ids["paint"]],
            quote=D("1200"),
            actor_id=ids["pm"],
            today=TODAY,
        )
        record_commission_invoice(
            s, given.id, invoice_ref="BP-1", total=D("100"), actor_id=ids["pm"]
        )
        s.commit()
    factory.kw["bind"].dispose()
    db = tmp_path / "race.db"

    command.downgrade(_cfg(db), "0008")
    command.upgrade(_cfg(db), "head")

    factory = make_session_factory(make_engine(f"sqlite:///{db}"))
    with factory() as s:
        assert [(e.amount, e.commission_id) for e in s.scalars(select(CostEntry))] == [
            (D("100"), None)
        ]
