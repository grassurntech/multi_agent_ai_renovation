"""Functional QA, user testing batch 4 PR 2: money through sequences of commission, revise,
cancel, approve, invoice and QA fail/rework (delivery and oversight §6-§7).

Tests marked ``BUG`` pin a defect found by QA: they fail on commit 6375466 and should pass once
it is fixed. The rest pass and guard behaviour that is correct today. Every name is made up.
"""

import os
from datetime import timedelta
from pathlib import Path

import pytest
from commission_support import TODAY, D, Job, approval_of, baselines, make_job, user
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Commission, Media, QaReport, Task, Unit, Vendor
from reno_agents.domain.enums import Stage
from reno_agents.reference import load_reference
from reno_agents.services.commissions import (
    TaskTaken,
    cancel_commission,
    commission_tasks,
    decide_commission,
    revise_commission,
)
from reno_agents.services.coordination import (
    mark_work_complete,
    record_commission_invoice,
    record_invoice,
    set_task_status,
)
from reno_agents.services.daily import unit_spend
from reno_agents.services.overview import committed_total, unit_overview
from reno_agents.services.qa_review import decide_qa
from reno_agents.services.vendors import set_vendor_active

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


# --- helpers -------------------------------------------------------------------------------------


def _quote(s: Session, job: Job, tasks: list[Task], quote: str, vendor: Vendor | None = None):
    return commission_tasks(
        s,
        job.unit.id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _revise(s: Session, job: Job, commission: Commission, tasks: list[Task], quote: str):
    return revise_commission(
        s,
        commission.id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _approve(s: Session, job: Job, commission: Commission, approve: bool = True):
    assert commission.approval_id is not None, "expected a quote waiting for the asset manager"
    return decide_commission(
        s, commission.approval_id, approver_id=job.am.id, approve=approve, note=None, today=TODAY
    )


def _budget(s: Session, job: Job) -> D:
    return baselines(s, job.unit)[-1].approved_budget


def _finish_and_fail_qa(s: Session, job: Job, settings: Settings, failed_line: str) -> Task:
    """Every task done, work marked complete, QA fails ``failed_line``. Returns the rework task."""
    for task in s.scalars(select(Task).where(Task.unit_id == job.unit.id, Task.status != "done")):
        set_task_status(s, task.id, "done", actor_id=job.pm.id, today=TODAY)
    s.add(
        Media(
            unit_id=job.unit.id,
            phase="after",
            room="Kitchen",
            kind="photo",
            mime="image/jpeg",
            storage_key="k",
            sha256="0" * 64,
            bytes=1,
        )
    )
    s.flush()
    mark_work_complete(s, job.unit.id, pm_id=job.pm.id, today=TODAY)
    job.unit.stage = Stage.QA_REVIEW.value
    reviewer = user(s, "qa@example.com", ["qa_reviewer"])
    job.unit.qa_user_id = reviewer.id
    report = QaReport(
        unit_id=job.unit.id,
        result="fail",
        scope_pct=D("0"),
        photo_pct=D("0"),
        budget_pct=D("0"),
        timeline_pct=D("0"),
        not_verifiable=0,
        photos_not_verifiable=0,
        budget_spent=D("0"),
        budget_approved=_budget(s, job),
        planned_finish=TODAY + timedelta(days=7),
        actual_finish=TODAY,
        line_verdicts=[{"line_id": failed_line, "verdict": "partial"}],
        photo_results=[],
        summary="redo",
        model="fake-model",
        decision="pending",
    )
    s.add(report)
    s.flush()
    stage = decide_qa(
        s,
        job.unit.id,
        report_id=report.id,
        reviewer_id=reviewer.id,
        passed=False,
        note="not finished",
        today=TODAY,
        settings=settings,
        ref=load_reference(settings),
    )
    assert stage is Stage.IN_PROGRESS
    return s.scalars(select(Task).where(Task.unit_id == job.unit.id, Task.rework.is_(True))).one()


# --- BUG: paid rework committed without the asset manager ---------------------------------------


def test_BUG_paid_rework_added_to_an_under_plan_commission_needs_the_asset_manager(
    session: Session, job: Job, settings: Settings
) -> None:
    """Spec §6: rework wasn't in the plan; "any paid rework goes to the asset manager".

    Painter commits paint (plan 1200) at 800. QA fails it. Adding the rework task to the same
    commission and raising the price by 400 is committed with no approval.
    """
    first = _quote(session, job, [job.paint], "800")
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")

    new = _revise(session, job, first, [job.paint, rework], "1200")

    assert new.status == "pending", "400 of paid rework was committed without the asset manager"


def test_a_new_commission_for_paid_rework_needs_the_asset_manager(
    session: Session, job: Job, settings: Settings
) -> None:
    _quote(session, job, [job.paint], "800")
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")

    assert _quote(session, job, [rework], "400").status == "pending"


# --- BUG: commissioning rework makes projected spend forget the original work --------------------


def test_BUG_a_rework_commission_does_not_lower_projected_spend(
    session: Session, job: Job, settings: Settings
) -> None:
    """Paint was done in-house (no commission) and QA failed it. Giving the *rework* to a vendor
    must not remove the line's planned labor (1200) from projected spend."""
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    before = unit_spend(session, job.unit.id)[1]

    _quote(session, job, [rework], "0")  # a free fix commits at once
    after = unit_spend(session, job.unit.id)[1]

    assert after >= before, f"projected spend fell from {before} to {after} by adding work"


def test_BUG_paid_rework_adds_to_projected_spend_after_in_house_labor_was_invoiced(
    session: Session, job: Job, settings: Settings
) -> None:
    """Paint line: 300 materials + 1200 labor, all invoiced (not through a commission). QA fails
    it and the asset manager approves 500 of vendor rework. The unit is now expected to cost
    500 more."""
    for kind, amount in (("materials", "300"), ("labor", "1200")):
        record_invoice(
            session,
            invoice_ref="INV-HOUSE",
            total=D(amount),
            split={"line-a-paint": D(amount)},
            kind=kind,
            actor_id=job.pm.id,
        )
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    before = unit_spend(session, job.unit.id)[1]
    given = _quote(session, job, [rework], "500")
    _approve(session, job, given)

    after = unit_spend(session, job.unit.id)[1]

    assert after == before + D("500"), (before, after)


def test_rework_by_the_same_vendor_adds_to_projected_spend(
    session: Session, job: Job, settings: Settings
) -> None:
    _quote(session, job, [job.paint], "1200")
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    before = unit_spend(session, job.unit.id)[1]
    _approve(session, job, _quote(session, job, [rework], "500"))

    assert unit_spend(session, job.unit.id)[1] == before + D("500")


# --- BUG: the same overage raises the approved budget more than once -----------------------------


def test_BUG_cancel_and_requote_does_not_raise_the_budget_twice(session: Session, job: Job) -> None:
    """One job, 300 over plan, one vendor on it at the end: the budget should be up 300, not
    600. The inflated budget hides a real 300 overspend from the overview and the daily email."""
    first = _quote(session, job, [job.paint], "1500")
    _approve(session, job, first)
    assert _budget(session, job) == D("4700")

    cancel_commission(session, first.id, actor_id=job.pm.id)
    again = _quote(session, job, [job.paint], "1500", job.floorer)
    if again.status == "pending":
        _approve(session, job, again)

    assert committed_total(session, job.unit.id) == D("1500")
    assert _budget(session, job) == D("4700")


def test_BUG_revising_down_then_back_up_does_not_raise_the_budget_twice(
    session: Session, job: Job
) -> None:
    first = _quote(session, job, [job.paint], "1500")
    _approve(session, job, first)
    down = _revise(session, job, first, [job.paint], "1200")
    assert down.status == "committed"
    up = _revise(session, job, down, [job.paint], "1500")
    if up.status == "pending":
        _approve(session, job, up)

    assert committed_total(session, job.unit.id) == D("1500")
    assert _budget(session, job) == D("4700")


def test_BUG_a_cancelled_overage_no_longer_hides_overspend(session: Session, job: Job) -> None:
    """After the over-plan commission is cancelled with nothing invoiced, nobody is owed the
    extra 3000, yet it stays in the approved budget."""
    first = _quote(session, job, [job.paint], "4200")
    _approve(session, job, first)
    cancel_commission(session, first.id, actor_id=job.pm.id)

    assert committed_total(session, job.unit.id) == D("0")
    assert _budget(session, job) == D("4400")


# --- BUG: a deactivated vendor receives new work -------------------------------------------------


def test_BUG_a_pending_quote_cannot_be_approved_for_a_deactivated_vendor(
    session: Session, job: Job
) -> None:
    """Spec §5: a deactivated vendor "can't receive new work"."""
    pending = _quote(session, job, [job.paint], "1500")
    admin = user(session, "admin@example.com", ["admin"])
    set_vendor_active(session, job.painter.id, False, actor_id=admin.id)

    with pytest.raises(ValueError):
        _approve(session, job, pending)


def test_a_pending_quote_of_a_deactivated_vendor_can_still_be_rejected(
    session: Session, job: Job
) -> None:
    pending = _quote(session, job, [job.paint], "1500")
    admin = user(session, "admin@example.com", ["admin"])
    set_vendor_active(session, job.painter.id, False, actor_id=admin.id)

    _approve(session, job, pending, approve=False)

    assert pending.status == "rejected"
    assert _budget(session, job) == D("4400")


# --- correct today: the anti-goal through sequences ---------------------------------------------


def test_withdrawing_by_revision_leaves_the_old_approval_undecidable(
    session: Session, job: Job
) -> None:
    first = _quote(session, job, [job.paint], "1500")
    second = _revise(session, job, first, [job.paint], "1600")

    assert approval_of(session, first.approval_id).decision == "withdrawn"
    with pytest.raises(ValueError, match="already withdrawn"):
        _approve(session, job, first)
    assert second.status == "pending"
    assert committed_total(session, job.unit.id) == D("0")
    assert _budget(session, job) == D("4400")


def test_cancelling_a_committed_quote_withdraws_the_waiting_change(
    session: Session, job: Job
) -> None:
    first = _quote(session, job, [job.paint], "1200")
    change = _revise(session, job, first, [job.paint], "1600")

    cancel_commission(session, first.id, actor_id=job.pm.id)

    with pytest.raises(ValueError, match="already withdrawn"):
        _approve(session, job, change)
    assert committed_total(session, job.unit.id) == D("0")
    assert _budget(session, job) == D("4400")


def test_swapping_a_cheap_task_for_a_dear_one_is_held_to_the_new_plan(
    session: Session, job: Job
) -> None:
    first = _quote(session, job, [job.paint], "1200")
    swapped = _revise(session, job, first, [job.trim], "1200")  # trim plan is 800

    assert swapped.status == "pending"
    assert first.status == "committed"


def test_a_task_held_by_a_waiting_change_cannot_be_given_away(session: Session, job: Job) -> None:
    first = _quote(session, job, [job.paint], "1200")
    _revise(session, job, first, [job.paint, job.trim], "2500")

    with pytest.raises(TaskTaken):
        _quote(session, job, [job.trim], "800", job.floorer)


def test_money_already_invoiced_is_not_available_to_the_next_vendor(
    session: Session, job: Job
) -> None:
    first = _quote(session, job, [job.paint], "1200")
    record_commission_invoice(
        session, first.id, invoice_ref="A-1", total=D("1200"), actor_id=job.pm.id
    )
    cancel_commission(session, first.id, actor_id=job.pm.id)

    second = _quote(session, job, [job.paint], "0.01", job.floorer)

    assert second.status == "pending"
    assert committed_total(session, job.unit.id) == D("1200")


def test_figures_after_a_full_sequence(session: Session, job: Job, settings: Settings) -> None:
    """commission, invoice, over-plan revision, approval, second invoice, cancel."""
    first = _quote(session, job, [job.paint, job.trim], "2000")
    record_commission_invoice(
        session, first.id, invoice_ref="A-1", total=D("500"), actor_id=job.pm.id
    )
    second = _revise(session, job, first, [job.paint, job.trim], "2300")
    assert second.status == "pending"
    _approve(session, job, second)
    record_commission_invoice(
        session, second.id, invoice_ref="A-2", total=D("2000"), actor_id=job.pm.id
    )
    money = unit_overview(session, job.unit, today=TODAY, settings=settings).money
    assert (money.approved, money.committed, money.invoiced, money.projected, money.over_quote) == (
        D("4700"),
        D("2300"),
        D("2500"),
        D("4900"),  # 4400 plan - 2000 vendor labor + 2500 invoiced
        D("200"),
    )

    cancel_commission(session, second.id, actor_id=job.pm.id)
    money = unit_overview(session, job.unit, today=TODAY, settings=settings).money
    assert (money.committed, money.invoiced) == (D("2500"), D("2500"))


# --- BUG: invoiced money moves off a line's plan, which a second vendor can then take -----------


def test_BUG_moving_a_commission_to_rework_does_not_free_the_invoiced_plan_again(
    session: Session, job: Job, settings: Settings
) -> None:
    """Painter commits paint at 1200 and invoices all of it. After a QA fail the PM moves that
    commission onto the (free) rework task and reopens the original task. The invoiced 1200 moves
    with the commission, so the line's plan looks untouched and a second vendor is committed for
    another 1200 with no asset manager: 2400 of vendor money on a 1200 line."""
    first = _quote(session, job, [job.paint], "1200")
    record_commission_invoice(
        session, first.id, invoice_ref="A-1", total=D("1200"), actor_id=job.pm.id
    )
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    _revise(session, job, first, [rework], "0")
    set_task_status(session, job.paint.id, "in_progress", actor_id=job.pm.id, today=TODAY)

    second = _quote(session, job, [job.paint], "1200", job.floorer)

    assert second.status == "pending", (
        f"committed {second.quote} against plan {second.plan_cost} after 1200 was invoiced"
    )
