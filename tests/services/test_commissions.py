"""Commissions: a vendor, some tasks and a quote (delivery and oversight §6)."""

import pytest
from commission_support import (
    FINISH,
    START,
    TODAY,
    D,
    Job,
    approval_of,
    baselines,
    invoice_row,
    line_and_task,
    log,
    make_job,
    user,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.costing import MAX_ESTIMATE
from reno_agents.db.models import Commission, CommissionTask, CostEntry, Task, Unit
from reno_agents.domain.enums import Stage
from reno_agents.services.commissions import (
    MAX_TASKS_PER_COMMISSION,
    TaskTaken,
    budget_change,
    cancel_commission,
    commission_tasks,
    commissioned_total,
    decide_commission,
    line_shares,
    open_commission,
    plan_cost,
    revise_commission,
    task_plan_cost,
)
from reno_agents.services.coordination import _rebaseline_to_live_total, mark_work_complete
from reno_agents.services.qa_review import acted_as_pm
from reno_agents.services.vendors import set_vendor_active


@pytest.fixture
def job(session: Session, unit: Unit) -> Job:
    return make_job(session, unit)


def _give(s: Session, job: Job, tasks: list[Task], quote: str, vendor=None) -> Commission:
    return commission_tasks(
        s,
        job.unit.id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _revise(
    s: Session, job: Job, commission: Commission, tasks: list[Task], quote: str
) -> Commission:
    return revise_commission(
        s,
        commission.id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _decide(s: Session, job: Job, commission: Commission, approve: bool = True):
    assert commission.approval_id is not None
    return decide_commission(
        s, commission.approval_id, approver_id=job.am.id, approve=approve, note=None, today=TODAY
    )


def _tasks_of(s: Session, commission: Commission) -> set[str]:
    return set(
        s.scalars(
            select(CommissionTask.task_id).where(CommissionTask.commission_id == commission.id)
        )
    )


# --- plan cost -----------------------------------------------------------------------------------


def test_plan_cost_is_labor_for_install_only_and_the_price_for_supply_and_install(
    session: Session, job: Job
) -> None:
    assert task_plan_cost(session, job.paint) == D("1200.00")
    assert task_plan_cost(session, job.floor) == D("2000.00")
    assert plan_cost(session, [job.paint.id, job.trim.id]) == D("2000.00")


# --- at or over plan -----------------------------------------------------------------------------


def test_quote_at_plan_commits(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.trim], "2000")

    assert (given.status, given.approval_id) == ("committed", None)
    assert (given.quote, given.plan_cost, given.budget_raise) == (D("2000"), D("2000"), D("0"))
    assert _tasks_of(session, given) == {job.paint.id, job.trim.id}
    assert len(baselines(session, job.unit)) == 1
    assert commissioned_total(session, job.unit.id) == D("2000.00")
    [entry] = log(session, "commission_created")
    assert entry.detail["vendor"] == "Bright Paint Co"
    assert entry.detail["new_quote"] == "2000.00"
    assert sorted(entry.detail["task_ids"]) == sorted([job.paint.id, job.trim.id])


def test_quote_over_plan_goes_to_am(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.trim], "2100")

    assert given.status == "pending"
    approval = approval_of(session, given.approval_id)
    assert (approval.kind, approval.decision, approval.requested_by) == (
        "commission",
        "pending",
        job.pm.id,
    )
    assert (approval.total, approval.original_total) == (D("2100.00"), D("2000.00"))
    assert commissioned_total(session, job.unit.id) == D("0.00")  # not committed yet
    assert len(baselines(session, job.unit)) == 1


def test_one_cent_over_plan_goes_to_am(session: Session, job: Job) -> None:
    assert _give(session, job, [job.paint], "1200.01").status == "pending"


def test_am_approval_raises_budget_by_overage(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.trim], "2100")

    baseline = _decide(session, job, given)

    assert baseline is not None
    assert (baseline.version, baseline.approved_budget) == (2, D("4500.00"))
    assert (baseline.start_on, baseline.planned_finish) == (START, FINISH)
    assert (given.status, given.budget_raise, given.decided_by) == (
        "committed",
        D("100.00"),
        job.am.id,
    )
    assert approval_of(session, given.approval_id).decision == "approved"
    assert commissioned_total(session, job.unit.id) == D("2100.00")
    assert len(log(session, "commission_decided")) == 1


