"""QA (batch 4, PR 3): task order links, hunting for gaps the author's tests leave.

Stored links must not turn into a trap once more work joins the unit.
"""

import os
from pathlib import Path

import pytest
from commission_support import TODAY, Job, line_and_task, make_job
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import ScopeLine, Task, Unit
from reno_agents.reference import load_reference
from reno_agents.services import daily
from reno_agents.services.coordination import _unfinished_tasks, check_schedule
from reno_agents.services.task_links import add_link, unit_links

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


def _reversed_link_between_neighbours(session: Session, job: Job, settings: Settings) -> Task:
    """Only paint and fixtures are open, so fixtures-before-paint is a legal reversal."""
    job.floor.status = "done"
    session.flush()
    fixtures = line_and_task(
        session, job.unit, "line-d-fix", labor="100", trade="fixtures_appliances"
    )
    add_link(
        session,
        job.unit.id,
        before_task_id=fixtures.id,
        after_task_id=job.paint.id,
        actor_id=job.pm.id,
        today=TODAY,
        settings=settings,
    )
    return fixtures


def test_a_stored_reversal_does_not_trap_a_later_change_request(
    session: Session, job: Job, settings: Settings
) -> None:
    """The link is legal while no flooring task is open. A change request that then adds a
    flooring task sits between the two steps, which the rule treats as a loop, so the request is
    refused. The message must at least name work, not 'new-line-0' or task ids."""
    _reversed_link_between_neighbours(session, job, settings)
    ref = load_reference(settings)
    new_line = ScopeLine(
        unit_id=job.unit.id,
        tier="medium",
        description="New vinyl plank",
        qty_unit="sq_ft",
        measured_qty=100,
        task_code="L-FLR-LVP",
        room="Kitchen",
    )
    with pytest.raises(ValueError) as caught:
        check_schedule(
            [new_line],
            start=TODAY,
            settings=settings,
            ref=ref,
            keep=_unfinished_tasks(session, job.unit.id),
            links=unit_links(session, job.unit.id),
        )
    message = str(caught.value)
    assert "new-line-" not in message, message
    assert job.paint.id not in message, message


def test_daily_projection_after_new_work_degrades_cleanly(
    session: Session, job: Job, settings: Settings
) -> None:
    """A flooring task appears (rework adds tasks without a schedule check). The stored reversal
    now loops; the daily projection must raise ValueError, which its callers catch."""
    _reversed_link_between_neighbours(session, job, settings)
    line_and_task(session, job.unit, "line-e-rework", labor="100", trade="flooring")
    with pytest.raises(ValueError):
        daily.projected_finish(session, job.unit, today=TODAY, settings=settings)


# --- vendor summary on units that are past the work -------------------------------------------


def test_work_left_open_on_a_finished_unit_is_not_counted_late_or_blocked(
    session: Session, job: Job, settings: Settings
) -> None:
    """The daily run treats a task left open when the work was marked complete as history (see
    ``overview._standing``). The vendor summary, and so the daily "Vendors with late or blocked
    tasks" line, should not keep counting it as late forever."""
    from decimal import Decimal

    from reno_agents.services.commissions import commission_tasks
    from reno_agents.services.vendor_summary import vendor_summary

    commission_tasks(
        session,
        job.unit.id,
        vendor_id=job.painter.id,
        task_ids=[job.paint.id],
        quote=Decimal("1200"),
        actor_id=job.pm.id,
        today=TODAY,
    )
    job.paint.status = "blocked"
    job.paint.blocked_since = TODAY
    job.unit.stage = "ready_to_lease"
    session.flush()

    row = next(r for r in vendor_summary(session, today=TODAY) if r.vendor_id == job.painter.id)

    assert (row.late_tasks, row.blocked_tasks) == (0, 0)


@pytest.mark.xfail(
    strict=True, reason="QA-B4P3-2, owner's call (TD-045): a link replan re-dates overdue tasks"
)
def test_setting_an_order_does_not_hide_a_vendors_late_task(
    session: Session, job: Job, settings: Settings
) -> None:
    """Adding a link re-dates every unfinished task from today, so a task that was late (planned
    for 7 Dec, today 11 Dec) is "planned" for today or later afterwards and drops out of the
    vendor summary's late count, though nothing was done and its vendor is no less late."""
    from decimal import Decimal

    from reno_agents.services.commissions import commission_tasks
    from reno_agents.services.vendor_summary import vendor_summary

    commission_tasks(
        session,
        job.unit.id,
        vendor_id=job.painter.id,
        task_ids=[job.paint.id],
        quote=Decimal("1200"),
        actor_id=job.pm.id,
        today=TODAY,
    )

    def late() -> int:
        rows = vendor_summary(session, today=TODAY)
        return next(r for r in rows if r.vendor_id == job.painter.id).late_tasks

    assert late() == 1
    add_link(
        session,
        job.unit.id,
        before_task_id=job.trim.id,
        after_task_id=job.floor.id,
        actor_id=job.pm.id,
        today=TODAY,
        settings=settings,
    )
    assert late() == 1
