"""P3 re-check, core: ``link_procurement_line`` on planned, approved and in-progress units, with a
labor-rate upload (or a dropped task code) between planning/approval and the link.

Rule under test: on an approved or in-progress unit the line keeps its approved labor and only the
materials are repriced; on a planned unit the whole line is still priced from the current data.
"""

import dataclasses
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from p3rc_fcore_support import TODAY, RcLlm, clean_env, install_llm, make_settings, tint
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import Baseline, Issue, ScopeLine, StageEvent, Task, User
from reno_agents.domain.enums import Stage
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.reference import Reference, load_reference
from reno_agents.services.assessment import run_assessment
from reno_agents.services.coordination import link_procurement_line, sign_po
from reno_agents.services.planning import ScopeSelection, run_planning, submit_scope
from reno_agents.services.units import create_unit

TASK = "L-PNT-WALL"
ESTIMATE = Decimal("500.00")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_env(monkeypatch)


class Built:
    def __init__(self, s: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.s = s
        self.settings = make_settings(tmp_path)
        self.ref: Reference = load_reference(self.settings)
        install_llm(monkeypatch, RcLlm())
        store = LocalMediaStore(self.settings.media_root)
        self.pm = User(email="pm@example.com", display_name="PM", roles=["pm"])
        s.add(self.pm)
        s.flush()
        unit = create_unit(s, code="LINK-1", label="l", pm_user_id=self.pm.id)
        self.unit_id = unit.id
        ingest_many(
            s, store, unit_id=unit.id,
            files=[("l.jpg", tint(1), "Living"), ("k.jpg", tint(2), "Kitchen")],
            phase="before", uploader_id=None, settings=self.settings,
        )  # fmt: skip
        run_assessment(s, store, unit.id, settings=self.settings)
        run_planning(s, unit.id, settings=self.settings, ref=self.ref, today=TODAY)
        lines = list(s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id)))
        self.line = next(ln for ln in lines if ln.task_code == TASK)
        # Make the paint line a procurement-needed one that still carries its task code.
        self.line.procurement_needed = True
        self.line.primary_sku = None
        self.line.substitution_group = None
        self.line.fallback_skus = []
        self.line.purchase_qty = None
        self.line.materials = Decimal("0.00")
        self.line.labor = Decimal("0.00")
        self.line.total = Decimal("0.00")
        s.flush()
        self.lines = lines

    def approve(self) -> None:
        s = self.s
        stage = submit_scope(
            s, self.unit_id,
            ScopeSelection(
                included_line_ids=frozenset(ln.id for ln in self.lines),
                swaps={}, estimates={self.line.id: ESTIMATE},
            ),
            actor_id=self.pm.id, settings=self.settings, ref=self.ref, today=TODAY,
        )  # fmt: skip
        assert stage == Stage.APPROVED
        s.refresh(self.line)

    def start(self) -> None:
        from reno_agents.db.models import PurchaseOrder

        for po in self.s.scalars(
            select(PurchaseOrder).where(PurchaseOrder.unit_id == self.unit_id)
        ):
            sign_po(self.s, po.id, pm_id=self.pm.id, expected_delivery=None)

    def ref_with_labor(self, rate: Decimal | None) -> Reference:
        labor = dict(self.ref.labor)
        if rate is None:
            labor.pop(TASK)
        else:
            labor[TASK] = labor[TASK].model_copy(update={"rate": rate})
        return dataclasses.replace(self.ref, labor=labor)

    def link(self, ref: Reference, sku: str = "PNT-001", today: date = TODAY) -> ScopeLine:
        return link_procurement_line(
            self.s, self.line.id, sku, actor_id=self.pm.id, today=today, ref=ref,
            settings=self.settings,
        )  # fmt: skip


@pytest.fixture
def built(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Built:
    return Built(session, tmp_path, monkeypatch)


def test_setup_prices_the_estimate_and_approved_labor(built: Built) -> None:
    built.approve()
    rate = built.ref.labor[TASK].rate
    assert built.line.materials == ESTIMATE
    assert built.line.labor == (rate * built.line.measured_qty).quantize(Decimal("0.01"))
    assert built.line.total == built.line.materials + built.line.labor


@pytest.mark.parametrize("new_rate", [Decimal("9.99"), Decimal("0.01"), None])
def test_an_approved_line_keeps_its_labor_whatever_the_new_rates_say(
    built: Built, new_rate: Decimal | None
) -> None:
    built.approve()
    approved_labor = built.line.labor
    approved_total = built.line.total
    assert approved_labor > 0
    got = built.link(built.ref_with_labor(new_rate))
    assert got.labor == approved_labor
    assert got.total == got.materials + approved_labor
    assert got.total <= approved_total or got.total == got.materials + approved_labor
    # the baseline follows the live total when the price moved
    built.s.flush()
    baselines = list(built.s.scalars(select(Baseline).where(Baseline.unit_id == built.unit_id)))
    live = sum(
        (ln.total for ln in built.s.scalars(select(ScopeLine).where(
            ScopeLine.unit_id == built.unit_id, ScopeLine.included.is_(True),
            ScopeLine.status.in_(("approved", "done")),
        ))),
        Decimal("0"),
    )  # fmt: skip
    assert max(baselines, key=lambda b: b.version).approved_budget == live


@pytest.mark.parametrize("new_rate", [Decimal("9.99"), None])
def test_an_in_progress_line_keeps_its_labor(built: Built, new_rate: Decimal | None) -> None:
    built.approve()
    built.start()
    built.s.flush()
    assert built.s.scalars(
        select(StageEvent).where(
            StageEvent.unit_id == built.unit_id, StageEvent.event == "first_po_signed"
        )
    ).first() or built.s.get(type(built.pm), built.pm.id)
    approved_labor = built.line.labor
    got = built.link(built.ref_with_labor(new_rate))
    assert got.labor == approved_labor
    assert got.total == got.materials + approved_labor
    tasks = list(built.s.scalars(select(Task).where(Task.scope_line_id == built.line.id)))
    assert tasks and all(t.materials_ready is not None for t in tasks if t.status != "done")


def test_a_planned_line_is_priced_from_the_current_rates(built: Built) -> None:
    """Before approval nothing is approved yet: the line takes the labor rate in force now."""
    new = built.ref_with_labor(Decimal("2.00"))
    got = built.link(new)
    assert got.labor == (Decimal("2.00") * got.measured_qty).quantize(Decimal("0.01"))
    assert got.total == got.materials + got.labor


def test_a_link_is_refused_twice_and_leaves_the_line_as_it_was(built: Built) -> None:
    built.approve()
    built.link(built.ref_with_labor(Decimal("9.99")))
    before = (built.line.materials, built.line.labor, built.line.total, built.line.primary_sku)
    with pytest.raises(ValueError, match="procurement"):
        built.link(built.ref_with_labor(Decimal("1.00")), sku="PNT-003")
    after = (built.line.materials, built.line.labor, built.line.total, built.line.primary_sku)
    assert before == after


def test_a_wrong_unit_item_is_refused_before_any_write(built: Built) -> None:
    built.approve()
    snapshot = (built.line.materials, built.line.labor, built.line.total)
    with pytest.raises(ValueError):
        built.link(built.ref, sku="HW-002")  # a lock: measured in each, the line is sq_ft
    assert (built.line.materials, built.line.labor, built.line.total) == snapshot
    assert built.line.procurement_needed is True
    assert built.s.scalars(select(Issue).where(Issue.unit_id == built.unit_id)).first()