def test_a_rejected_quote_changes_nothing_and_frees_the_tasks(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1500")

    assert _decide(session, job, given, approve=False) is None

    assert given.status == "rejected"
    assert len(baselines(session, job.unit)) == 1
    assert open_commission(session, job.paint.id) is None
    assert _give(session, job, [job.paint], "1200").status == "committed"


def test_pm_cannot_decide_own(session: Session, job: Job) -> None:
    job.pm.roles = ["pm", "asset_manager"]
    session.flush()
    given = _give(session, job, [job.paint], "1500")
    assert given.approval_id is not None

    with pytest.raises(PermissionError):
        decide_commission(
            session, given.approval_id, approver_id=job.pm.id, approve=True, note=None,
            today=TODAY,
        )  # fmt: skip

    assert given.status == "pending"


def test_only_an_asset_manager_decides(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1500")
    admin = user(session, "admin@example.com", ["admin", "pm"])
    assert given.approval_id is not None

    with pytest.raises(PermissionError):
        decide_commission(
            session, given.approval_id, approver_id=admin.id, approve=True, note=None,
            today=TODAY,
        )  # fmt: skip


def test_a_decision_is_made_once(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1500")
    _decide(session, job, given)

    with pytest.raises(ValueError, match="already approved"):
        _decide(session, job, given, approve=False)

    assert given.status == "committed"
    assert len(baselines(session, job.unit)) == 2


def test_decide_commission_refuses_another_kind_of_approval(session: Session, job: Job) -> None:
    with pytest.raises(LookupError):
        decide_commission(
            session, "no-such-approval", approver_id=job.am.id, approve=True, note=None,
            today=TODAY,
        )  # fmt: skip


# --- who and what --------------------------------------------------------------------------------


def test_task_in_two_open_commissions_refused(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "1200")

    with pytest.raises(TaskTaken, match="Task already has a vendor"):
        _give(session, job, [job.paint, job.trim], "2000", vendor=job.floorer)

    assert open_commission(session, job.trim.id) is None
    assert len(list(session.scalars(select(Commission)))) == 1


def test_a_task_waiting_for_approval_is_taken_too(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "1500")

    with pytest.raises(TaskTaken):
        _give(session, job, [job.paint], "1200", vendor=job.floorer)


@pytest.mark.parametrize("who", ["am", "other_pm"])
def test_only_the_units_pm_commissions(session: Session, job: Job, who: str) -> None:
    actor = job.am if who == "am" else user(session, "other.pm@example.com", ["pm"])

    with pytest.raises(PermissionError):
        commission_tasks(
            session, job.unit.id, vendor_id=job.painter.id, task_ids=[job.paint.id],
            quote=D("1"), actor_id=actor.id, today=TODAY,
        )  # fmt: skip


@pytest.mark.parametrize("stage", [Stage.PLANNED, Stage.COMPLETE, Stage.QA_REVIEW])
def test_commissions_only_while_approved_or_in_progress(
    session: Session, job: Job, stage: Stage
) -> None:
    job.unit.stage = stage.value
    session.flush()

    with pytest.raises(ValueError, match="approved or in progress"):
        _give(session, job, [job.paint], "1200")


def test_an_approved_unit_can_commission(session: Session, job: Job) -> None:
    job.unit.stage = Stage.APPROVED.value
    session.flush()

    assert _give(session, job, [job.paint], "1200").status == "committed"


def test_another_units_task_is_lookup_error(session: Session, job: Job) -> None:
    other = Unit(code="U-OTHER", label="Other", stage="in_progress", pm_user_id=job.pm.id)
    session.add(other)
    session.flush()
    theirs = line_and_task(session, other, "line-other", labor="10")

    with pytest.raises(LookupError):
        _give(session, job, [job.paint, theirs], "10")


def test_a_done_task_cannot_be_commissioned(session: Session, job: Job) -> None:
    job.paint.status = "done"
    session.flush()

    with pytest.raises(ValueError, match="already done"):
        _give(session, job, [job.paint], "1200")


def test_a_deactivated_vendor_gets_no_new_work(session: Session, job: Job) -> None:
    admin = user(session, "admin@example.com", ["admin"])
    set_vendor_active(session, job.painter.id, False, actor_id=admin.id)

    with pytest.raises(ValueError, match="deactivated"):
        _give(session, job, [job.paint], "1200")


def test_an_unknown_vendor_is_lookup_error(session: Session, job: Job) -> None:
    with pytest.raises(LookupError):
        commission_tasks(
            session, job.unit.id, vendor_id="no-such-vendor", task_ids=[job.paint.id],
            quote=D("1"), actor_id=job.pm.id, today=TODAY,
        )  # fmt: skip


@pytest.mark.parametrize("quote", ["-1", "NaN", "Infinity", str(MAX_ESTIMATE + 1)])
def test_a_bad_quote_is_refused(session: Session, job: Job, quote: str) -> None:
    with pytest.raises(ValueError, match="quote"):
        _give(session, job, [job.paint], quote)


def test_a_commission_needs_tasks_and_not_too_many(session: Session, job: Job) -> None:
    with pytest.raises(ValueError, match="at least one task"):
        _give(session, job, [], "1")
    with pytest.raises(ValueError, match="at most"):
        commission_tasks(
            session, job.unit.id, vendor_id=job.painter.id,
            task_ids=[f"t{i}" for i in range(MAX_TASKS_PER_COMMISSION + 1)],
            quote=D("1"), actor_id=job.pm.id, today=TODAY,
        )  # fmt: skip


def test_a_task_listed_twice_counts_once(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.paint], "1200")

    assert (given.plan_cost, given.status) == (D("1200"), "committed")


# --- rework and cancelled work -------------------------------------------------------------------


def test_rework_task_plan_cost_zero_free_fix_commits_paid_goes_to_am(
    session: Session, job: Job
) -> None:
    job.paint.rework = True
    session.flush()
    assert task_plan_cost(session, job.paint) == D("0")

    paid = _give(session, job, [job.paint], "50")
    assert paid.status == "pending"
    cancel_commission(session, paid.id, actor_id=job.pm.id)

    assert _give(session, job, [job.paint], "0").status == "committed"


def test_cancelled_invoiced_reduces_plan_cost_for_next_vendor(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    invoice_row(session, job.paint, given.id, "500")

    cancel_commission(session, given.id, actor_id=job.pm.id)

    assert given.status == "cancelled"
    assert task_plan_cost(session, job.paint) == D("700.00")
    # What was invoiced stays committed.
    assert commissioned_total(session, job.unit.id) == D("500.00")
    assert _give(session, job, [job.paint], "700", vendor=job.floorer).status == "committed"
    assert commissioned_total(session, job.unit.id) == D("1200.00")


def test_plan_cost_never_goes_below_zero(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    invoice_row(session, job.paint, given.id, "5000")
    cancel_commission(session, given.id, actor_id=job.pm.id)

    assert task_plan_cost(session, job.paint) == D("0")


# --- cancelling ----------------------------------------------------------------------------------


def test_cancelling_a_pending_quote_withdraws_the_approval(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1500")

    cancel_commission(session, given.id, actor_id=job.pm.id)

    assert given.status == "cancelled"
    assert approval_of(session, given.approval_id).decision == "withdrawn"
    assert open_commission(session, job.paint.id) is None
    assert len(log(session, "commission_cancelled")) == 1
    with pytest.raises(ValueError, match="already withdrawn"):
        _decide(session, job, given)


def test_cancelling_twice_is_refused(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1200")
    cancel_commission(session, given.id, actor_id=job.pm.id)

    with pytest.raises(ValueError, match="no longer open"):
        cancel_commission(session, given.id, actor_id=job.pm.id)


def test_cancelling_a_job_also_withdraws_its_waiting_change(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint], "1200")
    change = _revise(session, job, first, [job.paint], "1500")

    cancel_commission(session, first.id, actor_id=job.pm.id)

    assert (first.status, change.status) == ("cancelled", "cancelled")
    assert approval_of(session, change.approval_id).decision == "withdrawn"
    assert open_commission(session, job.paint.id) is None


# --- revising ------------------------------------------------------------------------------------


def test_a_cheaper_quote_replaces_the_old_one_at_once(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint, job.trim], "2000")

    second = _revise(session, job, first, [job.paint, job.trim], "1900")

    assert (first.status, second.status, second.replaces_id) == (
        "superseded",
        "committed",
        first.id,
    )
    assert commissioned_total(session, job.unit.id) == D("1900.00")
    [entry] = log(session, "commission_revised")
    assert (entry.detail["old_quote"], entry.detail["new_quote"]) == ("2000.00", "1900.00")


def test_the_old_version_stays_committed_while_the_new_one_waits(
    session: Session, job: Job
) -> None:
    first = _give(session, job, [job.paint], "1200")

    second = _revise(session, job, first, [job.paint], "1500")

    assert (first.status, second.status) == ("committed", "pending")
    assert open_commission(session, job.paint.id) == first
    assert commissioned_total(session, job.unit.id) == D("1200.00")
    _decide(session, job, second)
    assert (first.status, second.status) == ("superseded", "committed")
    assert baselines(session, job.unit)[-1].approved_budget == D("4700.00")


def test_rejected_keeps_previous_version_committed(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint], "1200")
    second = _revise(session, job, first, [job.paint], "1500")

    _decide(session, job, second, approve=False)

    assert (first.status, second.status) == ("committed", "rejected")
    assert commissioned_total(session, job.unit.id) == D("1200.00")


def test_revision_down_but_still_over_plan_is_committed_without_approval(
    session: Session, job: Job
) -> None:
    first = _give(session, job, [job.paint, job.trim], "2100")
    _decide(session, job, first)

    second = _revise(session, job, first, [job.paint, job.trim], "2050")

    assert (second.status, second.approval_id) == ("committed", None)
    # 50 of the approved 100 is no longer needed.
    assert baselines(session, job.unit)[-1].approved_budget == D("4450.00")


def test_raising_an_approved_quote_only_adds_the_difference(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint, job.trim], "2100")
    _decide(session, job, first)

    second = _revise(session, job, first, [job.paint, job.trim], "2300")
    assert second.status == "pending"
    _decide(session, job, second)

    assert (first.budget_raise, second.budget_raise) == (D("0"), D("300.00"))
    assert baselines(session, job.unit)[-1].approved_budget == D("4700.00")


def test_dropping_a_task_does_not_keep_the_old_price(session: Session, job: Job) -> None:
    """Approved at 2100 for both: the same vendor at 2050 for one of them is far over its
    plan of 1200, and the other task is free to be given to someone at its own plan."""
    first = _give(session, job, [job.paint, job.trim], "2100")
    _decide(session, job, first)

    second = _revise(session, job, first, [job.paint], "2050")

    assert second.status == "pending"
    assert approval_of(session, second.approval_id).original_total == D("1200.00")
    _decide(session, job, second)
    assert second.budget_raise == D("850.00")
    assert open_commission(session, job.trim.id) is None


def test_adding_a_task_at_its_plan_price_needs_no_new_approval(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint], "1500")
    _decide(session, job, first)

    second = _revise(session, job, first, [job.paint, job.trim], "2300")

    assert second.status == "committed"
    third = _revise(session, job, second, [job.paint, job.trim, job.floor], "4301")
    assert third.status == "pending"
    _decide(session, job, third)
    assert third.budget_raise == D("301.00")
    assert baselines(session, job.unit)[-1].approved_budget == D("4701.00")


def test_invoices_follow_the_version_that_replaces_theirs(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint, job.trim], "2000")
    kept = invoice_row(session, job.paint, first.id, "300")
    dropped = invoice_row(session, job.trim, first.id, "100")

    second = _revise(session, job, first, [job.paint], "1200")

    assert (kept.commission_id, dropped.commission_id) == (second.id, first.id)
    # The dropped task's invoice is money already spent on it.
    assert task_plan_cost(session, job.trim) == D("700.00")
    assert commissioned_total(session, job.unit.id) == D("1300.00")


