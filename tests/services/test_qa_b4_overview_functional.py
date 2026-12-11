"""QA, user testing batch 4 PR 1: the overview in states the build tests don't reach.

The first three tests fail at 02076a8 and pin real bugs. The parity grid passes and guards the
anti-goal "the overview and the daily escalation email disagree".
"""

# ruff: noqa: F811  (fixtures imported from test_overview are named again as arguments)

from datetime import timedelta
from decimal import Decimal
from itertools import product

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_overview import (  # noqa: F401  (fixtures)
    TODAY,
    _in_progress,
    _no_reno_env,
    _task,
    pm,
    settings,
)

from reno_agents.calc.status import Level
from reno_agents.config import Settings
from reno_agents.db.models import Baseline, CostEntry, Media, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services import daily
from reno_agents.services.coordination import mark_work_complete, set_task_status
from reno_agents.services.overview import unit_overview


def _all_tasks_done_not_marked_complete(s: Session, unit: Unit, pm: User) -> None:
    """In progress, every task done five days ago, the PM has not pressed Work complete yet
    (for instance because the after photos are still missing)."""
    line = _in_progress(s, unit, pm, planned_finish=TODAY)
    _task(s, unit, line, status="done", done_on=TODAY - timedelta(days=5))


def test_missed_ready_by_is_late_when_all_tasks_are_done_but_work_is_not_complete(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    _all_tasks_done_not_marked_complete(session, unit, pm)
    unit.ready_by = TODAY - timedelta(days=3)
    session.flush()

    ov = unit_overview(session, unit, today=TODAY, settings=settings)

    # The unit isn't ready and its date went by three days ago: it can't be "On track".
    assert ov.timeline.level is Level.LATE, (ov.timeline, ov.projected_finish)


def test_passed_move_in_is_flagged_when_all_tasks_are_done_but_work_is_not_complete(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    _all_tasks_done_not_marked_complete(session, unit, pm)
    unit.move_in_on = TODAY - timedelta(days=1)
    session.flush()

    ov = unit_overview(session, unit, today=TODAY, settings=settings)

    # The tenant's date was yesterday and the unit still hasn't been handed over.
    assert "Handover after move-in" in [r.text for r in ov.timeline.reasons], ov.timeline
    assert ov.timeline.level is Level.LATE


def test_a_ready_unit_is_not_left_late_by_a_blocked_task_nobody_can_update(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY)
    task = _task(session, unit, line)
    unit.ready_by = TODAY
    session.add(
        Media(
            unit_id=unit.id,
            phase="after",
            room="Other",
            kind="photo",
            mime="image/jpeg",
            storage_key="qa/after.jpg",
            sha256="0" * 64,
            bytes=1,
        )
    )
    session.flush()
    set_task_status(session, task.id, "blocked", actor_id=pm.id, today=TODAY - timedelta(days=20))

    try:
        mark_work_complete(session, unit.id, pm_id=pm.id, today=TODAY)
    except (GuardFailed, ValueError):
        return  # an acceptable fix: work can't be completed with a blocked task
    unit.stage = Stage.READY_TO_LEASE.value  # QA passed
    session.flush()

    ov = unit_overview(session, unit, today=TODAY, settings=settings)

    # set_task_status only works while in progress, so this red badge could never be cleared,
    # and the daily run never escalates a unit that isn't in progress.
    assert ov.unit.level is not Level.LATE, ov.unit


def test_overview_late_matches_the_daily_escalations_across_the_thresholds(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY)
    task = _task(session, unit, line)
    base = session.scalars(select(Baseline).where(Baseline.unit_id == unit.id)).one()
    cost = CostEntry(scope_line_id=line.id, kind="labor", amount=Decimal("1"), entered_by=pm.id)
    session.add(cost)
    disagreements = []
    for slip, spend, blocked, budget in product(
        (-3, 0, 1, 6, 7, 8, 400),
        ("1", "1000", "1000.01", "1100", "1100.01"),
        (None, 0, 2, 3),
        ("1000", "0"),
    ):
        base.planned_finish = TODAY - timedelta(days=slip)
        base.approved_budget = Decimal(budget)
        cost.amount = Decimal(spend)
        task.status = "not_started" if blocked is None else "blocked"
        task.blocked_since = None if blocked is None else TODAY - timedelta(days=blocked)
        session.flush()

        ov = unit_overview(session, unit, today=TODAY, settings=settings)
        emailed = set(daily._evaluate(session, unit, today=TODAY, settings=settings).reasons)

        pairs = (("blocked", ov.unit), ("slip", ov.timeline), ("overspend", ov.budget))
        shown = {kind for kind, status in pairs if status.level is Level.LATE}
        if shown != emailed:
            disagreements.append((slip, spend, blocked, budget, shown, emailed))
    assert not disagreements, disagreements[:5]
