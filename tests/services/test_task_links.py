"""Task order: "must finish before" links (delivery and oversight §8)."""

import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from commission_support import START, TODAY, Job, baselines, log, make_job, user
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import ScopeLine, Task, TaskLink, Unit
from reno_agents.domain.enums import Stage
from reno_agents.services import daily
from reno_agents.services.coordination import check_schedule
from reno_agents.services.task_links import (
    MAX_LINKS_PER_UNIT,
    MAX_PREDECESSORS,
    add_link,
    remove_link,
    unit_links,
)

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
# "Today" for these tests is Friday 11 Dec 2026 (the unit was approved on Monday the 7th), so
# unfinished tasks are re-planned from Friday; a task that waits starts on Monday the 14th.
FRI = TODAY
MON = date(2026, 12, 14)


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


def _link(
    s: Session, job: Job, before: Task, after: Task, settings: Settings, *, actor: str | None = None
) -> TaskLink:
    return add_link(
        s,
        job.unit.id,
        before_task_id=before.id,
        after_task_id=after.id,
        actor_id=actor or job.pm.id,
        today=TODAY,
        settings=settings,
    )


def _dates(task: Task) -> tuple[date, date]:
    return task.planned_start, task.planned_finish


def test_add_link_replans_unfinished_tasks(session: Session, job: Job, settings: Settings) -> None:
    """paint, trim (paint step) and floor (flooring step): the trade order says floor waits for
    both paint tasks. A link makes trim wait for paint too."""
    before = len(baselines(session, job.unit))

    link = _link(session, job, job.paint, job.trim, settings)

    assert unit_links(session, job.unit.id) == [(job.paint.id, job.trim.id)]
    assert (link.unit_id, link.created_by) == (job.unit.id, job.pm.id)
    # A day each: paint Friday, trim Monday (after it), floor Tuesday (after both).
    assert _dates(job.paint) == (FRI, FRI)
    assert _dates(job.trim) == (MON, MON)
    assert _dates(job.floor) == (MON + timedelta(days=1),) * 2
    # The plan stays as it was approved, so the longer job shows as slip.
    assert len(baselines(session, job.unit)) == before
    [entry] = log(session, "task_link_added")
    assert entry.actor_user_id == job.pm.id


def test_done_tasks_are_not_replanned_and_a_link_to_one_changes_nothing(
    session: Session, job: Job, settings: Settings
) -> None:
    job.paint.status = "done"
    job.paint.done_on = TODAY
    job.paint.planned_start = job.paint.planned_finish = START
    session.flush()

    _link(session, job, job.paint, job.trim, settings)

    assert _dates(job.paint) == (START, START)
    assert _dates(job.trim) == (FRI, FRI)  # nothing to wait for
    assert unit_links(session, job.unit.id) == [(job.paint.id, job.trim.id)]  # but kept


def test_remove_link_replans_and_is_logged(session: Session, job: Job, settings: Settings) -> None:
    link = _link(session, job, job.paint, job.trim, settings)
    assert _dates(job.trim)[0] == MON

    remove_link(session, job.unit.id, link.id, actor_id=job.pm.id, today=TODAY, settings=settings)

    assert unit_links(session, job.unit.id) == []
    assert _dates(job.trim) == (FRI, FRI)
    assert len(log(session, "task_link_removed")) == 1


def test_a_link_can_turn_round_neighbouring_trades(
    session: Session, job: Job, settings: Settings
) -> None:
    _link(session, job, job.floor, job.paint, settings)

    # Paint now waits for flooring, but flooring still waits for the other paint-step task (trim):
    # the link replaces the wait between those two tasks only.
    assert _dates(job.trim) == (FRI, FRI)
    assert _dates(job.floor) == (MON, MON)
    assert _dates(job.paint) == (MON + timedelta(days=1),) * 2


def test_self_link_refused(session: Session, job: Job, settings: Settings) -> None:
    with pytest.raises(ValueError, match="A task can't wait for itself"):
        _link(session, job, job.paint, job.paint, settings)

    assert unit_links(session, job.unit.id) == []