def test_revising_a_waiting_quote_withdraws_it(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint], "1500")

    second = _revise(session, job, first, [job.paint], "1200")

    assert (first.status, second.status, second.replaces_id) == ("cancelled", "committed", None)
    assert approval_of(session, first.approval_id).decision == "withdrawn"


def test_a_job_with_a_change_waiting_cannot_be_changed_again(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint], "1200")
    _revise(session, job, first, [job.paint], "1500")

    with pytest.raises(ValueError, match="waiting for the asset manager"):
        _revise(session, job, first, [job.paint], "1100")


def test_a_done_task_already_in_the_job_stays_in_it(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint, job.trim], "2000")
    job.paint.status = "done"
    session.flush()

    second = _revise(session, job, first, [job.paint, job.trim], "1900")

    assert _tasks_of(session, second) == {job.paint.id, job.trim.id}


def test_a_replaced_version_cannot_be_revised(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint], "1200")
    _revise(session, job, first, [job.paint], "1100")

    with pytest.raises(ValueError, match="no longer open"):
        _revise(session, job, first, [job.paint], "1000")


# --- shares --------------------------------------------------------------------------------------


def test_shares_split_by_plan_cost_with_remainder_last(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint, job.trim, job.floor], "1000.01")

    # Plan 1200 : 800 : 2000 of 4000; the odd cent goes to the last line by id.
    assert line_shares(session, given) == {
        "line-a-paint": D("300.00"),
        "line-b-trim": D("200.00"),
        "line-c-floor": D("500.01"),
    }


