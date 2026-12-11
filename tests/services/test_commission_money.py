"""Vendor invoices, and quotes in committed and projected spend (delivery and oversight §7)."""

import os
from pathlib import Path

import pytest
from commission_support import TODAY, D, Job, make_job, user
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Commission, CostEntry, PurchaseOrder, Task, Unit
from reno_agents.domain.enums import Stage
from reno_agents.services import daily
from reno_agents.services.commissions import (
    cancel_commission,
    commission_tasks,
    decide_commission,
    revise_commission,
)
from reno_agents.services.coordination import over_quote, record_commission_invoice, record_invoice
from reno_agents.services.daily import unit_spend
from reno_agents.services.overview import committed_total, unit_overview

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


def _give(s: Session, job: Job, tasks: list[Task], quote: str, vendor=None) -> Commission:
    """Give the work, approving it if it is over plan."""
    given = commission_tasks(
        s,
        job.unit.id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )
    if given.approval_id is not None:
        decide_commission(
            s, given.approval_id, approver_id=job.am.id, approve=True, note=None, today=TODAY
        )
    return given


def _invoice(s: Session, job: Job, commission: Commission, total: str, ref: str = "INV-1"):
    return record_commission_invoice(
        s, commission.id, invoice_ref=ref, total=D(total), actor_id=job.pm.id
    )


def _projected(s: Session, job: Job) -> D:
    return unit_spend(s, job.unit.id)[1]


# --- recording -----------------------------------------------------------------------------------


def test_invoice_split_by_share_and_kind(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.floor], "3200")

    entries = _invoice(session, job, given, "1600")

    assert sorted((e.scope_line_id, e.kind, e.amount) for e in entries) == [
        ("line-a-paint", "labor", D("600.00")),
        ("line-c-floor", "materials", D("1000.00")),
    ]
    assert {(e.commission_id, e.invoice_ref, e.entered_by) for e in entries} == {
        (given.id, "INV-1", job.pm.id)
    }


def test_the_odd_cent_goes_to_the_last_line_and_empty_shares_are_not_stored(
    session: Session, job: Job
) -> None:
    given = _give(session, job, [job.paint, job.trim, job.floor], "4000")

    entries = _invoice(session, job, given, "0.01")

    assert [(e.scope_line_id, e.amount) for e in entries] == [("line-c-floor", D("0.01"))]


@pytest.mark.parametrize("total", ["0", "-5", "0.001", "NaN"])
def test_a_bad_invoice_total_is_refused(session: Session, job: Job, total: str) -> None:
    given = _give(session, job, [job.paint], "1200")

    with pytest.raises(ValueError):
        _invoice(session, job, given, total)

    assert list(session.scalars(select(CostEntry))) == []