def test_other_units_task_is_lookup_error(session: Session, job: Job, settings: Settings) -> None:
    from commission_support import line_and_task

    other = Unit(code="U-OTHER", label="Other", stage="in_progress", pm_user_id=job.pm.id)
    session.add(other)
    session.flush()
    theirs = line_and_task(session, other, "line-other", labor="10")

    with pytest.raises(LookupError):
        _link(session, job, theirs, job.paint, settings)
    with pytest.raises(LookupError):
        _link(session, job, job.paint, theirs, settings)
    with pytest.raises(LookupError):
        add_link(
            session, job.unit.id, before_task_id="no-such", after_task_id=job.paint.id,
            actor_id=job.pm.id, today=TODAY, settings=settings,
        )  # fmt: skip

    assert list(session.scalars(select(TaskLink))) == []


def test_loop_refused_with_descriptions(session: Session, job: Job, settings: Settings) -> None:
    """paint, then flooring, then fixtures: fixtures before paint would go round."""
    from commission_support import line_and_task

    fixtures = line_and_task(
        session, job.unit, "line-d-fix", labor="50", trade="fixtures_appliances"
    )

    with pytest.raises(ValueError, match="would wait for each other") as loop:
        _link(session, job, fixtures, job.paint, settings)

    text = str(loop.value)
    assert "Work line-a-paint" in text and "Work line-c-floor" in text
    assert "Work line-d-fix" in text
    assert job.paint.id not in text  # never raw ids
    assert unit_links(session, job.unit.id) == []
    assert _dates(job.floor) == (START,) * 2  # nothing was replanned


def test_two_links_that_wait_for_each_other_are_refused(
    session: Session, job: Job, settings: Settings
) -> None:
    _link(session, job, job.paint, job.trim, settings)

    with pytest.raises(ValueError, match="would wait for each other"):
        _link(session, job, job.trim, job.paint, settings)

    assert unit_links(session, job.unit.id) == [(job.paint.id, job.trim.id)]


def test_the_same_link_twice_is_refused(session: Session, job: Job, settings: Settings) -> None:
    _link(session, job, job.paint, job.trim, settings)

    with pytest.raises(ValueError, match="already linked"):
        _link(session, job, job.paint, job.trim, settings)


def test_eleventh_predecessor_refused(session: Session, job: Job, settings: Settings) -> None:
    from commission_support import line_and_task

    after = line_and_task(session, job.unit, "line-z", labor="1", trade="clean")
    others = [
        line_and_task(session, job.unit, f"line-p{i:02d}", labor="1", trade="paint")
        for i in range(MAX_PREDECESSORS + 1)
    ]
    for task in others[:MAX_PREDECESSORS]:
        _link(session, job, task, after, settings)

    with pytest.raises(ValueError, match=f"at most {MAX_PREDECESSORS}"):
        _link(session, job, others[MAX_PREDECESSORS], after, settings)

    assert len(unit_links(session, job.unit.id)) == MAX_PREDECESSORS


