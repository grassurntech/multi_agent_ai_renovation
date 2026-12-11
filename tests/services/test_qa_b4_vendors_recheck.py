"""Functional QA re-check of user testing batch 4 PR 2 at 21ce8a4: variations on the fixed
findings, a random-sequence check of the budget books, and what the fixes could have broken.

Tests marked ``BUG`` fail at 21ce8a4. Every name is made up.
"""

import os
import random
from pathlib import Path

import pytest
from commission_support import TODAY, D, Job, baselines, make_job
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_qa_b4_vendors_money import _finish_and_fail_qa  # noqa: F401  (reused helper)

from reno_agents.config import Settings
from reno_agents.db.models import Commission, CostEntry, Unit
from reno_agents.services.commissions import (
    TaskTaken,
    budget_raises,
    cancel_commission,
    commission_tasks,
    decide_commission,
    line_shares,
    revise_commission,
    total_over_quote,
)
from reno_agents.services.coordination import record_commission_invoice
from reno_agents.services.daily import unit_spend
from reno_agents.services.overview import committed_total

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


def _q(s, job, tasks, quote, vendor=None):
    return commission_tasks(
        s,
        job.unit.id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _r(s, job, c, tasks, quote):
    return revise_commission(
        s, c.id, task_ids=[t.id for t in tasks], quote=D(quote), actor_id=job.pm.id, today=TODAY
    )


def _ok(s, job, c, approve=True):
    return decide_commission(
        s, c.approval_id, approver_id=job.am.id, approve=approve, note=None, today=TODAY
    )


def _inv(s, job, c, total, ref):
    return record_commission_invoice(s, c.id, invoice_ref=ref, total=D(total), actor_id=job.pm.id)


def _budget(s, job):
    return baselines(s, job.unit)[-1].approved_budget


# --- the books balance through random sequences -------------------------------------------------


@pytest.mark.parametrize("seed", range(400))
def test_the_approved_budget_always_equals_plan_plus_what_quotes_still_add(
    session: Session, job: Job, seed: int
) -> None:
    rng = random.Random(seed)
    tasks = [job.paint, job.trim, job.floor]
    vendors = [job.painter, job.floorer]
    invoice_no = 0
    for _ in range(14):
        rows = list(session.scalars(select(Commission).where(Commission.unit_id == job.unit.id)))
        live = [c for c in rows if c.status in ("pending", "committed")]
        pending = [c for c in rows if c.status == "pending"]
        committed = [c for c in rows if c.status == "committed"]
        op = rng.choice(["new", "new", "revise", "cancel", "decide", "invoice", "invoice"])
        quote = rng.choice(["0", "400", "800", "1200", "1500", "2000", "2300", "3000", "4400"])
        pick = rng.sample(tasks, rng.randint(1, 3))
        try:
            with session.begin_nested():
                if op == "new":
                    _q(session, job, pick, quote, rng.choice(vendors))
                elif op == "revise" and live:
                    _r(session, job, rng.choice(live), pick, quote)
                elif op == "cancel" and live:
                    cancel_commission(session, rng.choice(live).id, actor_id=job.pm.id)
                elif op == "decide" and pending:
                    _ok(session, job, rng.choice(pending), approve=rng.random() < 0.7)
                elif op == "invoice" and committed:
                    invoice_no += 1
                    _inv(
                        session,
                        job,
                        rng.choice(committed),
                        rng.choice(["50", "300", "1000"]),
                        f"R{invoice_no}",
                    )
        except (ValueError, TaskTaken, LookupError):
            continue
        finally:
            session.flush()
        raises = [c.budget_raise for c in session.scalars(select(Commission))]
        assert all(r >= 0 for r in raises)
        assert _budget(session, job) == D("4400") + budget_raises(session, job.unit.id)
        for c in session.scalars(select(Commission).where(Commission.status == "committed")):
            assert sum(line_shares(session, c).values()) == c.quote
            assert c.budget_raise <= max(c.quote - c.plan_cost, D("0"))
        spent, projected = unit_spend(session, job.unit.id)
        assert spent >= 0 and projected >= spent - D("0.01") * 10
        assert committed_total(session, job.unit.id) >= 0


# --- variations on the fixed findings ------------------------------------------------------------


def test_cancel_after_spending_above_plan_keeps_only_what_was_spent_over(
    session: Session, job: Job
) -> None:
    first = _q(session, job, [job.paint], "1500")
    _ok(session, job, first)
    _inv(session, job, first, "1400", "A-1")
    assert _budget(session, job) == D("4700")

    cancel_commission(session, first.id, actor_id=job.pm.id)

    assert _budget(session, job) == D("4600")  # the 200 spent above the 1200 plan stays
    again = _q(session, job, [job.paint], "100", job.floorer)  # plan left is 0
    assert again.status == "pending"
    _ok(session, job, again)
    assert _budget(session, job) == D("4700")  # 1400 + 100 spent or promised on a 1200 line


def test_revising_below_what_was_invoiced_keeps_the_spent_raise_visible(
    session: Session, job: Job
) -> None:
    first = _q(session, job, [job.paint], "1500")
    _ok(session, job, first)
    _inv(session, job, first, "1500", "A-1")

    lower = _r(session, job, first, [job.paint], "1200")

    assert lower.status == "committed"
    assert total_over_quote(session, job.unit.id) == D("300")
    assert unit_spend(session, job.unit.id)[1] >= D("4700")


def test_BUG_dropping_an_over_invoiced_task_keeps_the_whole_over_quote_warning(
    session: Session, job: Job
) -> None:
    """3000 billed on a 2000 quote is 1000 over. After the PM drops the trim from the
    commission the overview must still say 1000 is billed above the quote."""
    first = _q(session, job, [job.paint, job.trim], "2000")
    _inv(session, job, first, "3000", "A-1")
    assert total_over_quote(session, job.unit.id) == D("1000")

    _r(session, job, first, [job.paint], "1200")

    assert total_over_quote(session, job.unit.id) == D("1000")


def test_BUG_paid_rework_cannot_be_added_in_two_steps(
    session: Session, job: Job, settings: Settings
) -> None:
    """Add the rework at no extra price (committed), then raise the quote to the plan: the
    second step has no rework among the *added* tasks, so it commits at plan with no approval."""
    first = _q(session, job, [job.paint], "800")
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    step_one = _r(session, job, first, [job.paint, rework], "800")
    assert step_one.status == "committed"

    step_two = _r(session, job, step_one, [job.paint, rework], "1200")

    assert step_two.status == "pending", "400 of paid rework committed without the asset manager"


def test_rework_alone_on_an_in_house_line_adds_on_top_of_the_plan(
    session: Session, job: Job, settings: Settings
) -> None:
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    before = unit_spend(session, job.unit.id)[1]

    given = _q(session, job, [rework], "500")
    _ok(session, job, given)

    assert unit_spend(session, job.unit.id)[1] == before + D("500")
    assert _budget(session, job) == D("4900")


def test_rework_alongside_a_cancelled_original_with_money_spent(
    session: Session, job: Job, settings: Settings
) -> None:
    first = _q(session, job, [job.paint], "1200")
    _inv(session, job, first, "700", "A-1")
    cancel_commission(session, first.id, actor_id=job.pm.id)
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    before = unit_spend(session, job.unit.id)[1]

    _ok(session, job, _q(session, job, [rework], "300", job.floorer))

    assert unit_spend(session, job.unit.id)[1] == before + D("300")


def test_a_rework_only_revision_leaves_spent_plan_spent(
    session: Session, job: Job, settings: Settings
) -> None:
    first = _q(session, job, [job.paint], "1200")
    _inv(session, job, first, "1200", "A-1")
    rework = _finish_and_fail_qa(session, job, settings, "line-a-paint")
    _r(session, job, first, [rework], "0")
    from reno_agents.services.coordination import set_task_status

    set_task_status(session, job.paint.id, "in_progress", actor_id=job.pm.id, today=TODAY)

    for quote, vendor in (("1200", job.floorer), ("1", job.floorer)):
        assert _q(session, job, [job.paint], quote, vendor).status == "pending"
        break
    assert committed_total(session, job.unit.id) >= D("1200")


def test_frozen_weights_survive_a_late_invoice_and_a_replacement(
    session: Session, job: Job
) -> None:
    a = _q(session, job, [job.paint], "1200")
    _inv(session, job, a, "500", "A-1")
    cancel_commission(session, a.id, actor_id=job.pm.id)
    b = _q(session, job, [job.paint, job.trim], "1500", job.floorer)
    _inv(session, job, b, "1500", "B-1")
    _inv(session, job, a, "700", "A-2")

    assert unit_spend(session, job.unit.id)[1] == D("5100")
    assert total_over_quote(session, job.unit.id) == D("700")  # A's late bill, flagged as agreed
    entries = list(session.scalars(select(CostEntry).where(CostEntry.commission_id == b.id)))
    assert sorted((e.scope_line_id, e.amount) for e in entries) == [
        ("line-a-paint", D("700.00")),
        ("line-b-trim", D("800.00")),
    ]


def test_an_invoice_after_a_cancel_is_over_quote_even_below_the_quote(
    session: Session, job: Job
) -> None:
    a = _q(session, job, [job.paint], "1200")
    _inv(session, job, a, "500", "A-1")
    cancel_commission(session, a.id, actor_id=job.pm.id)
    assert total_over_quote(session, job.unit.id) is None

    _inv(session, job, a, "100", "A-2")

    assert total_over_quote(session, job.unit.id) == D("100")


def test_a_withdrawn_pending_revision_leaves_the_budget_alone(session: Session, job: Job) -> None:
    first = _q(session, job, [job.paint], "1500")
    _ok(session, job, first)
    waiting = _r(session, job, first, [job.paint], "1900")
    assert waiting.status == "pending"

    cancel_commission(session, waiting.id, actor_id=job.pm.id)

    assert _budget(session, job) == D("4700")
    assert first.status == "committed"


def test_a_rejected_revision_leaves_the_budget_and_the_old_version(
    session: Session, job: Job
) -> None:
    first = _q(session, job, [job.paint], "1500")
    _ok(session, job, first)
    waiting = _r(session, job, first, [job.paint], "1900")

    _ok(session, job, waiting, approve=False)

    assert (first.status, waiting.status) == ("committed", "rejected")
    assert _budget(session, job) == D("4700")
    assert committed_total(session, job.unit.id) == D("1500")