def test_an_invoice_needs_a_reference(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")

    with pytest.raises(ValueError, match="reference"):
        _invoice(session, job, given, "10", ref="   ")


def test_the_same_reference_twice_is_refused(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    _invoice(session, job, given, "10")

    with pytest.raises(ValueError, match="already recorded"):
        _invoice(session, job, given, "20")

    assert len(list(session.scalars(select(CostEntry)))) == 1


def test_a_reference_used_for_one_kind_blocks_the_whole_invoice(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.floor], "3200")
    record_invoice(
        session, invoice_ref="INV-1", total=D("5"), split={"line-b-trim": D("5")},
        kind="materials", actor_id=job.pm.id,
    )  # fmt: skip

    with pytest.raises(ValueError, match="already recorded for materials"):
        _invoice(session, job, given, "1600")

    assert len(list(session.scalars(select(CostEntry)))) == 1  # not even the labor half


@pytest.mark.parametrize("stage", [Stage.APPROVED, Stage.QA_REVIEW, Stage.READY_TO_LEASE])
def test_invoices_only_while_in_progress_or_complete(
    session: Session, job: Job, stage: Stage
) -> None:
    given = _give(session, job, [job.paint], "1200")
    job.unit.stage = stage.value
    session.flush()

    with pytest.raises(ValueError):
        _invoice(session, job, given, "10")


def test_a_complete_unit_can_still_be_invoiced(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    job.unit.stage = Stage.COMPLETE.value
    session.flush()

    assert len(_invoice(session, job, given, "1200")) == 1


def test_only_the_units_pm_records_a_vendor_invoice(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    other = user(session, "other.pm@example.com", ["pm"])

    with pytest.raises(PermissionError):
        record_commission_invoice(
            session, given.id, invoice_ref="INV-1", total=D("10"), actor_id=other.id
        )


def test_a_waiting_or_replaced_quote_cannot_be_invoiced(session: Session, job: Job) -> None:
    waiting = commission_tasks(
        session, job.unit.id, vendor_id=job.painter.id, task_ids=[job.trim.id],
        quote=D("900"), actor_id=job.pm.id, today=TODAY,
    )  # fmt: skip
    old = _give(session, job, [job.paint], "1200")
    revise_commission(
        session, old.id, task_ids=[job.paint.id], quote=D("1100"), actor_id=job.pm.id,
        today=TODAY,
    )  # fmt: skip

    for commission in (waiting, old):
        with pytest.raises(ValueError, match="can't be invoiced"):
            _invoice(session, job, commission, "10")


def test_a_cancelled_job_takes_a_late_invoice_only_if_it_had_one(
    session: Session, job: Job
) -> None:
    had_one = _give(session, job, [job.paint], "1200")
    _invoice(session, job, had_one, "500")
    cancel_commission(session, had_one.id, actor_id=job.pm.id)
    never = _give(session, job, [job.trim], "800")
    cancel_commission(session, never.id, actor_id=job.pm.id)

    [late] = _invoice(session, job, had_one, "50", ref="INV-2")

    assert (late.commission_id, late.amount) == (had_one.id, D("50.00"))
    with pytest.raises(ValueError, match="can't be invoiced"):
        _invoice(session, job, never, "10", ref="INV-3")


def test_unknown_commission_is_lookup_error(session: Session, job: Job) -> None:
    with pytest.raises(LookupError):
        record_commission_invoice(
            session, "no-such", invoice_ref="INV-1", total=D("1"), actor_id=job.pm.id
        )


def test_over_quote_flag(session: Session, job: Job, settings: Settings) -> None:
    given = _give(session, job, [job.paint], "1200")
    _invoice(session, job, given, "1200")
    assert over_quote(session, given) is None
    assert unit_overview(session, job.unit, today=TODAY, settings=settings).money.over_quote is None

    _invoice(session, job, given, "100.50", ref="INV-2")

    assert over_quote(session, given) == D("100.50")
    money = unit_overview(session, job.unit, today=TODAY, settings=settings).money
    assert money.over_quote == D("100.50")


# --- projected spend -----------------------------------------------------------------------------


def test_projected_uses_quote_share_not_plan(session: Session, job: Job) -> None:
    assert _projected(session, job) == D("4400.00")

    _give(session, job, [job.paint], "1500")  # plan labor 1200

    assert _projected(session, job) == D("4700.00")


def test_a_cheaper_quote_lowers_the_projection(session: Session, job: Job) -> None:
    _give(session, job, [job.floor], "1500")  # supply and install, plan 2000

    assert _projected(session, job) == D("3900.00")


def test_a_waiting_quote_does_not_move_the_projection(session: Session, job: Job) -> None:
    commission_tasks(
        session, job.unit.id, vendor_id=job.painter.id, task_ids=[job.paint.id],
        quote=D("9000"), actor_id=job.pm.id, today=TODAY,
    )  # fmt: skip

    assert _projected(session, job) == D("4400.00")


def test_invoices_above_the_share_are_what_is_projected(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    _invoice(session, job, given, "1900")  # 700 more than the quote for the labor

    assert _projected(session, job) == D("5100.00")  # the line's 300 of materials plus 1900


def test_money_spent_with_a_cancelled_vendor_is_added_to_the_new_one(
    session: Session, job: Job
) -> None:
    first = _give(session, job, [job.paint], "1200")
    _invoice(session, job, first, "500")
    cancel_commission(session, first.id, actor_id=job.pm.id)
    # 500 spent and 700 of the plan left.
    assert _projected(session, job) == D("4400.00")

    _give(session, job, [job.paint], "900", vendor=job.floorer)  # 200 over what was left

    assert _projected(session, job) == D("4600.00")


def test_a_done_line_projects_what_it_cost(session: Session, job: Job) -> None:
    given = _give(session, job, [job.floor], "2000")
    _invoice(session, job, given, "1750")
    line_total_before = _projected(session, job)
    assert line_total_before == D("4400.00")
    job.floor.status = "done"
    session.flush()
    from reno_agents.db.models import ScopeLine

    session.get_one(ScopeLine, "line-c-floor").status = "done"
    session.flush()

    assert _projected(session, job) == D("4150.00")


# --- committed, and the daily run ----------------------------------------------------------------


def test_committed_is_pos_plus_commissions(session: Session, job: Job, settings: Settings) -> None:
    session.add(
        PurchaseOrder(unit_id=job.unit.id, supplier="Acme", status="issued", total=D("300"))
    )
    _give(session, job, [job.paint], "1200")
    session.flush()

    assert committed_total(session, job.unit.id) == D("1500.00")
    money = unit_overview(session, job.unit, today=TODAY, settings=settings).money
    assert (money.committed, money.committed_label) == (D("1500.00"), "Committed")


def test_daily_overspend_uses_new_projection(
    session: Session, job: Job, settings: Settings
) -> None:
    given = _give(session, job, [job.paint], "1200")
    assert (
        "overspend"
        not in daily._evaluate(session, job.unit, today=TODAY, settings=settings).reasons
    )

    _invoice(session, job, given, "2000")  # 800 over plan on a budget of 4400

    day = daily._evaluate(session, job.unit, today=TODAY, settings=settings)
    assert "overspend" in day.reasons
    assert day.projected == D("5200.00")


def test_an_approved_overage_is_not_overspend(
    session: Session, job: Job, settings: Settings
) -> None:
    _give(session, job, [job.paint], "2200")  # 1000 over, approved

    day = daily._evaluate(session, job.unit, today=TODAY, settings=settings)

    assert (day.projected, day.approved) == (D("5400.00"), D("5400.00"))
    assert "overspend" not in day.reasons


# --- rework is on top of the plan ----------------------------------------------------------------


def _rework(s: Session, job: Job, original: Task) -> Task:
    """The task a failed QA adds on a line whose first task had no vendor."""
    original.status = "done"
    task = Task(
        unit_id=job.unit.id,
        scope_line_id=original.scope_line_id,
        trade=original.trade,
        hours=D("2"),
        remaining_hours=D("2"),
        status="not_started",
        planned_start=TODAY,
        planned_finish=TODAY,
        rework=True,
    )
    s.add(task)
    s.flush()
    return task


@pytest.mark.parametrize("original", ["paint", "floor"])  # install only, supply and install
def test_a_free_rework_keeps_the_lines_plan_in_the_projection(
    session: Session, job: Job, original: str
) -> None:
    task = _rework(session, job, getattr(job, original))

    _give(session, job, [task], "0")

    assert _projected(session, job) == D("4400.00")


@pytest.mark.parametrize("original", ["paint", "floor"])
def test_a_paid_rework_is_added_to_the_plan(
    session: Session, job: Job, original: str, settings: Settings
) -> None:
    task = _rework(session, job, getattr(job, original))

    given = _give(session, job, [task], "300")

    assert _projected(session, job) == D("4700.00")
    day = daily._evaluate(session, job.unit, today=TODAY, settings=settings)
    assert (day.projected, day.approved) == (D("4700.00"), D("4700.00"))
    _invoice(session, job, given, "350")
    assert _projected(session, job) == D("4750.00")


def test_rework_by_the_same_vendor_is_on_top_of_its_quote(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "1200")
    task = _rework(session, job, job.paint)

    _give(session, job, [task], "100")

    assert _projected(session, job) == D("4500.00")