def test_shares_are_equal_when_nothing_was_planned(session: Session, job: Job) -> None:
    job.paint.rework = True
    job.trim.rework = True
    job.floor.rework = True
    session.flush()
    given = _give(session, job, [job.paint, job.trim, job.floor], "0")

    assert set(line_shares(session, given).values()) == {D("0.00")}


def test_shares_never_go_negative_on_tiny_quotes(session: Session, job: Job) -> None:
    extra = [line_and_task(session, job.unit, f"line-d{i}", labor="1") for i in range(5)]
    for task in extra:
        task.rework = True
    session.flush()
    given = _give(session, job, extra, "0.03")
    _decide(session, job, given)

    shares = line_shares(session, given)
    assert sum(shares.values()) == D("0.03")
    assert min(shares.values()) >= 0


# --- the rest of the app -------------------------------------------------------------------------


def test_work_complete_blocked_while_quote_pending(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "1500")

    with pytest.raises(ValueError, match="a vendor quote is waiting for the asset manager"):
        mark_work_complete(session, job.unit.id, pm_id=job.pm.id, today=TODAY)

    assert job.unit.stage == Stage.IN_PROGRESS.value


def test_a_later_rebaseline_keeps_what_the_am_approved(session: Session, job: Job) -> None:
    """Linking a procurement line rewrites the budget from the line totals."""
    given = _give(session, job, [job.paint], "1300")
    _decide(session, job, given)

    baseline = _rebaseline_to_live_total(session, job.unit.id)

    assert baseline.approved_budget == D("4500.00")  # lines 4400 + the approved 100