def test_the_per_unit_limit_is_enforced(
    session: Session, job: Job, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("reno_agents.services.task_links.MAX_LINKS_PER_UNIT", 1)
    _link(session, job, job.paint, job.trim, settings)

    with pytest.raises(ValueError, match="at most 1 link"):
        _link(session, job, job.floor, job.trim, settings)
    assert MAX_LINKS_PER_UNIT == 300


def test_only_the_units_pm_while_approved_or_in_progress(
    session: Session, job: Job, settings: Settings
) -> None:
    other_pm = user(session, "other.pm@example.com", ["pm"])
    with pytest.raises(PermissionError):
        _link(session, job, job.paint, job.trim, settings, actor=other_pm.id)
    with pytest.raises(PermissionError):
        _link(session, job, job.paint, job.trim, settings, actor=job.am.id)

    link = _link(session, job, job.paint, job.trim, settings)
    with pytest.raises(PermissionError):
        remove_link(
            session, job.unit.id, link.id, actor_id=other_pm.id, today=TODAY, settings=settings
        )
    for stage in (Stage.PLANNED, Stage.COMPLETE, Stage.QA_REVIEW):
        job.unit.stage = stage.value
        session.flush()
        with pytest.raises(ValueError, match="approved or in progress"):
            _link(session, job, job.floor, job.trim, settings)
        with pytest.raises(ValueError, match="approved or in progress"):
            remove_link(
                session, job.unit.id, link.id, actor_id=job.pm.id, today=TODAY, settings=settings
            )
    job.unit.stage = Stage.APPROVED.value
    session.flush()
    assert _link(session, job, job.floor, job.trim, settings).unit_id == job.unit.id


def test_removing_another_units_or_an_unknown_link_is_lookup_error(
    session: Session, job: Job, settings: Settings
) -> None:
    other = Unit(code="U-OTHER", label="Other", stage="in_progress", pm_user_id=job.pm.id)
    session.add(other)
    session.flush()
    link = _link(session, job, job.paint, job.trim, settings)

    with pytest.raises(LookupError):
        remove_link(session, other.id, link.id, actor_id=job.pm.id, today=TODAY, settings=settings)
    with pytest.raises(LookupError):
        remove_link(
            session, job.unit.id, "no-such-link", actor_id=job.pm.id, today=TODAY, settings=settings
        )
    assert unit_links(session, job.unit.id) == [(job.paint.id, job.trim.id)]


def test_daily_projection_respects_links(session: Session, job: Job, settings: Settings) -> None:
    plain, _ = daily.unit_projection(session, job.unit, today=TODAY, settings=settings)
    _link(session, job, job.paint, job.trim, settings)

    linked, _ = daily.unit_projection(session, job.unit, today=TODAY, settings=settings)

    # A day longer: paint, then trim, then flooring.
    assert linked == plain + timedelta(days=1)


def test_change_request_schedule_respects_links(
    session: Session, job: Job, settings: Settings
) -> None:
    from reno_agents.services.coordination import _schedule, _unfinished_tasks

    _link(session, job, job.paint, job.trim, settings)
    tasks = _unfinished_tasks(session, job.unit.id)

    finish = _schedule(tasks, MON, settings, links=unit_links(session, job.unit.id))

    assert finish == MON + timedelta(days=2)


def test_a_loop_hidden_behind_a_done_task_is_refused(
    session: Session, job: Job, settings: Settings
) -> None:
    """A link to a done task does nothing today, but reopening the task would bring both links
    to life as a loop; so the check counts done tasks too."""
    job.paint.status = "done"
    session.flush()
    _link(session, job, job.paint, job.trim, settings)

    with pytest.raises(ValueError, match="would wait for each other") as loop:
        _link(session, job, job.trim, job.paint, settings)

    assert "Work line-a-paint" in str(loop.value) and job.paint.id not in str(loop.value)
    assert unit_links(session, job.unit.id) == [(job.paint.id, job.trim.id)]


def test_a_stored_loop_blocks_a_change_with_a_message_that_names_the_cause(
    session: Session, job: Job, settings: Settings
) -> None:
    """Demo and paint are neighbours, so "paint before demo" is allowed. A change that adds work
    between them turns it into a loop: the refusal says a task-order link is in the way, with no
    task ids and no placeholder names."""
    from commission_support import line_and_task

    from reno_agents.reference import load_reference
    from reno_agents.services.coordination import _unfinished_tasks

    demo = line_and_task(session, job.unit, "line-z-demo", labor="50", trade="demo")
    _link(session, job, job.paint, demo, settings)
    new_line = ScopeLine(
        id="line-new",
        unit_id=job.unit.id,
        tier="medium",
        description="Extra repairs",
        qty_unit="each",
        measured_qty=Decimal("1"),
        materials=Decimal("0"),
        labor=Decimal("10"),
        total=Decimal("10"),
        supply_install=False,
        procurement_needed=False,
        included=True,
        status="approved",
    )

    with pytest.raises(ValueError, match="task-order link") as refused:
        check_schedule(
            [new_line],
            start=MON,
            settings=settings,
            ref=load_reference(settings),
            keep=_unfinished_tasks(session, job.unit.id),
            links=unit_links(session, job.unit.id),
        )

    text = str(refused.value)
    assert "new-line" not in text and job.paint.id not in text and demo.id not in text
