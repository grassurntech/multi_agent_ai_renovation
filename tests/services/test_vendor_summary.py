"""The admin's view across units: what each vendor has open, late, committed and invoiced
(delivery and oversight §9)."""

import os
from decimal import Decimal
from pathlib import Path

import pytest
from commission_support import TODAY, Job, line_and_task, make_job
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Task, Unit
from reno_agents.services import daily
from reno_agents.services.commissions import cancel_commission, commission_tasks
from reno_agents.services.coordination import record_commission_invoice
from reno_agents.services.vendor_summary import vendor_commissions, vendor_summary

D = Decimal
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
    return make_job(session, unit)  # every task is planned for 7 Dec, before "today" (11 Dec)


def _give(s: Session, job: Job, tasks: list[Task], quote: str, *, vendor=None, unit=None):
    return commission_tasks(
        s,
        (unit or job.unit).id,
        vendor_id=(vendor or job.painter).id,
        task_ids=[t.id for t in tasks],
        quote=D(quote),
        actor_id=job.pm.id,
        today=TODAY,
    )


def _row(rows, vendor):
    return next(r for r in rows if r.vendor_id == vendor.id)


def test_summary_counts_open_late_blocked_and_money(session: Session, job: Job) -> None:
    painting = _give(session, job, [job.paint, job.trim], "2000")
    flooring = _give(session, job, [job.floor], "2000", vendor=job.floorer)
    job.trim.status = "blocked"
    job.trim.blocked_since = TODAY
    job.floor.status = "done"
    session.flush()
    record_commission_invoice(
        session, painting.id, invoice_ref="P-1", total=D("500"), actor_id=job.pm.id
    )
    record_commission_invoice(
        session, painting.id, invoice_ref="P-2", total=D("1700"), actor_id=job.pm.id
    )
    assert flooring.status == "committed"

    rows = vendor_summary(session, today=TODAY)

    painter = _row(rows, job.painter)
    assert (painter.name, painter.units_open, painter.open_tasks) == ("Bright Paint Co", 1, 2)
    assert (painter.late_tasks, painter.blocked_tasks) == (2, 1)
    assert (painter.committed, painter.invoiced, painter.over_quote) == (
        D("2000.00"),
        D("2200.00"),
        D("200.00"),
    )
    floorer = _row(rows, job.floorer)
    assert (floorer.open_tasks, floorer.late_tasks, floorer.units_open) == (0, 0, 0)
    assert floorer.committed == D("2000.00")
    assert [r.name for r in rows] == ["Bright Paint Co", "Floor Folk"]  # most late first


def test_a_task_is_late_only_once_its_planned_finish_has_passed(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "1200")

    assert _row(vendor_summary(session, today=START_DAY), job.painter).late_tasks == 0
    assert _row(vendor_summary(session, today=TODAY), job.painter).late_tasks == 1


def test_units_open_counts_each_unit_once(session: Session, job: Job) -> None:
    other = Unit(code="U-OTHER", label="Other", stage="in_progress", pm_user_id=job.pm.id)
    session.add(other)
    session.flush()
    theirs = line_and_task(session, other, "line-other", labor="100")
    _give(session, job, [job.paint, job.trim], "2000")
    _give(session, job, [theirs], "100", unit=other)

    row = _row(vendor_summary(session, today=TODAY), job.painter)

    assert (row.units_open, row.open_tasks) == (2, 3)


def test_cancelled_work_is_not_open_but_what_was_invoiced_stays_committed(
    session: Session, job: Job
) -> None:
    given = _give(session, job, [job.paint], "1200")
    record_commission_invoice(
        session, given.id, invoice_ref="P-1", total=D("300"), actor_id=job.pm.id
    )
    cancel_commission(session, given.id, actor_id=job.pm.id)

    row = _row(vendor_summary(session, today=TODAY), job.painter)

    assert (row.open_tasks, row.late_tasks, row.units_open) == (0, 0, 0)
    assert (row.committed, row.invoiced) == (D("300.00"), D("300.00"))


def test_a_waiting_quote_is_not_committed_or_open(session: Session, job: Job) -> None:
    _give(session, job, [job.paint], "5000")

    row = _row(vendor_summary(session, today=TODAY), job.painter)

    assert (row.open_tasks, row.committed) == (0, D("0.00"))


def test_a_vendor_with_no_work_is_listed_with_zeros(session: Session, job: Job) -> None:
    rows = vendor_summary(session, today=TODAY)

    assert [(r.name, r.open_tasks, r.committed) for r in rows] == [
        ("Bright Paint Co", 0, D("0.00")),
        ("Floor Folk", 0, D("0.00")),
    ]


def test_vendor_commissions_lists_a_vendors_work_unit_by_unit(session: Session, job: Job) -> None:
    other = Unit(code="A-FIRST", label="Other", stage="in_progress", pm_user_id=job.pm.id)
    session.add(other)
    session.flush()
    theirs = line_and_task(session, other, "line-other", labor="100")
    mine = _give(session, job, [job.paint], "1200")
    elsewhere = _give(session, job, [theirs], "100", unit=other)
    _give(session, job, [job.floor], "2000", vendor=job.floorer)

    found = vendor_commissions(session, job.painter.id)

    assert [c.id for c in found] == [elsewhere.id, mine.id]  # by unit code, then age
    assert vendor_commissions(session, "no-such-vendor") == []


# --- the daily summary ---------------------------------------------------------------------------


def _summary_body(session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(daily, "_highlights", lambda facts, units, settings: ("All fine.", []))
    summary = daily.daily_run(session, today=TODAY, settings=settings, holder="test")
    assert summary is not None
    return summary.body


def test_daily_summary_has_vendor_line(
    session: Session, job: Job, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _give(session, job, [job.paint, job.trim], "2000")
    _give(session, job, [job.floor], "2000", vendor=job.floorer)
    job.floor.status = "done"
    session.flush()

    body = _summary_body(session, settings, monkeypatch)

    assert "Vendors with late or blocked tasks: 1 (Bright Paint Co)" in body


def test_daily_summary_vendor_line_says_none_when_all_is_well(
    session: Session, job: Job, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _summary_body(session, settings, monkeypatch)

    assert "Vendors with late or blocked tasks: 0" in body


def test_the_count_is_in_the_facts_but_the_names_never_reach_the_model(
    session: Session, job: Job, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _give(session, job, [job.paint], "1200")
    seen: list[dict] = []

    def spy(facts, units, settings):
        seen.append(dict(facts))
        return "All fine.", []

    monkeypatch.setattr(daily, "_highlights", spy)
    daily.daily_run(session, today=TODAY, settings=settings, holder="test")

    assert seen[0]["vendors_late_or_blocked"] == 1
    assert "Bright Paint Co" not in str(seen[0])


def test_many_names_are_cut_short_and_cleaned(
    session: Session, job: Job, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.services.vendors import VendorInput, add_vendor

    for i in range(8):
        vendor = add_vendor(
            session, VendorInput(f"Late Co {i}", ("paint",), "", "", "", ""), actor_id=job.pm.id
        )
        task = line_and_task(session, job.unit, f"line-late-{i}", labor="10")
        _give(session, job, [task], "10", vendor=vendor)

    body = _summary_body(session, settings, monkeypatch)

    line = next(x for x in body.splitlines() if x.startswith("Vendors with late or blocked"))
    assert line.startswith("Vendors with late or blocked tasks: 8 (")
    assert "and 3 more" in line


START_DAY = TODAY.replace(day=7)
