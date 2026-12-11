"""Adversarial QA for batch 4 PR 2 (vendors and commissions).

Each test states the SAFE behaviour, so a failing test is a finding. Tests whose name starts with
``test_held_`` are attacks that the code withstood.
"""

import contextlib
import os
import unicodedata
from pathlib import Path

import pytest
from commission_support import TODAY, D, Job, baselines, make_job, user
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Commission, Task, Unit
from reno_agents.services.commissions import (
    TaskTaken,
    cancel_commission,
    commission_tasks,
    commissioned_total,
    decide_commission,
    revise_commission,
    total_over_quote,
)
from reno_agents.services.coordination import record_commission_invoice, record_cost
from reno_agents.services.daily import unit_spend
from reno_agents.services.overview import unit_overview
from reno_agents.services.vendors import VendorInput, add_vendor, set_vendor_active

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
    return commission_tasks(
        s,
        job.unit.id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _approve(s: Session, job: Job, c: Commission) -> None:
    assert c.approval_id is not None
    decide_commission(s, c.approval_id, approver_id=job.am.id, approve=True, note=None, today=TODAY)


def _revise(s: Session, job: Job, c: Commission, tasks: list[Task], quote: str) -> Commission:
    return revise_commission(
        s,
        c.id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _invoice(s: Session, job: Job, c: Commission, total: str, ref: str) -> None:
    record_commission_invoice(s, c.id, invoice_ref=ref, total=D(total), actor_id=job.pm.id)


def _rework(s: Session, original: Task) -> Task:
    """What a failed QA does: the line's task is done, a rework task is added, the line reopens."""
    original.status = "done"
    again = Task(
        unit_id=original.unit_id,
        scope_line_id=original.scope_line_id,
        trade=original.trade,
        hours=original.hours,
        remaining_hours=original.hours,
        status="not_started",
        planned_start=original.planned_start,
        planned_finish=original.planned_finish,
        rework=True,
    )
    s.add(again)
    s.flush()
    return again


# --- money above plan without the asset manager -------------------------------------------------


def test_late_invoice_on_a_cancelled_commission_cannot_double_the_commitment(
    session: Session, job: Job
) -> None:
    """Plan for the paint task is 1200. Give it at 1200, invoice 1.00, take it back, give it to a
    second vendor at 1199, then record the rest of the first vendor's 1200. No asset manager was
    asked, neither commission is flagged over quote, and 2399 is committed against a 1200 plan."""
    first = _give(session, job, [job.paint], "1200")
    _invoice(session, job, first, "1.00", "A-1")
    cancel_commission(session, first.id, actor_id=job.pm.id)
    second = _give(session, job, [job.paint], "1199", vendor=job.floorer)
    assert second.status == "committed"
    try:
        _invoice(session, job, first, "1199.00", "A-2")
    except ValueError:
        return  # refused: safe
    asked = session.scalars(select(Approval).where(Approval.kind == "commission")).all()
    total = commissioned_total(session, job.unit.id)
    flag = total_over_quote(session, job.unit.id)
    assert total <= D("1200") or asked or flag, (
        f"committed {total} against a plan of 1200; approvals={len(asked)}, over-quote flag={flag}"
    )


def test_deactivated_vendor_cannot_be_committed_by_a_pending_approval(
    session: Session, job: Job
) -> None:
    pending = _give(session, job, [job.paint], "5000")
    admin = user(session, "admin@example.com", ["admin"])
    set_vendor_active(session, job.painter.id, False, actor_id=admin.id)
    with contextlib.suppress(ValueError):
        _approve(session, job, pending)
    assert pending.status != "committed", "a deactivated vendor was committed 5000 of new work"


# --- the approved budget ------------------------------------------------------------------------


def test_cancelling_an_over_plan_commission_gives_the_budget_raise_back_or_does_not_stack(
    session: Session, job: Job
) -> None:
    """Approve 5000 on a 1200 task, cancel, repeat. Nothing is committed afterwards, yet the
    approved budget keeps both raises, so overspend alerts are silenced by that much."""
    for _ in range(2):
        c = _give(session, job, [job.paint], "5000")
        _approve(session, job, c)
        cancel_commission(session, c.id, actor_id=job.pm.id)
    assert commissioned_total(session, job.unit.id) == 0
    approved = baselines(session, job.unit)[-1].approved_budget
    assert approved <= D("8200"), f"nothing committed, but approved budget went 4400 -> {approved}"


def test_dropping_a_task_and_lowering_the_price_does_not_raise_the_budget_again(
    session: Session, job: Job
) -> None:
    """{paint, trim} approved at 5000 (+3000). Revised to {paint} at 4000: the commitment goes
    DOWN by 1000, but approving adds another 2800 to the approved budget."""
    both = _give(session, job, [job.paint, job.trim], "5000")
    _approve(session, job, both)
    before = baselines(session, job.unit)[-1].approved_budget
    smaller = _revise(session, job, both, [job.paint], "4000")
    if smaller.status == "pending":
        _approve(session, job, smaller)
    after = baselines(session, job.unit)[-1].approved_budget
    assert after <= before, f"commitment fell 5000 -> 4000 but approved rose {before} -> {after}"


# --- projected spend (overview and daily run) ---------------------------------------------------


def test_a_free_rework_fix_does_not_erase_the_lines_labor_from_projected_spend(
    session: Session, job: Job
) -> None:
    """The line was done in house; its 1200 labor is not invoiced yet. QA fails it and the PM
    gives the rework to a vendor at 0. Projected spend must not drop."""
    rework = _rework(session, job.paint)
    _, before = unit_spend(session, job.unit.id)
    free = _give(session, job, [rework], "0")
    assert free.status == "committed"
    _, after = unit_spend(session, job.unit.id)
    assert after >= before, f"projected spend fell {before} -> {after}"


def test_paid_rework_is_added_to_projected_spend(session: Session, job: Job) -> None:
    """Paid rework (approved by the asset manager) is extra money: 1500 already paid for the
    line plus 500 rework must project at least 500 more."""
    record_cost(
        session, job.paint.scope_line_id, kind="labor", amount=D("1200"),
        invoice_ref="L-1", actor_id=job.pm.id,
    )  # fmt: skip
    record_cost(
        session, job.paint.scope_line_id, kind="materials", amount=D("300"),
        invoice_ref="M-1", actor_id=job.pm.id,
    )  # fmt: skip
    rework = _rework(session, job.paint)
    _, before = unit_spend(session, job.unit.id)
    paid = _give(session, job, [rework], "500")
    _approve(session, job, paid)
    _, after = unit_spend(session, job.unit.id)
    assert after >= before + D("500"), (
        f"500 of rework committed, projected spend went {before} -> {after}"
    )


def test_rework_bundled_with_other_work_does_not_zero_the_rework_line(
    session: Session, job: Job
) -> None:
    rework = _rework(session, job.paint)
    _, before = unit_spend(session, job.unit.id)
    _give(session, job, [rework, job.trim], "800")  # exactly trim's plan: commits at once
    _, after = unit_spend(session, job.unit.id)
    assert after >= before, f"projected spend fell {before} -> {after}"


# --- the over-quote flag ------------------------------------------------------------------------


def test_revising_does_not_make_an_over_quote_invoice_disappear(
    session: Session, job: Job, settings: Settings
) -> None:
    """Quote 1200, invoiced 3000: flagged 1800 over. Revising onto another task hides it."""
    c = _give(session, job, [job.paint], "1200")
    _invoice(session, job, c, "3000", "A-1")
    assert total_over_quote(session, job.unit.id) == D("1800.00")
    _revise(session, job, c, [job.trim], "800")
    facts = unit_overview(session, job.unit, today=TODAY, settings=settings).money
    assert facts.over_quote is not None, "the 'Invoiced 1,800.00 over quote' flag vanished"


# --- the plan that is left ----------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True, reason="Owner's call: spec §6 subtracts only what other commissions invoiced"
)
def test_invoices_recorded_on_the_line_count_against_what_is_left_of_the_plan(
    session: Session, job: Job
) -> None:
    """The vendor's invoice is typed into the ordinary labor form (not against the commission),
    then the work is taken back: a second vendor can be committed at the full plan again."""
    first = _give(session, job, [job.paint], "1200")
    record_cost(
        session, job.paint.scope_line_id, kind="labor", amount=D("1200"),
        invoice_ref="L-1", actor_id=job.pm.id,
    )  # fmt: skip
    cancel_commission(session, first.id, actor_id=job.pm.id)
    second = _give(session, job, [job.paint], "1200", vendor=job.floorer)
    assert second.status == "pending", "1200 already paid for this labor; another 1200 committed"


def test_paid_rework_always_goes_to_the_asset_manager(session: Session, job: Job) -> None:
    """Spec section 6: "any paid rework goes to the asset manager". A vendor committed at 100 for
    the paint task gets the rework added to the same commission and the price raised to 1200:
    committed at once."""
    c = _give(session, job, [job.paint], "100")
    rework = _rework(session, job.paint)
    dearer = _revise(session, job, c, [job.paint, rework], "1200")
    assert dearer.status == "pending", "1100 more for rework committed without the asset manager"


def test_vendor_names_that_look_identical_are_refused(session: Session, job: Job) -> None:
    """NFC and NFD spellings of the same name render the same on screen."""
    admin = user(session, "admin@example.com", ["admin"])
    nfc = unicodedata.normalize("NFC", "Café Paint")
    nfd = unicodedata.normalize("NFD", nfc)
    add_vendor(session, VendorInput(nfc, ("paint",), "", "", "", ""), actor_id=admin.id)
    with pytest.raises(ValueError):
        add_vendor(session, VendorInput(nfd, ("paint",), "", "", "", ""), actor_id=admin.id)


# --- attacks that held --------------------------------------------------------------------------


def test_held_one_cent_over_goes_to_the_asset_manager(session: Session, job: Job) -> None:
    assert _give(session, job, [job.paint], "1200.01").status == "pending"


def test_held_raising_a_committed_quote_waits_and_keeps_the_old_one(
    session: Session, job: Job
) -> None:
    c = _give(session, job, [job.paint], "100")
    dearer = _revise(session, job, c, [job.paint], "1200.01")
    assert (dearer.status, c.status) == ("pending", "committed")
    with pytest.raises(ValueError):
        _revise(session, job, c, [job.paint], "1200")


def test_held_revising_a_waiting_quote_cannot_slip_it_through(session: Session, job: Job) -> None:
    waiting = _give(session, job, [job.paint], "5000")
    again = _revise(session, job, waiting, [job.paint], "4999")
    assert again.status == "pending" and waiting.status == "cancelled"
    with pytest.raises(ValueError):
        _approve(session, job, waiting)


def test_held_cancelling_a_commission_withdraws_its_waiting_change(
    session: Session, job: Job
) -> None:
    c = _give(session, job, [job.paint], "1200")
    dearer = _revise(session, job, c, [job.paint], "9000")
    cancel_commission(session, c.id, actor_id=job.pm.id)
    with pytest.raises(ValueError):
        _approve(session, job, dearer)


def test_held_second_vendor_gets_only_what_is_left(session: Session, job: Job) -> None:
    c = _give(session, job, [job.paint], "1200")
    _invoice(session, job, c, "700", "A-1")
    cancel_commission(session, c.id, actor_id=job.pm.id)
    assert _give(session, job, [job.paint], "500.01", vendor=job.floorer).status == "pending"


def test_held_a_task_has_one_open_commission(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "5000")  # waiting
    with pytest.raises(TaskTaken):
        _give(session, job, [job.paint], "1", vendor=job.floorer)


def test_held_a_pm_who_is_also_asset_manager_cannot_self_approve(
    session: Session, job: Job
) -> None:
    job.pm.roles = ["pm", "asset_manager"]
    session.flush()
    c = _give(session, job, [job.paint], "5000")
    with pytest.raises(PermissionError):
        decide_commission(
            session, c.approval_id, approver_id=job.pm.id, approve=True, note=None, today=TODAY
        )


def test_held_deactivated_asset_manager_cannot_decide(session: Session, job: Job) -> None:
    c = _give(session, job, [job.paint], "5000")
    job.am.active = False
    session.flush()
    with pytest.raises(PermissionError):
        _approve(session, job, c)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-0.01", "100000000.01", "1e30"])
def test_held_extreme_quotes_are_refused(session: Session, job: Job, bad: str) -> None:
    with pytest.raises(ValueError):
        _give(session, job, [job.paint], bad)


def test_query_count_grows_with_history(session: Session, job: Job, settings: Settings) -> None:
    """Not a pass/fail on safety: prints how many queries one overview costs after N revisions."""
    c = _give(session, job, [job.paint], "100")
    counts = []

    def tally(*_args: object) -> None:
        counts.append(1)

    engine = session.get_bind()
    for n in range(1, 101):
        c = _revise(session, job, c, [job.paint], str(100 + n % 2))
        if n in (1, 100):
            counts.clear()
            event.listen(engine, "before_cursor_execute", tally)
            unit_overview(session, job.unit, today=TODAY, settings=settings)
            event.remove(engine, "before_cursor_execute", tally)
            print(f"overview queries after {n} revisions: {len(counts)}")
