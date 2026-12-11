"""Adversarial QA round 2 (commit 21ce8a4): targeted attacks on the budget bookkeeping.

Tests state the SAFE behaviour; a failing test is a finding. ``test_held_*`` withstood.
"""

import os
from pathlib import Path

import pytest
from commission_support import TODAY, D, Job, baselines, make_job
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Commission, Task, Unit
from reno_agents.domain.enums import Tier
from reno_agents.reference import load_reference
from reno_agents.services.commissions import (
    QuoteChanged,
    budget_change,
    cancel_commission,
    commission_tasks,
    decide_commission,
    revise_commission,
)
from reno_agents.services.coordination import (
    ChangeLine,
    record_commission_invoice,
    submit_change_request,
)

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
    given = commission_tasks(
        s,
        job.unit.id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )
    return given


def _approve(s: Session, job: Job, c: Commission) -> None:
    decide_commission(s, c.approval_id, approver_id=job.am.id, approve=True, note=None, today=TODAY)


def _revise(s: Session, job: Job, c: Commission, tasks: list[Task], quote: str) -> Commission:
    return revise_commission(
        s, c.id, task_ids=[t.id for t in tasks], quote=D(quote), actor_id=job.pm.id, today=TODAY
    )


def _invoice(s: Session, job: Job, c: Commission, total: str, ref: str) -> None:
    record_commission_invoice(s, c.id, invoice_ref=ref, total=D(total), actor_id=job.pm.id)


def _approved(s: Session, job: Job) -> object:
    return baselines(s, job.unit)[-1].approved_budget


def test_held_cancel_after_a_change_request_keeps_the_change_and_drops_the_raise(
    session: Session, job: Job, settings: Settings
) -> None:
    c = _give(session, job, [job.paint], "5000")
    _approve(session, job, c)
    assert _approved(session, job) == D("8200")
    line = ChangeLine(
        issue_id=None, room="kitchen", description="Extra patch", substitution_group=None,
        task_code=None, measured_qty=D("1"), qty_unit="each", tier=Tier.MEDIUM,
        estimate=D("100"), labor_rate=D("50"),
    )  # fmt: skip
    ref = load_reference(settings)
    approval = submit_change_request(
        session, job.unit.id, [line], actor_id=job.pm.id, settings=settings, ref=ref, today=TODAY
    )
    if approval.decision == "pending":
        # over the 10 percent rule because the raise counts: the AM decides, as designed
        from reno_agents.services.coordination import decide_change_request

        decide_change_request(
            session, approval.id, approver_id=job.am.id, approve=True, note=None,
            today=TODAY, settings=settings, ref=ref,
        )  # fmt: skip
    with_change = _approved(session, job)
    assert with_change > D("8200")
    cancel_commission(session, c.id, actor_id=job.pm.id)
    assert _approved(session, job) == with_change - D("3800")


def test_the_raise_is_not_given_back_when_the_quote_is_lowered_below_what_was_invoiced(
    session: Session, job: Job
) -> None:
    """Approve 9000 on trim (plan 800, raise 8200), invoice 5000, lower the quote to 50. The
    5000 is spent, 4200 of it above plan with the AM's approval, yet the raise drops to 0, so the
    budget reads over by 4200 that the AM accepted. (Safe direction: false alarm, no leak.)"""
    c = _give(session, job, [job.trim], "9000")
    _approve(session, job, c)
    _invoice(session, job, c, "5000", "A-1")
    _revise(session, job, c, [job.trim], "50")
    assert _approved(session, job) >= D("4400") + D("4200"), _approved(session, job)


def test_the_inbox_figure_cannot_be_moved_after_the_asset_manager_looked(
    session: Session, job: Job
) -> None:
    """{paint, trim} approved at 5000 (raise 3000). PM revises to {paint} at 4000: the inbox says
    the budget changes by budget_change. A 5000 invoice recorded on the committed version while
    that waits changes the answer. The decision refuses figures the approver did not see."""
    both = _give(session, job, [job.paint, job.trim], "5000")
    _approve(session, job, both)
    waiting = _revise(session, job, both, [job.paint], "4000")
    shown = budget_change(session, waiting)
    _invoice(session, job, both, "5000", "A-1")
    assert budget_change(session, waiting) != shown  # it really moved

    with pytest.raises(QuoteChanged):
        decide_commission(
            session, waiting.approval_id, approver_id=job.am.id, approve=True, note=None,
            today=TODAY, seen=shown,
        )  # fmt: skip
    assert waiting.status == "pending"
    # Shown the new figure, the same approver can decide.
    decide_commission(
        session, waiting.approval_id, approver_id=job.am.id, approve=True, note=None,
        today=TODAY, seen=budget_change(session, waiting),
    )  # fmt: skip
    assert waiting.status == "committed"


def test_held_cancel_then_regive_does_not_stack_the_raise(session: Session, job: Job) -> None:
    for _ in range(3):
        c = _give(session, job, [job.paint], "5000")
        _approve(session, job, c)
        cancel_commission(session, c.id, actor_id=job.pm.id)
    assert _approved(session, job) == D("4400")


def test_held_drop_and_lower_nets_the_raise(session: Session, job: Job) -> None:
    both = _give(session, job, [job.paint, job.trim], "5000")
    _approve(session, job, both)
    smaller = _revise(session, job, both, [job.paint], "4000")
    _approve(session, job, smaller)
    assert _approved(session, job) == D("4400") + D("2800")


def test_held_back_and_forth_quotes_never_keep_more_than_the_current_overage(
    session: Session, job: Job
) -> None:
    c = _give(session, job, [job.paint], "5000")
    _approve(session, job, c)
    low = _revise(session, job, c, [job.paint], "100")
    assert _approved(session, job) == D("4400")
    high = _revise(session, job, low, [job.paint], "3000")
    assert high.status == "pending"
    _approve(session, job, high)
    assert _approved(session, job) == D("4400") + D("1800")


def test_held_late_invoice_after_cancel_is_flagged(session: Session, job: Job) -> None:
    from reno_agents.services.commissions import total_over_quote

    first = _give(session, job, [job.paint], "1200")
    _invoice(session, job, first, "1.00", "A-1")
    cancel_commission(session, first.id, actor_id=job.pm.id)
    _give(session, job, [job.paint], "1199", vendor=job.floorer)
    _invoice(session, job, first, "1199.00", "A-2")
    assert total_over_quote(session, job.unit.id) == D("1199.00")
