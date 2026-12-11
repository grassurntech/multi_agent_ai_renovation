"""Adversarial QA for task order (batch 4, PR 3): loops, limits, replan side effects, races.

Tests marked ``xfail(strict=True)`` document a confirmed weakness: they flip to a failure (and so
must be un-marked) once the weakness is fixed. Every name here is made up.
"""

import os
from pathlib import Path

import pytest
from commission_support import TODAY, Job, make_job
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Task, Unit
from reno_agents.services import daily
from reno_agents.services.coordination import set_task_status
from reno_agents.services.task_links import add_link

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
def job(session: Session, unit: Unit) -> Job:
    return make_job(session, unit)


def _link(s: Session, job: Job, before: Task, after: Task, settings: Settings, *, today=TODAY):
    return add_link(
        s,
        job.unit.id,
        before_task_id=before.id,
        after_task_id=after.id,
        actor_id=job.pm.id,
        today=today,
        settings=settings,
    )


def _done(s: Session, job: Job, task: Task) -> None:
    set_task_status(s, task.id, "done", actor_id=job.pm.id, today=TODAY)


# --- loops that hide behind a finished task ------------------------------------------------------


def test_loop_hidden_behind_done_task_is_refused(
    session: Session, job: Job, settings: Settings
) -> None:
    """paint done; link paint->trim is inert, and trim->paint would close a loop the moment
    paint is reopened (QA-B4P3-1). It is refused when it is added."""
    _done(session, job, job.paint)
    _link(session, job, job.paint, job.trim, settings)

    with pytest.raises(ValueError, match="would wait for each other"):
        _link(session, job, job.trim, job.paint, settings)

    set_task_status(session, job.paint.id, "in_progress", actor_id=job.pm.id, today=TODAY)
    assert daily.projected_finish(session, job.unit, today=TODAY, settings=settings)


def test_the_daily_run_survives_a_stored_loop(
    session: Session, job: Job, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever got the loop into the database, one unit's loop must not stop the company's
    daily summary (the run falls back to 'finish unavailable' for that unit)."""
    from reno_agents.db.models import TaskLink

    session.add_all(
        [
            TaskLink(unit_id=job.unit.id, before_task_id=job.paint.id, after_task_id=job.trim.id),
            TaskLink(unit_id=job.unit.id, before_task_id=job.trim.id, after_task_id=job.paint.id),
        ]
    )
    session.flush()
    monkeypatch.setattr(daily, "_highlights", lambda f, u, s: ("fine.", []))
    summary = daily.daily_run(session, today=TODAY, settings=settings, holder="qa-loop")
    assert summary is not None


def test_a_stored_loop_can_be_undone_by_removing_one_link(
    session: Session, job: Job, settings: Settings
) -> None:
    from reno_agents.db.models import TaskLink
    from reno_agents.services.task_links import remove_link, unit_links

    first = TaskLink(unit_id=job.unit.id, before_task_id=job.paint.id, after_task_id=job.trim.id)
    back = TaskLink(unit_id=job.unit.id, before_task_id=job.trim.id, after_task_id=job.paint.id)
    session.add_all([first, back])
    session.flush()
    with pytest.raises(ValueError, match="wait for each other"):  # any new link is refused
        _link(session, job, job.floor, job.paint, settings)
    remove_link(session, job.unit.id, back.id, actor_id=job.pm.id, today=TODAY, settings=settings)
    assert unit_links(session, job.unit.id) == [(job.paint.id, job.trim.id)]
