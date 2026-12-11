"""Functional QA, user testing batch 4 PR 2: projected spend and the over-quote flag when a
commission's invoices don't sit on its lines the way its quote does (delivery and oversight §7).

Tests marked ``BUG`` fail on commit 6375466 and should pass once fixed. Every name is made up.
"""

import pytest
from commission_support import TODAY, D, Job, make_job
from sqlalchemy.orm import Session

from reno_agents.db.models import Commission, Task, Unit, Vendor
from reno_agents.services.commissions import (
    cancel_commission,
    commission_tasks,
    revise_commission,
    total_over_quote,
)
from reno_agents.services.coordination import record_commission_invoice
from reno_agents.services.daily import unit_spend
from reno_agents.services.overview import committed_total


@pytest.fixture
def job(session: Session, unit: Unit) -> Job:
    return make_job(session, unit)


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


def _invoice(s: Session, job: Job, commission: Commission, total: str, ref: str) -> None:
    record_commission_invoice(s, commission.id, invoice_ref=ref, total=D(total), actor_id=job.pm.id)


def test_BUG_invoicing_exactly_the_quote_after_adding_a_task_is_not_an_overspend(
    session: Session, job: Job
) -> None:
    """Trim quoted at 800 (plan) and invoiced. The floor (plan 2000) is then added at 2800 and
    the vendor invoices the remaining 2000. Everything is exactly at plan and at quote, so
    projected spend must stay 4400. It becomes 4971.42 (13% over: a false escalation)."""
    first = _quote(session, job, [job.trim], "800")
    _invoice(session, job, first, "800", "A-1")
    second = _revise(session, job, first, [job.trim, job.floor], "2800")
    assert second.status == "committed"
    _invoice(session, job, second, "2000", "A-2")

    assert committed_total(session, job.unit.id) == D("2800")
    assert total_over_quote(session, job.unit.id) is None
    assert unit_spend(session, job.unit.id) == (D("2800"), D("4400"))


def test_BUG_a_late_invoice_from_the_old_vendor_is_counted_once(session: Session, job: Job) -> None:
    """A invoices 500 of paint and is cancelled; B takes paint and trim for the 1500 left and
    invoices it all; then A sends its last 700. Labor is 1200 (A) + 1500 (B): the unit costs
    5100. Projected says 5800."""
    a = _quote(session, job, [job.paint], "1200")
    _invoice(session, job, a, "500", "A-1")
    cancel_commission(session, a.id, actor_id=job.pm.id)
    b = _quote(session, job, [job.paint, job.trim], "1500", job.floorer)
    assert b.status == "committed"
    _invoice(session, job, b, "1500", "B-1")
    assert unit_spend(session, job.unit.id)[1] == D("4400")

    _invoice(session, job, a, "700", "A-2")

    assert unit_spend(session, job.unit.id)[1] == D("5100")


def test_BUG_moving_the_work_does_not_clear_the_over_quote_flag(session: Session, job: Job) -> None:
    """Invoiced 3000 against a 2000 quote. Revising the commission onto a different task (no
    approval needed) removes "Invoiced 1000 over quote" from the overview, though the 1000
    was still billed."""
    first = _quote(session, job, [job.paint, job.trim], "2000")
    _invoice(session, job, first, "3000", "A-1")
    assert total_over_quote(session, job.unit.id) == D("1000")

    _revise(session, job, first, [job.floor], "2000")

    assert total_over_quote(session, job.unit.id) == D("1000")


def test_dropping_a_part_invoiced_task_keeps_committed_and_projected_right(
    session: Session, job: Job
) -> None:
    first = _quote(session, job, [job.paint, job.trim], "2000")
    _invoice(session, job, first, "1000", "A-1")  # 600 paint, 400 trim
    _revise(session, job, first, [job.paint], "1200")
    assert committed_total(session, job.unit.id) == D("1600")
    assert unit_spend(session, job.unit.id) == (D("1000"), D("4400"))

    other = _quote(session, job, [job.trim], "400", job.floorer)

    assert (other.status, other.plan_cost) == ("committed", D("400"))
    assert committed_total(session, job.unit.id) == D("2000")
    assert unit_spend(session, job.unit.id) == (D("1000"), D("4400"))