def test_who_commissioned_cannot_review_qa(session: Session, job: Job) -> None:
    job.unit.pm_user_id = None
    session.flush()
    helper = user(session, "helper@example.com", ["pm", "qa_reviewer"])
    job.unit.pm_user_id = helper.id
    session.flush()
    given = commission_tasks(
        session, job.unit.id, vendor_id=job.painter.id, task_ids=[job.paint.id],
        quote=D("1200"), actor_id=helper.id, today=TODAY,
    )  # fmt: skip
    cancel_commission(session, given.id, actor_id=helper.id)
    job.unit.pm_user_id = None
    session.flush()

    assert helper.id in acted_as_pm(session, job.unit.id)


def test_no_cost_entry_is_created_by_commissioning(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "1200")

    assert list(session.scalars(select(CostEntry))) == []


# --- the approved budget follows what is still committed -----------------------------------------


def _budget(s: Session, job: Job) -> D:
    return baselines(s, job.unit)[-1].approved_budget


def test_budget_comes_down_with_the_quote_and_is_not_added_twice(
    session: Session, job: Job
) -> None:
    first = _give(session, job, [job.paint, job.trim], "2100")
    _decide(session, job, first)
    assert _budget(session, job) == D("4500.00")

    second = _revise(session, job, first, [job.paint, job.trim], "2000")
    assert (second.status, _budget(session, job)) == ("committed", D("4400.00"))

    third = _revise(session, job, second, [job.paint, job.trim], "2100")
    _decide(session, job, third)

    assert _budget(session, job) == D("4500.00")  # 100 over plan, not 200


