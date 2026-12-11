"""The overview at the top of a unit page (delivery and oversight §2 and §3)."""

import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from reno_agents.calc.status import Level
from reno_agents.config import Settings
from reno_agents.db.models import (
    Baseline,
    CostEntry,
    PurchaseOrder,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Stage
from reno_agents.services import daily, overview
from reno_agents.services.overview import committed_total, unit_overview, unit_statuses

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
# A Monday. Every date below is worked out from it, with a Monday-to-Friday week.
TODAY = date(2027, 1, 11)
START = date(2027, 1, 4)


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
def pm(session: Session) -> User:
    user = User(email="pm@example.com", display_name="pm", roles=["pm"])
    session.add(user)
    session.flush()
    return user


def _event(s: Session, unit: Unit, event: Event, on: date) -> None:
    s.add(
        StageEvent(
            unit_id=unit.id,
            event=event.value,
            from_stage="draft",
            to_stage="draft",
            at=datetime(on.year, on.month, on.day, 12, tzinfo=UTC),
        )
    )


def _line(s: Session, unit: Unit, total: str = "1000", status: str = "approved") -> ScopeLine:
    line = ScopeLine(
        unit_id=unit.id,
        tier="medium",
        description="Paint the walls",
        qty_unit="each",
        measured_qty=Decimal("1"),
        materials=Decimal(total),
        labor=Decimal("0"),
        total=Decimal(total),
        procurement_needed=False,
        included=True,
        status=status,
    )
    s.add(line)
    s.flush()
    return line


def _task(
    s: Session,
    unit: Unit,
    line: ScopeLine,
    *,
    hours: str = "8",
    status: str = "not_started",
    blocked_since: date | None = None,
    done_on: date | None = None,
) -> Task:
    task = Task(
        unit_id=unit.id,
        scope_line_id=line.id,
        trade="paint",
        hours=Decimal(hours),
        remaining_hours=Decimal("0") if status == "done" else Decimal(hours),
        status=status,
        planned_start=START,
        planned_finish=START,
        blocked_since=blocked_since,
        done_on=done_on,
    )
    s.add(task)
    s.flush()
    return task


def _in_progress(
    s: Session, unit: Unit, pm: User, *, planned_finish: date, approved: str = "1000"
) -> ScopeLine:
    unit.pm_user_id = pm.id
    unit.stage = Stage.IN_PROGRESS.value
    unit.approved_on = START
    s.add(
        Baseline(
            unit_id=unit.id,
            version=1,
            start_on=START,
            planned_finish=planned_finish,
            approved_budget=Decimal(approved),
        )
    )
    line = _line(s, unit)
    _event(s, unit, Event.ASSESSOR_RUN, date(2026, 12, 28))
    _event(s, unit, Event.FIRST_PO_SIGNED, date(2027, 1, 5))
    s.flush()
    return line


def _overview(s: Session, unit: Unit, settings: Settings):
    return unit_overview(s, unit, today=TODAY, settings=settings)


# --- before there is a plan ----------------------------------------------------------------------


def test_draft_unit_overview_is_not_started(
    session: Session, unit: Unit, settings: Settings
) -> None:
    result = _overview(session, unit, settings)

    assert result.timeline.level is Level.NOT_STARTED
    assert result.budget.level is Level.NOT_STARTED
    assert result.unit.level is Level.ON_TRACK
    assert (result.tasks_done, result.tasks_total, result.blocked) == (0, 0, 0)
    assert (result.planned_finish, result.projected_finish) == (None, None)
    assert not result.finish_unavailable
    assert (result.money.approved, result.money.balance, result.money.plan_total) == (
        None,
        None,
        None,
    )
    assert [m.name for m in result.milestones] == [
        "Assessed",
        "Scope approved",
        "Work started",
        "Work complete",
        "Ready to lease",
        "Leased",
        "Move-in",
    ]
    assert [m.name for m in result.milestones if m.is_next] == ["Assessed"]


def test_a_planned_unit_shows_the_plan_total_against_its_budget(
    session: Session, unit: Unit, settings: Settings
) -> None:
    unit.stage = Stage.PLANNED.value
    unit.budget = Decimal("5000")
    _line(session, unit, "1200", status="proposed")
    left_out = _line(session, unit, "900", status="proposed")
    left_out.included = False
    session.flush()

    money = _overview(session, unit, settings).money

    assert (money.budget, money.plan_total, money.approved) == (
        Decimal("5000"),
        Decimal("1200.00"),
        None,
    )


def test_approved_but_not_started_has_an_estimate_and_no_severity(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=START)
    unit.stage = Stage.APPROVED.value
    unit.ready_by = START  # long gone, but the schedule is re-dated when the work starts
    _task(session, unit, line)
    session.flush()

    result = _overview(session, unit, settings)

    assert result.timeline.level is Level.NOT_STARTED
    assert result.projected_finish == TODAY  # one day of work, from today
    assert result.planned_finish == START


# --- in progress ---------------------------------------------------------------------------------


def test_in_progress_unit_9_days_behind_is_late(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY - timedelta(days=9))
    _task(session, unit, line)

    result = _overview(session, unit, settings)

    assert result.timeline.level is Level.LATE
    assert [r.text for r in result.timeline.reasons] == ["9 days behind plan"]
    assert (result.planned_finish, result.projected_finish) == (TODAY - timedelta(days=9), TODAY)


def test_missed_ready_by_and_move_in_show_on_an_in_progress_unit(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY)
    _task(session, unit, line)
    unit.ready_by = TODAY - timedelta(days=2)
    unit.move_in_on = TODAY
    session.flush()

    result = _overview(session, unit, settings)

    assert result.timeline.level is Level.LATE
    assert [(r.text, r.screen_only) for r in result.timeline.reasons] == [
        ("2 days past the ready-to-lease date", True),
        ("Handover after move-in", True),
    ]


def test_all_tasks_done_but_not_marked_complete_still_shows_missed_dates(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    """The finish is the last day a task was done, which may be past; the unit still can't reach
    leasing before today, so a ready-to-lease or move-in date since then has been missed."""
    last_done = TODAY - timedelta(days=6)
    line = _in_progress(session, unit, pm, planned_finish=last_done)
    _task(session, unit, line, status="done", done_on=last_done)
    unit.ready_by = TODAY - timedelta(days=4)
    unit.move_in_on = TODAY - timedelta(days=1)
    session.flush()

    result = _overview(session, unit, settings)

    assert result.timeline.level is Level.LATE
    assert [r.text for r in result.timeline.reasons] == [
        "4 days past the ready-to-lease date",
        "Handover after move-in",
    ]
    # Slip still counts from that finish, as the daily run does.
    assert result.projected_finish == last_done


def test_blocked_task_counts_and_severity(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY + timedelta(days=30))
    _task(session, unit, line, status="done", done_on=START)
    _task(session, unit, line, status="blocked", blocked_since=TODAY - timedelta(days=1))
    _task(session, unit, line)

    result = _overview(session, unit, settings)

    assert (result.tasks_done, result.tasks_total, result.blocked) == (1, 3, 1)
    assert result.unit.level is Level.AT_RISK


def test_unschedulable_unit_shows_finish_unavailable_not_error(
    session: Session,
    unit: Unit,
    pm: User,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY - timedelta(days=30))
    _task(session, unit, line, status="blocked", blocked_since=TODAY - timedelta(days=5))
    unit.ready_by = TODAY - timedelta(days=30)
    session.flush()

    def broken(*args: object, **kwargs: object) -> None:
        raise ValueError("no working days")

    monkeypatch.setattr(overview, "projected_finish", broken)

    result = _overview(session, unit, settings)

    assert result.finish_unavailable
    assert result.projected_finish is None
    assert result.timeline.level is Level.NOT_STARTED
    assert result.unit.level is Level.LATE  # the other two are still worked out
    assert result.budget.level is Level.ON_TRACK


def test_overview_and_daily_run_agree(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(
        session, unit, pm, planned_finish=TODAY - timedelta(days=20), approved="500"
    )
    _task(session, unit, line, status="blocked", blocked_since=TODAY - timedelta(days=6))

    result = _overview(session, unit, settings)
    day = daily._evaluate(session, unit, today=TODAY, settings=settings)

    late = {
        name
        for name, status in (
            ("slip", result.timeline),
            ("overspend", result.budget),
            ("blocked", result.unit),
        )
        if status.level is Level.LATE
    }
    assert late == set(day.reasons) == {"slip", "overspend", "blocked"}


# --- money ---------------------------------------------------------------------------------------


def test_committed_counts_issued_pos_but_not_drafts(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    _in_progress(session, unit, pm, planned_finish=TODAY)
    for supplier, status, total in (
        ("Acme Supply", "issued", "300.10"),
        ("Northfield", "issued", "200.05"),
        ("Draft Co", "draft", "999"),
    ):
        session.add(
            PurchaseOrder(unit_id=unit.id, supplier=supplier, status=status, total=Decimal(total))
        )
    session.flush()

    assert committed_total(session, unit.id) == Decimal("500.15")
    money = _overview(session, unit, settings).money
    assert money.committed == Decimal("500.15")
    assert money.committed_label == "Committed"


def test_invoiced_balance_and_over_budget(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=TODAY)
    session.add(CostEntry(scope_line_id=line.id, kind="materials", amount=Decimal("1150")))
    session.flush()

    result = _overview(session, unit, settings)

    money = result.money
    assert (money.approved, money.invoiced, money.balance, money.projected) == (
        Decimal("1000.00"),
        Decimal("1150.00"),
        Decimal("-150.00"),
        Decimal("1150.00"),
    )
    assert result.budget.level is Level.LATE  # 15% over, past the 10% alert


# --- after the work is complete ------------------------------------------------------------------


def test_complete_unit_slip_is_fixed_at_actual_finish(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=date(2027, 1, 6))
    _task(session, unit, line, status="done", done_on=date(2027, 1, 8))
    unit.stage = Stage.QA_REVIEW.value
    unit.completed_on = date(2027, 1, 9)
    unit.ready_by = date(2027, 1, 10)  # yesterday: QA has not passed, so handover is today
    session.flush()

    result = _overview(session, unit, settings)

    assert result.projected_finish == date(2027, 1, 9)
    assert [r.text for r in result.timeline.reasons] == [
        "3 days behind plan",
        "1 day past the ready-to-lease date",
    ]
    assert result.timeline.level is Level.LATE


def test_ready_unit_is_judged_on_slip_only(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    _in_progress(session, unit, pm, planned_finish=date(2027, 1, 8))
    unit.stage = Stage.READY_TO_LEASE.value
    unit.completed_on = date(2027, 1, 8)
    unit.ready_by = date(2027, 1, 2)
    unit.move_in_on = date(2027, 1, 3)
    session.flush()

    assert _overview(session, unit, settings).timeline.level is Level.ON_TRACK


# --- milestones ----------------------------------------------------------------------------------


def test_milestones_dates_and_next(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    line = _in_progress(session, unit, pm, planned_finish=date(2027, 1, 17))
    _task(session, unit, line)
    unit.ready_by = date(2027, 1, 23)
    unit.move_in_on = date(2027, 2, 1)
    session.flush()

    result = _overview(session, unit, settings)

    assert [(m.name, m.planned, m.actual) for m in result.milestones] == [
        ("Assessed", None, date(2026, 12, 28)),
        ("Scope approved", None, START),
        ("Work started", START, date(2027, 1, 5)),
        ("Work complete", date(2027, 1, 17), None),
        ("Ready to lease", date(2027, 1, 23), None),
        ("Leased", None, None),
        ("Move-in", date(2027, 2, 1), None),
    ]
    assert [m.name for m in result.milestones if m.is_next] == ["Work complete"]
    assert (result.ready_by, result.move_in_on, result.leased_on) == (
        date(2027, 1, 23),
        date(2027, 2, 1),
        None,
    )


def test_a_leased_unit_has_every_milestone_but_move_in(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    _in_progress(session, unit, pm, planned_finish=date(2027, 1, 8))
    unit.stage = Stage.READY_TO_LEASE.value
    unit.completed_on = date(2027, 1, 8)
    unit.leased_on = date(2027, 1, 11)
    _event(session, unit, Event.QA_PASSED, date(2027, 1, 9))
    session.flush()

    result = _overview(session, unit, settings)

    actual = {m.name: m.actual for m in result.milestones}
    assert actual["Work complete"] == date(2027, 1, 8)
    assert actual["Ready to lease"] == date(2027, 1, 9)
    assert actual["Leased"] == date(2027, 1, 11)
    assert [m.name for m in result.milestones if m.is_next] == ["Move-in"]


def test_statuses_alone_match_the_overview_and_ask_less(
    session: Session, unit: Unit, pm: User, settings: Settings
) -> None:
    """The dashboard shows only the three statuses, one unit per row."""
    line = _in_progress(session, unit, pm, planned_finish=TODAY - timedelta(days=9), approved="1")
    _task(session, unit, line, status="blocked", blocked_since=TODAY - timedelta(days=5))
    asked: list[object] = []
    event.listen(session, "do_orm_execute", asked.append)

    statuses = unit_statuses(session, unit, today=TODAY, settings=settings)
    alone = len(asked)
    full = _overview(session, unit, settings)

    assert statuses == (full.unit, full.timeline, full.budget)
    assert alone < len(asked) - alone
