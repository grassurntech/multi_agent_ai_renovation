"""QA (batch 4, PR 3): two writers on the task order at once, on a file database."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from commission_support import TODAY
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_qa_b4_vendors_concurrency import _race, _setup

from reno_agents.config import Settings
from reno_agents.db.models import Task, TaskLink
from reno_agents.services.task_links import add_link

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


def _settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        timezone="UTC",
    )


def test_two_opposite_links_racing_never_store_a_loop(tmp_path: Path) -> None:
    factory, ids = _setup(tmp_path)
    with factory() as s:
        other = s.scalars(
            select(Task.id).where(Task.unit_id == ids["unit"], Task.id != ids["paint"])
        ).first()
    assert other is not None
    settings = _settings()

    def link(before: str, after: str) -> Callable[[Session], object]:
        return lambda s: add_link(
            s,
            ids["unit"],
            before_task_id=before,
            after_task_id=after,
            actor_id=ids["pm"],
            today=TODAY,
            settings=settings,
        )

    results = _race(factory, [link(ids["paint"], other), link(other, ids["paint"])])

    with factory() as s:
        stored = [(r.before_task_id, r.after_task_id) for r in s.scalars(select(TaskLink))]
    assert len(stored) <= 1, (results, stored)  # a loop must never be stored
    assert results.count("ok") == len(stored), results