def test_dropping_a_task_and_reassigning_it_does_not_leave_spare_budget(
    session: Session, job: Job
) -> None:
    first = _give(session, job, [job.paint, job.trim], "2100")
    _decide(session, job, first)
    second = _revise(session, job, first, [job.paint], "1300")
    _decide(session, job, second)

    _give(session, job, [job.trim], "800", vendor=job.floorer)

    assert commissioned_total(session, job.unit.id) == D("2100.00")
    assert _budget(session, job) == D("4500.00")


def test_cancelling_takes_the_raise_back_out_of_the_budget(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "6200")
    _decide(session, job, given)
    assert _budget(session, job) == D("9400.00")

    cancel_commission(session, given.id, actor_id=job.pm.id)

    assert (_budget(session, job), given.budget_raise) == (D("4400.00"), D("0"))
    _give(session, job, [job.paint], "1200", vendor=job.floorer)
    assert _budget(session, job) == D("4400.00")
    assert _rebaseline_to_live_total(session, job.unit.id).approved_budget == D("4400.00")


def test_cancelling_keeps_what_was_already_spent_over_plan(session: Session, job: Job) -> None:
    given = _give(session, job, [job.paint], "1500")  # 300 over, approved
    _decide(session, job, given)
    invoice_row(session, job.paint, given.id, "1400")  # 200 of it spent

    cancel_commission(session, given.id, actor_id=job.pm.id)

    assert (_budget(session, job), given.budget_raise) == (D("4600.00"), D("200.00"))


def test_a_cheaper_change_never_raises_the_budget(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint, job.trim], "2000")

    _revise(session, job, first, [job.paint, job.trim], "1500")

    assert _budget(session, job) == D("4400.00")
    assert len(baselines(session, job.unit)) == 1  # nothing to change


def test_budget_change_says_what_approving_would_do(session: Session, job: Job) -> None:
    first = _give(session, job, [job.paint, job.trim], "2100")
    assert budget_change(session, first) == D("100.00")
    _decide(session, job, first)

    second = _revise(session, job, first, [job.paint, job.trim], "2200")

    assert budget_change(session, second) == D("100.00")  # not 200: 100 is already in


def test_a_deactivated_vendors_waiting_quote_can_only_be_sent_back(
    session: Session, job: Job
) -> None:
    given = _give(session, job, [job.paint], "1500")
    admin = user(session, "admin@example.com", ["admin"])
    set_vendor_active(session, job.painter.id, False, actor_id=admin.id)

    with pytest.raises(ValueError, match="deactivated"):
        _decide(session, job, given)
    assert (given.status, len(baselines(session, job.unit))) == ("pending", 1)

    _decide(session, job, given, approve=False)
    assert given.status == "rejected"
