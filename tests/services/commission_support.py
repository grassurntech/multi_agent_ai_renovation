"""A unit with an approved plan for the commission tests: two install-only lines (labor 1200 and
800) and one supply-and-install line (2000), one task each. Every name here is made up."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import (
    Activity,
    Approval,
    Baseline,
    CostEntry,
    ScopeLine,
    Task,
    Unit,
    User,
    Vendor,
)
from reno_agents.domain.enums import Stage
from reno_agents.services.vendors import VendorInput, add_vendor

TODAY = date(2026, 12, 11)
START = date(2026, 12, 7)
FINISH = date(2026, 12, 18)
D = Decimal


@dataclass
class Job:
    unit: Unit
    pm: User
    am: User
    painter: Vendor
    floorer: Vendor
    paint: Task  # install only, labor 1200
    trim: Task  # install only, labor 800
    floor: Task  # supply and install, 2000


def user(s: Session, email: str, roles: list[str]) -> User:
    found = User(email=email, display_name=email.split("@")[0], roles=roles)
    s.add(found)
    s.flush()
    return found


def line_and_task(
    s: Session,
    unit: Unit,
    line_id: str,
    *,
    labor: str = "0",
    materials: str = "0",
    supply_install: bool = False,
    trade: str = "paint",
) -> Task:
    s.add(
        ScopeLine(
            id=line_id,
            unit_id=unit.id,
            tier="medium",
            description=f"Work {line_id}",
            qty_unit="each",
            measured_qty=D("1"),
            materials=D(materials),
            labor=D(labor),
            total=D(materials) + D(labor),
            supply_install=supply_install,
            si_price=D(materials) if supply_install else None,
            procurement_needed=False,
            included=True,
            status="approved",
            room="Kitchen",
        )
    )
    s.flush()
    task = Task(
        unit_id=unit.id,
        scope_line_id=line_id,
        trade=trade,
        hours=D("8"),
        remaining_hours=D("8"),
        status="not_started",
        planned_start=START,
        planned_finish=START,
    )
    s.add(task)
    s.flush()
    return task


def make_job(s: Session, unit: Unit) -> Job:
    pm = user(s, "pm@example.com", ["pm"])
    am = user(s, "am@example.com", ["asset_manager"])
    unit.pm_user_id = pm.id
    unit.stage = Stage.IN_PROGRESS.value
    unit.approved_on = START
    unit.ready_by = date(2027, 1, 29)
    s.flush()
    painter = add_vendor(
        s, VendorInput("Bright Paint Co", ("paint",), "", "", "", ""), actor_id=pm.id
    )
    floorer = add_vendor(
        s, VendorInput("Floor Folk", ("flooring",), "", "", "", ""), actor_id=pm.id
    )
    paint = line_and_task(s, unit, "line-a-paint", labor="1200", materials="300")
    trim = line_and_task(s, unit, "line-b-trim", labor="800", materials="100")
    floor = line_and_task(
        s, unit, "line-c-floor", materials="2000", supply_install=True, trade="flooring"
    )
    s.add(
        Baseline(
            unit_id=unit.id,
            version=1,
            start_on=START,
            planned_finish=FINISH,
            approved_budget=D("4400"),
        )
    )
    s.flush()
    return Job(unit, pm, am, painter, floorer, paint, trim, floor)


def baselines(s: Session, unit: Unit) -> list[Baseline]:
    rows = s.scalars(select(Baseline).where(Baseline.unit_id == unit.id))
    return sorted(rows, key=lambda b: b.version)


def approval_of(s: Session, approval_id: str | None) -> Approval:
    found = s.get(Approval, approval_id)
    assert found is not None
    return found


def invoice_row(s: Session, task: Task, commission_id: str, amount: str) -> CostEntry:
    """A vendor invoice as stored (recording one is ``coordination``'s job)."""
    entry = CostEntry(
        scope_line_id=task.scope_line_id,
        kind="labor",
        amount=D(amount),
        invoice_ref=f"INV-{amount}",
        commission_id=commission_id,
    )
    s.add(entry)
    s.flush()
    return entry


def log(s: Session, action: str) -> list[Activity]:
    return list(s.scalars(select(Activity).where(Activity.action == action)))
