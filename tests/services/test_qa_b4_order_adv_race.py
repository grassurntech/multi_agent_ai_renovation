"""Adversarial QA for task order: two writers at once on a file SQLite database.

Without a working write lock, "A before B" and "B before A" could both pass the loop check and
both commit, and two links to a task with nine predecessors could both pass the limit check.
"""

import os
import threading
from pathlib import Path

import pytest
from commission_support import TODAY, line_and_task, make_job
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Task, TaskLink, Unit
from reno_agents.services.task_links import MAX_PREDECESSORS, add_link

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        timezone="UTC",
    )


@pytest.fixture
def world(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng)
    with factory() as s:
        unit = Unit(code="U-RACE", label="Race")
        s.add(unit)
        s.flush()
        job = make_job(s, unit)
        extra = [line_and_task(s, unit, f"line-r{i}") for i in range(12)]
        s.commit()
        ids = {
            "unit": unit.id,
            "pm": job.pm.id,
            "paint": job.paint.id,
            "trim": job.trim.id,
            "extra": [t.id for t in extra],
        }
    try:
        yield factory, ids
    finally:
        eng.dispose()


def _run_together(factory: sessionmaker[Session], ids: dict, settings: Settings, pairs) -> list:
    barrier = threading.Barrier(len(pairs), timeout=5)
    outcomes: list = [None] * len(pairs)

    def work(i: int, before: str, after: str) -> None:
        with factory() as s:
            try:
                barrier.wait()
                add_link(
                    s, ids["unit"], before_task_id=before, after_task_id=after,
                    actor_id=ids["pm"], today=TODAY, settings=settings,
                )  # fmt: skip
                s.commit()
                outcomes[i] = "ok"
            except Exception as exc:  # noqa: BLE001
                s.rollback()
                outcomes[i] = type(exc).__name__

    threads = [threading.Thread(target=work, args=(i, b, a)) for i, (b, a) in enumerate(pairs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return outcomes


@pytest.mark.parametrize("round_", range(5))
def test_opposite_links_at_once_never_both_commit(world, settings: Settings, round_: int) -> None:
    factory, ids = world
    outcomes = _run_together(
        factory, ids, settings, [(ids["paint"], ids["trim"]), (ids["trim"], ids["paint"])]
    )
    with factory() as s:
        count = s.scalar(select(func.count()).select_from(TaskLink))
    assert count == 1, (outcomes, count)
    assert sorted(outcomes) == ["ValueError", "ok"], outcomes


@pytest.mark.parametrize("round_", range(3))
def test_the_predecessor_limit_holds_under_two_writers(
    world, settings: Settings, round_: int
) -> None:
    factory, ids = world
    with factory() as s:
        for before in ids["extra"][: MAX_PREDECESSORS - 1]:
            add_link(
                s, ids["unit"], before_task_id=before, after_task_id=ids["trim"],
                actor_id=ids["pm"], today=TODAY, settings=settings,
            )  # fmt: skip
        s.commit()
    outcomes = _run_together(
        factory,
        ids,
        settings,
        [(ids["extra"][MAX_PREDECESSORS - 1], ids["trim"]), (ids["extra"][11], ids["trim"])],
    )
    with factory() as s:
        waits = s.scalar(
            select(func.count()).select_from(TaskLink).where(TaskLink.after_task_id == ids["trim"])
        )
        assert s.scalar(select(func.count()).select_from(Task)) is not None
    assert waits == MAX_PREDECESSORS, (outcomes, waits)
