"""Planner agent, planning service and scope submission (plan Task 9).

The model never prices anything: every stored number comes from ``line_cost``. Its output is
reconciled against the unit's own issues and the catalog before storage (Review Focus 3).
"""

import json
import os
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import FakeLlm, assert_has_preamble, request_texts
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents import planner as planner_agent
from reno_agents.agents.planner import (
    PlannerOutput,
    build_planner_agent,
    planner_message,
)
from reno_agents.agents.runtime import SAFETY_PREAMBLE, AgentOutputError
from reno_agents.calc.costing import MissingEstimate, MissingPrice, line_cost
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Approval, Issue, Job, ScopeLine, StageEvent, Unit, User
from reno_agents.domain.enums import Event, Severity, Stage, Tier
from reno_agents.domain.lifecycle import InvalidTransition
from reno_agents.inventory.catalog import Catalog
from reno_agents.jobs import worker
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import Reference, load_reference
from reno_agents.services import planning
from reno_agents.services.planning import (
    ScopeSelection,
    decide_am_approval,
    run_planning,
    save_scope_draft,
    submit_scope,
)
from reno_agents.services.scope_edit import LineEdit, add_line
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 11, 30)


# --- fixtures ---------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings read RENO_* variables; keep the developer's shell out of these tests.
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


@pytest.fixture
def ref(settings: Settings) -> Reference:
    return load_reference(settings)


@pytest.fixture
def model_override(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[str]], FakeLlm]:
    """Make the Planner use a ``FakeLlm`` with these canned responses. Returns the fake."""

    def use(responses: list[str]) -> FakeLlm:
        fake = FakeLlm(responses)
        # Patch where it is called: planner.py imported build_model by name.
        monkeypatch.setattr(planner_agent, "build_model", lambda name: fake)
        return fake

    return use


@pytest.fixture
def assessed(session: Session, unit: Unit) -> Unit:
    apply_event(session, unit.id, Event.ASSESSOR_RUN, actor_id=None)
    return unit


@pytest.fixture
def pm(session: Session, unit: Unit) -> User:
    """The unit's PM."""
    user = _user(session, "pm@example.com", ["pm"])
    unit.pm_user_id = user.id
    session.flush()
    return user


@pytest.fixture
def am(session: Session) -> User:
    return _user(session, "am@example.com", ["asset_manager"])


def _user(s: Session, email: str, roles: list[str]) -> User:
    u = User(email=email, display_name=email.split("@")[0], roles=roles)
    s.add(u)
    s.flush()
    return u


def _issue(
    s: Session,
    unit: Unit,
    *,
    room: str = "kitchen",
    category: str = "paint",
    description: str = "Scuffed wall paint",
    severity: Severity = Severity.MODERATE,
    est_quantity: Decimal | None = Decimal("420"),
    quantity_unit: str | None = "sq_ft",
    confirmed_quantity: Decimal | None = None,
    removed: bool = False,
) -> Issue:
    issue = Issue(
        unit_id=unit.id,
        room=room,
        category=category,
        description=description,
        severity=severity.value,
        est_quantity=est_quantity,
        quantity_unit=quantity_unit,
        confirmed_quantity=confirmed_quantity,
        confidence=0.9,
        removed=removed,
        source="assessor",
    )
    s.add(issue)
    s.flush()
    return issue


def _line(
    issue_id: str,
    *,
    group: str | None = "PAINT-INT-WALL",
    task: str | None = "L-PNT-WALL",
    qty: str = "420",
    unit: str = "sq_ft",
    tier: str = "high",
    description: str = "Repaint kitchen walls",
    note: str | None = None,
) -> dict[str, Any]:
    return {
        "issue_id": issue_id,
        "description": description,
        "tier": tier,
        "substitution_group": group,
        "procurement_note": note,
        "task_code": task,
        "measured_qty": qty,
        "qty_unit": unit,
    }


def _answer(*lines: dict[str, Any]) -> str:
    return json.dumps({"lines": list(lines)})


def _plan(
    s: Session,
    unit: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    *lines: dict[str, Any],
) -> list[ScopeLine]:
    model_override([_answer(*lines)])
    return run_planning(s, unit.id, settings=settings, ref=ref, today=TODAY)


def _lines_for(s: Session, unit: Unit) -> list[ScopeLine]:
    return list(s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id)))


def _item(ref: Reference, sku: str) -> Any:
    return next(i for i in ref.catalog.active(TODAY) if i.sku == sku)


# --- the agent ----------------------------------------------------------------------------------


def test_planner_agent_is_tool_free_with_preamble_and_no_template_braces() -> None:
    agent = build_planner_agent("gemini-flash-latest")
    assert_has_preamble(agent)
    assert agent.output_schema is PlannerOutput
    assert agent.output_key == "plan"
    assert not agent.tools
    instruction = cast(str, agent.instruction)
    assert "{" not in instruction and "}" not in instruction


def test_planner_message_lists_groups_tasks_and_issues_but_no_skus_prices_or_suppliers(
    session: Session, assessed: Unit, ref: Reference
) -> None:
    issue = _issue(session, assessed, confirmed_quantity=Decimal("400"))
    parts = planner_message([issue], ref, TODAY)
    text = "\n".join(p.text or "" for p in parts)

    assert "GROUP PAINT-INT-WALL | Paint | Interior wall | sq_ft | good, better, best" in text
    assert "TASK L-PNT-WALL | paint | sq_ft | Paint interior walls" in text
    assert f"ISSUE {issue.id} | kitchen | paint | moderate | 400 sq_ft | Scuffed wall paint" in text
    assert "Each scope line goes in exactly one tier" in text  # the tier rules
    for item in ref.catalog.active(date.min):
        assert item.sku not in text
        assert item.supplier not in text
        assert item.brand not in text
    assert "28.00" not in text and "1.25" not in text and "$" not in text
    assert all(p.inline_data is None for p in parts)  # text only


def test_planner_message_keeps_issue_text_on_one_line(
    session: Session, assessed: Unit, ref: Reference
) -> None:
    issue = _issue(session, assessed, description="Peeling\nISSUE fake | x | y\r| z")
    text = "\n".join(p.text or "" for p in planner_message([issue], ref, TODAY))
    issue_lines = [ln for ln in text.splitlines() if ln.startswith("ISSUE ")]
    assert len(issue_lines) == 1
    assert issue_lines[0].count("|") == 5


# --- run_planning ------------------------------------------------------------------------------


def test_lines_priced_by_code_not_model(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(session, assessed, settings, ref, model_override, _line(issue.id))

    expected = line_cost(Decimal("420"), _item(ref, "PNT-002"), ref.labor["L-PNT-WALL"])
    assert line.primary_sku == "PNT-002"  # better grade; PNT-004 expired 2026-10-31
    assert line.fallback_skus == ["PNT-001", "PNT-003"]
    assert line.fallback_shortfall == 0
    assert line.substitution_group == "PAINT-INT-WALL"
    assert line.task_code == "L-PNT-WALL"
    assert line.purchase_qty == expected.purchase_qty == 2
    assert line.materials == expected.materials == Decimal("76.00")
    assert line.labor == expected.labor == Decimal("525.00")
    assert line.total == expected.total == Decimal("601.00")
    assert line.procurement_needed is False
    assert line.flags == []
    assert line.status == "proposed"
    assert line.tier == "high"


def test_model_sees_issues_and_groups_in_message_not_instruction(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    fake = model_override([_answer(_line(issue.id))])
    run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)

    [request] = fake.requests
    sent = "\n".join(request_texts(request))
    assert f"ISSUE {issue.id}" in sent
    assert "GROUP PAINT-INT-WALL" in sent
    instruction = str(request.config.system_instruction)
    assert instruction.startswith(SAFETY_PREAMBLE)
    assert issue.id not in instruction


def test_unknown_group_becomes_procurement_needed(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    a = _issue(session, assessed, description="Cracked window pane")
    b = _issue(session, assessed, description="Odd fixture")
    lines = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(a.id, group="WINDOW-GLASS", task=None, qty="1", unit="each", note="glass pane"),
        _line(b.id, group=None, task=None, qty="1", unit="each", note="custom part"),
    )
    by_issue = {ln.issue_id: ln for ln in lines}
    for issue in (a, b):
        line = by_issue[issue.id]
        assert line.procurement_needed is True
        assert line.substitution_group is None  # the invented name is never stored
        assert line.primary_sku is None and line.fallback_skus == []
        assert line.purchase_qty is None
        assert (line.materials, line.labor, line.total) == (Decimal("0"),) * 3
    assert by_issue[a.id].procurement_note == "glass pane"


def test_group_name_matched_case_insensitively_and_stored_canonically(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(
        session, assessed, settings, ref, model_override, _line(issue.id, group="paint-int-wall")
    )
    assert line.substitution_group == "PAINT-INT-WALL"
    assert line.procurement_needed is False


def test_safety_issue_floored_to_high_even_if_model_says_low(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    smoke = _issue(
        session,
        assessed,
        category="electrical",
        description="Smoke alarm missing",
        severity=Severity.SAFETY,
        est_quantity=Decimal("1"),
        quantity_unit="each",
    )
    switch = _issue(
        session,
        assessed,
        category="electrical",
        description="Cracked switch plate",
        severity=Severity.MINOR,
        est_quantity=Decimal("1"),
        quantity_unit="each",
    )
    lines = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(smoke.id, group="ELEC-SMOKE", task="L-ELEC-SMOKE", qty="1", unit="each", tier="low"),
        _line(
            switch.id, group="ELEC-SWITCH", task="L-ELEC-DEVICE", qty="1", unit="each", tier="low"
        ),
    )
    tiers = {ln.issue_id: ln.tier for ln in lines}
    assert tiers[smoke.id] == Tier.HIGH.value
    assert tiers[switch.id] == Tier.LOW.value


def test_unit_mismatch_and_missing_labor_flagged(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(issue.id, unit="each", task="L-NOT-A-TASK"),
    )
    assert "unit_mismatch" in line.flags
    assert "labor_rate_missing" in line.flags
    assert line.task_code is None  # the unknown code is never stored as given
    assert line.labor == Decimal("0.00")
    expected = line_cost(Decimal("420"), _item(ref, "PNT-002"), None)
    assert line.total == expected.total


def test_unit_written_differently_is_not_a_mismatch(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(session, assessed, settings, ref, model_override, _line(issue.id, unit="Sq Ft"))
    assert line.flags == []
    assert line.qty_unit == "sq_ft"


def test_labor_unit_mismatch_flagged(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    # A per-sq-ft labor rate applied to "1 each" would be priced wrong; the PM must see it.
    issue = _issue(session, assessed, description="Hole in wall")
    [line] = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(issue.id, group=None, task="L-DRYWALL", qty="1", unit="each", note="patch kit"),
    )
    assert "unit_mismatch" in line.flags
    assert line.procurement_needed is True


def test_fallback_shortfall_flagged(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    items = [i for i in ref.catalog.active(TODAY) if i.sku not in {"PNT-001", "PNT-003"}]
    small = Reference(catalog=Catalog(items), labor=ref.labor, tier_rules=ref.tier_rules)
    issue = _issue(session, assessed)
    [line] = _plan(session, assessed, settings, small, model_override, _line(issue.id))
    assert line.primary_sku == "PNT-002"
    assert line.fallback_skus == []
    assert line.fallback_shortfall == 2
    assert "fallback_shortfall" in line.flags


def test_unknown_issue_id_dropped_and_skipped_issue_gets_placeholder(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    planned = _issue(session, assessed)
    skipped = _issue(
        session,
        assessed,
        category="plumbing",
        description="Main shutoff seized",
        severity=Severity.SYSTEM_LEVEL,
        est_quantity=Decimal("1"),
        quantity_unit="each",
        confirmed_quantity=Decimal("2"),
    )
    lines = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(planned.id),
        _line("00000000-0000-4000-8000-000000000000"),
    )
    assert {ln.issue_id for ln in lines} == {planned.id, skipped.id}
    assert len(_lines_for(session, assessed)) == 2

    [placeholder] = [ln for ln in lines if ln.issue_id == skipped.id]
    assert placeholder.procurement_needed is True
    assert placeholder.flags == ["not_planned_by_agent"]
    assert placeholder.tier == Tier.HIGH.value  # system-level floor
    assert placeholder.measured_qty == Decimal("2")  # confirmed quantity wins over the estimate
    assert placeholder.qty_unit == "each"
    assert placeholder.total == Decimal("0")
    assert placeholder.description == "Main shutoff seized"


def test_issue_from_another_unit_is_dropped(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    other = Unit(code="U-OTHER", label="Other unit", stage=Stage.ASSESSED.value)
    session.add(other)
    session.flush()
    foreign = _issue(session, other)
    own = _issue(session, assessed)

    lines = _plan(
        session, assessed, settings, ref, model_override, _line(own.id), _line(foreign.id)
    )

    assert [ln.issue_id for ln in lines] == [own.id]
    assert _lines_for(session, other) == []


def test_removed_issues_are_not_planned(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    own = _issue(session, assessed)
    gone = _issue(session, assessed, description="Duplicate", removed=True)
    fake = model_override([_answer(_line(own.id), _line(gone.id))])

    lines = run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)

    assert [ln.issue_id for ln in lines] == [own.id]
    assert gone.id not in "\n".join(request_texts(fake.requests[0]))


def test_too_many_lines_for_one_issue_are_capped(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    many = [_line(issue.id, description=f"part {n}") for n in range(50)]
    lines = _plan(session, assessed, settings, ref, model_override, *many)
    assert len(lines) == planning.MAX_LINES_PER_ISSUE
    assert all("lines_capped" in ln.flags for ln in lines)


def test_quantity_past_six_decimals_is_rounded_and_tiny_quantity_dropped(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    a = _issue(session, assessed)
    b = _issue(session, assessed, description="Trim")
    lines = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(a.id, qty="420.1234567"),
        _line(b.id, group="PAINT-TRIM", task="L-PNT-TRIM", qty="0.0000001"),
    )
    by_issue = {ln.issue_id: ln for ln in lines}
    assert by_issue[a.id].measured_qty == Decimal("420.123457")
    assert by_issue[b.id].flags == ["not_planned_by_agent"]  # the 0 line was dropped


def test_rerun_replaces_proposed_lines_and_keeps_others(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    first = _plan(session, assessed, settings, ref, model_override, _line(issue.id))
    kept = ScopeLine(
        unit_id=assessed.id,
        issue_id=issue.id,
        tier="high",
        description="Approved earlier change request",
        measured_qty=Decimal("1"),
        qty_unit="each",
        materials=Decimal("0"),
        labor=Decimal("0"),
        total=Decimal("0"),
        procurement_needed=True,
        is_change_request=True,
        status="approved",
    )
    session.add(kept)
    session.flush()

    second = _plan(session, assessed, settings, ref, model_override, _line(issue.id, qty="300"))

    ids = {ln.id for ln in _lines_for(session, assessed)}
    assert first[0].id not in ids
    assert ids == {second[0].id, kept.id}


def test_stage_moves_to_planned_and_is_audited(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    pm: User,
) -> None:
    issue = _issue(session, assessed)
    model_override([_answer(_line(issue.id))])
    run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY, actor_id=pm.id)

    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED
    events = list(
        session.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == assessed.id, StageEvent.event == Event.PLANNER_RUN.value
            )
        )
    )
    assert [(e.from_stage, e.to_stage, e.actor_user_id) for e in events] == [
        ("assessed", "planned", pm.id)
    ]


def test_planning_in_wrong_stage_fails_before_the_model_is_called(
    session: Session,
    unit: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, unit)  # unit is still a draft
    fake = model_override([_answer(_line(issue.id))])
    with pytest.raises(InvalidTransition):
        run_planning(session, unit.id, settings=settings, ref=ref, today=TODAY)
    assert fake.requests == []
    assert _lines_for(session, unit) == []


def test_planning_with_no_open_issues_plans_nothing_without_the_model(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    _plan(session, assessed, settings, ref, model_override, _line(issue.id))
    issue.removed = True
    session.flush()

    fake = model_override([])
    lines = run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)

    assert lines == []
    assert fake.requests == []
    assert _lines_for(session, assessed) == []
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED


def test_planning_after_approval_is_refused_before_the_model(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    pm: User,
) -> None:
    submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    fake = model_override([])
    with pytest.raises(InvalidTransition):
        run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)
    assert fake.requests == []
    assert len(_lines_for(session, assessed)) == 3


@pytest.mark.parametrize("qty", ["-5", "0"])
def test_non_positive_quantity_is_skipped_and_the_issue_gets_a_placeholder(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    qty: str,
) -> None:
    # The schema has no ``gt=0`` (Gemini's schema can't carry it); code skips the line instead.
    issue = _issue(session, assessed)
    fake = model_override([_answer(_line(issue.id, qty=qty))])
    [line] = run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)
    assert len(fake.requests) == 1
    assert line.issue_id == issue.id
    assert line.procurement_needed and line.flags == ["not_planned_by_agent"]
    assert line.measured_qty > 0


def test_two_invalid_answers_raise_and_write_nothing(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    model_override(
        [_answer(_line(issue.id, tier="bogus")), _answer(_line(issue.id, tier="urgent"))]
    )
    with pytest.raises(AgentOutputError):
        run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)
    assert _lines_for(session, assessed) == []
    session.refresh(assessed)
    assert assessed.stage == Stage.ASSESSED


def test_plan_unit_handler_is_registered_and_plans_the_job_unit(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    model_override([_answer(_line(issue.id))])
    ctx = worker.WorkerContext(
        settings=settings,
        store=cast(Any, object()),
        ref=ref,
        notifier=MemoryNotifier(),
        today=lambda: TODAY,
    )
    job = Job(kind="plan_unit", unit_id=assessed.id)

    assert worker.HANDLERS["plan_unit"] is planning.plan_unit
    worker.HANDLERS["plan_unit"](session, job, ctx)

    assert len(_lines_for(session, assessed)) == 1
    assert session.get(Unit, assessed.id).stage == Stage.PLANNED  # type: ignore[union-attr]


def test_plan_unit_handler_needs_a_unit(settings: Settings, ref: Reference) -> None:
    ctx = worker.WorkerContext(
        settings=settings,
        store=cast(Any, object()),
        ref=ref,
        notifier=MemoryNotifier(),
        today=lambda: TODAY,
    )
    with pytest.raises(ValueError, match="unit"):
        planning.plan_unit(cast(Session, object()), Job(kind="plan_unit"), ctx)


# --- submit_scope ------------------------------------------------------------------------------


@pytest.fixture
def planned(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> Iterator[dict[str, ScopeLine]]:
    """A planned unit with a paint line, a dishwasher line and a procurement line."""
    paint = _issue(session, assessed)
    dish = _issue(
        session,
        assessed,
        category="appliance",
        description="Dishwasher leaks",
        est_quantity=Decimal("1"),
        quantity_unit="each",
    )
    odd = _issue(session, assessed, category="other", description="Custom shelving broken")
    lines = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(paint.id),
        _line(dish.id, group="APPL-DISHWASHER", task="L-APPL-INSTALL", qty="1", unit="each"),
        _line(odd.id, group=None, task=None, qty="1", unit="each", note="custom shelf"),
    )
    by_issue = {ln.issue_id: ln for ln in lines}
    by_issue[odd.id].labor_rate = Decimal("0")  # no task: submit needs a rate on the line
    session.flush()
    yield {"paint": by_issue[paint.id], "dish": by_issue[dish.id], "odd": by_issue[odd.id]}


def _select(
    *lines: ScopeLine,
    swaps: dict[str, str] | None = None,
    estimates: dict[str, Decimal] | None = None,
) -> ScopeSelection:
    return ScopeSelection(
        included_line_ids=frozenset(ln.id for ln in lines),
        swaps=swaps or {},
        estimates=estimates or {},
    )


def _approvals(s: Session, unit: Unit) -> list[Approval]:
    return list(s.scalars(select(Approval).where(Approval.unit_id == unit.id)))


def test_submit_requires_estimate_for_included_procurement_line(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    with pytest.raises(MissingEstimate):
        submit_scope(
            session,
            assessed.id,
            _select(planned["paint"], planned["odd"]),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED
    assert _approvals(session, assessed) == []

    # Excluding the procurement line needs no estimate.
    stage = submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.APPROVED
    assert planned["odd"].included is False
    assert planned["dish"].included is False
    assert planned["paint"].included is True


def test_submit_estimate_costs_procurement_line(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    odd = planned["odd"]
    submit_scope(
        session,
        assessed.id,
        _select(planned["paint"], odd, estimates={odd.id: Decimal("249.999")}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert odd.pm_estimate == Decimal("250.00")
    assert odd.materials == Decimal("250.00")
    assert odd.total == Decimal("250.00")
    [approval] = _approvals(session, assessed)
    assert approval.total == Decimal("851.00")  # 601.00 paint + 250.00 estimate
    assert approval.decision == "auto"
    assert odd.approval_id == approval.id and planned["paint"].approval_id == approval.id
    assert planned["dish"].approval_id is None


@pytest.mark.parametrize("bad", [Decimal("-1"), Decimal("NaN"), Decimal("1E+12")])
def test_submit_refuses_bad_estimate(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
    bad: Decimal,
) -> None:
    odd = planned["odd"]
    with pytest.raises(ValueError):
        submit_scope(
            session,
            assessed.id,
            _select(odd, estimates={odd.id: bad}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )


def test_submit_exactly_15000_auto_approved(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    odd = planned["odd"]
    stage = submit_scope(
        session,
        assessed.id,
        _select(odd, estimates={odd.id: Decimal("15000")}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.APPROVED
    [approval] = _approvals(session, assessed)
    assert approval.kind == "scope"
    assert approval.total == Decimal("15000.00")
    assert approval.decision == "auto"
    assert approval.requested_by == pm.id
    assert approval.decided_at is not None
    session.refresh(assessed)
    assert assessed.stage == Stage.APPROVED


def test_submit_over_needs_am_and_pending_approval(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    odd = planned["odd"]
    stage = submit_scope(
        session,
        assessed.id,
        _select(odd, estimates={odd.id: Decimal("15000.01")}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.AWAITING_AM_APPROVAL
    [approval] = _approvals(session, assessed)
    assert approval.decision == "pending"
    assert approval.total == Decimal("15000.01")
    assert approval.decided_at is None and approval.decided_by is None


def test_swap_must_be_primary_or_fallback(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    dish = planned["dish"]
    assert dish.primary_sku == "APL-002"
    assert dish.fallback_skus == ["APL-004", "APL-001"]

    for bad in ("APL-003", "PNT-001", "NOT-A-SKU"):
        with pytest.raises(ValueError, match="swap"):
            submit_scope(
                session,
                assessed.id,
                _select(dish, swaps={dish.id: bad}),
                actor_id=pm.id,
                settings=settings,
                ref=ref,
                today=TODAY,
            )
    assert dish.primary_sku == "APL-002"

    stage = submit_scope(
        session,
        assessed.id,
        _select(dish, swaps={dish.id: "APL-004"}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.APPROVED
    expected = line_cost(Decimal("1"), _item(ref, "APL-004"), ref.labor["L-APPL-INSTALL"])
    assert dish.primary_sku == "APL-004"
    assert dish.fallback_skus == ["APL-002", "APL-001"]  # the old primary stays an option
    assert dish.total == expected.total == Decimal("699.00")
    assert dish.materials == Decimal("549.00")


def test_swap_on_procurement_line_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    odd = planned["odd"]
    with pytest.raises(ValueError, match="swap"):
        submit_scope(
            session,
            assessed.id,
            _select(odd, swaps={odd.id: "APL-001"}, estimates={odd.id: Decimal("10")}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )


def test_submit_rejects_line_ids_of_another_unit(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    other = Unit(code="U-OTHER", label="Other", stage=Stage.PLANNED.value)
    session.add(other)
    session.flush()
    foreign = ScopeLine(
        unit_id=other.id,
        tier="low",
        description="Other unit line",
        measured_qty=Decimal("1"),
        qty_unit="each",
        materials=Decimal("0"),
        labor=Decimal("0"),
        total=Decimal("0"),
        procurement_needed=False,
    )
    session.add(foreign)
    session.flush()

    bad_selections = [
        _select(planned["paint"], foreign),
        _select(planned["paint"], swaps={foreign.id: "APL-001"}),
        _select(planned["paint"], estimates={foreign.id: Decimal("5")}),
        ScopeSelection(frozenset({"no-such-line"}), {}, {}),
    ]
    for selection in bad_selections:
        with pytest.raises(ValueError, match="not a proposed line"):
            submit_scope(
                session,
                assessed.id,
                selection,
                actor_id=pm.id,
                settings=settings,
                ref=ref,
                today=TODAY,
            )
    assert foreign.included is True  # untouched
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED


def test_estimate_for_priced_line_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    paint = planned["paint"]
    with pytest.raises(ValueError, match="estimate"):
        submit_scope(
            session,
            assessed.id,
            _select(paint, estimates={paint.id: Decimal("1")}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert paint.total == Decimal("601.00")


def test_submit_in_wrong_stage_writes_nothing(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    with pytest.raises(InvalidTransition):
        submit_scope(
            session,
            assessed.id,
            _select(planned["dish"]),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert planned["dish"].included is False
    assert len(_approvals(session, assessed)) == 1


# --- scope rules (TD-017: a scope QA can never check is refused) --------------------------------


def _nothing_written(s: Session, unit: Unit) -> None:
    s.refresh(unit)
    assert unit.stage == Stage.PLANNED
    assert _approvals(s, unit) == []
    events = s.scalars(select(StageEvent).where(StageEvent.unit_id == unit.id)).all()
    assert Event.SCOPE_SUBMITTED.value not in {e.event for e in events}


def test_empty_scope_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    with pytest.raises(ValueError, match="scope is empty"):
        submit_scope(
            session,
            assessed.id,
            _select(),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    _nothing_written(session, assessed)
    assert all(line.included for line in planned.values())


def test_zero_total_scope_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    odd = planned["odd"]  # procurement-needed, no labor: an estimate of 0 makes a $0 scope
    with pytest.raises(ValueError, match="scope total must be greater than 0"):
        submit_scope(
            session,
            assessed.id,
            _select(odd, estimates={odd.id: Decimal("0")}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    _nothing_written(session, assessed)
    assert odd.pm_estimate is None and odd.total == Decimal("0")
    # A $0 line is fine as part of a scope that costs something.
    stage = submit_scope(
        session,
        assessed.id,
        _select(planned["paint"], odd, estimates={odd.id: Decimal("0")}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.APPROVED


def test_planned_lines_carry_their_issues_normalised_room(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    living = _issue(session, assessed, room="living room")
    left_out = _issue(session, assessed, room="Bath 1", category="other")
    lines = _plan(session, assessed, settings, ref, model_override, _line(living.id))
    rooms = {line.issue_id: line.room for line in lines}
    assert rooms == {living.id: "Living", left_out.id: "Bath 1"}


# --- decide_am_approval ------------------------------------------------------------------------


@pytest.fixture
def awaiting(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> Approval:
    odd = planned["odd"]
    stage = submit_scope(
        session,
        assessed.id,
        _select(odd, estimates={odd.id: Decimal("20000")}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.AWAITING_AM_APPROVAL
    [approval] = _approvals(session, assessed)
    return approval


def test_am_decision_requires_role(
    session: Session,
    assessed: Unit,
    awaiting: Approval,
    pm: User,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    inactive = _user(session, "old-am@example.com", ["asset_manager"])
    inactive.active = False
    session.flush()
    for approver_id in (pm.id, inactive.id, "no-such-user"):
        with pytest.raises(PermissionError):
            decide_am_approval(
                session,
                assessed.id,
                approver_id=approver_id,
                approve=True,
                note=None,
                today=TODAY,
                settings=settings,
                ref=ref,
            )
    assert awaiting.decision == "pending"
    session.refresh(assessed)
    assert assessed.stage == Stage.AWAITING_AM_APPROVAL

    stage = decide_am_approval(
        session,
        assessed.id,
        approver_id=am.id,
        approve=True,
        note="Within budget plan",
        today=TODAY,
        settings=settings,
        ref=ref,
    )
    assert stage is Stage.APPROVED
    assert awaiting.decision == "approved"
    assert awaiting.decided_by == am.id
    assert awaiting.decided_at is not None
    assert awaiting.note == "Within budget plan"


def test_am_rejection_returns_unit_to_planned(
    session: Session,
    assessed: Unit,
    awaiting: Approval,
    am: User,
    settings: Settings,
    ref: Reference,
) -> None:
    stage = decide_am_approval(
        session,
        assessed.id,
        approver_id=am.id,
        approve=False,
        note="Too much",
        today=TODAY,
        settings=settings,
        ref=ref,
    )
    assert stage is Stage.PLANNED
    assert awaiting.decision == "rejected"
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED


def test_am_decision_without_pending_approval_raises(
    session: Session, assessed: Unit, am: User, settings: Settings, ref: Reference
) -> None:
    with pytest.raises(LookupError):
        decide_am_approval(
            session,
            assessed.id,
            approver_id=am.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=settings,
            ref=ref,
        )


# --- review follow-ups ---------------------------------------------------------------------------


def test_model_quantity_that_differs_from_the_issue_is_flagged(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    # An understated quantity lowers the total; the PM must see that it isn't the issue's.
    estimated = _issue(session, assessed)
    confirmed = _issue(
        session, assessed, description="Hall walls", confirmed_quantity=Decimal("200")
    )
    lines = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(estimated.id, qty="0.5"),
        _line(confirmed.id, qty="420"),  # the estimate, but the PM confirmed 200
    )
    by_issue = {ln.issue_id: ln for ln in lines}
    assert by_issue[estimated.id].flags == ["qty_differs_from_issue"]
    assert by_issue[confirmed.id].flags == ["qty_differs_from_issue"]


def test_model_text_is_stored_without_control_characters(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(
            issue.id,
            group=None,
            task=None,
            description="Repaint\x00 walls\n\tnow",
            note="glass\x1b[31m pane",
            unit="sq\x00_ft",
        ),
    )
    assert line.description == "Repaint walls now"
    assert line.procurement_note == "glass[31m pane"
    assert line.qty_unit == "sq_ft"


def test_model_price_and_sku_fields_are_ignored(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    issue = _issue(session, assessed)
    sneaky = _line(issue.id) | {"total": "1.00", "primary_sku": "PNT-003", "materials": "0"}
    [line] = _plan(session, assessed, settings, ref, model_override, sneaky)
    assert line.primary_sku == "PNT-002"
    assert line.total == Decimal("601.00")


def test_placeholder_tier_follows_severity_and_defaults_quantity(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    planned_issue = _issue(session, assessed)
    skipped = [
        _issue(
            session,
            assessed,
            description=f"{sev.value} issue",
            severity=sev,
            est_quantity=None,
            quantity_unit=None,
        )
        for sev in (Severity.MINOR, Severity.MODERATE, Severity.MAJOR)
    ]
    lines = _plan(session, assessed, settings, ref, model_override, _line(planned_issue.id))
    by_issue = {ln.issue_id: ln for ln in lines}
    assert [by_issue[i.id].tier for i in skipped] == ["low", "medium", "high"]
    for issue in skipped:
        assert by_issue[issue.id].measured_qty == Decimal("1")
        assert by_issue[issue.id].qty_unit == "each"


@pytest.mark.parametrize("who", ["unknown", "not_pm", "inactive", "other_units_pm"])
def test_submit_requires_the_units_active_pm(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
    am: User,
    who: str,
) -> None:
    other_pm = _user(session, "pm2@example.com", ["pm"])
    if who == "unknown":
        actor_id = "no-such-user"
    elif who == "not_pm":
        actor_id = am.id
    elif who == "inactive":
        pm.active = False
        actor_id = pm.id
    else:
        assessed.pm_user_id = pm.id
        actor_id = other_pm.id
    session.flush()

    with pytest.raises(PermissionError):
        submit_scope(
            session,
            assessed.id,
            _select(planned["dish"], swaps={planned["dish"].id: "APL-004"}),
            actor_id=actor_id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert planned["dish"].primary_sku == "APL-002"
    assert planned["paint"].included is True
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED


def test_assigned_pm_may_submit(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    assessed.pm_user_id = pm.id
    session.flush()
    stage = submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.APPROVED


# --- save_scope_draft ---------------------------------------------------------------------------


def _draft(
    s: Session, unit: Unit, selection: ScopeSelection, *, actor_id: str, ref: Reference
) -> None:
    save_scope_draft(s, unit.id, selection, actor_id=actor_id, ref=ref, today=TODAY)


def _choices(*lines: ScopeLine) -> list[tuple[bool, str | None, Decimal | None, Decimal]]:
    return [(ln.included, ln.primary_sku, ln.pm_estimate, ln.total) for ln in lines]


def test_draft_saves_include_swap_and_estimate_without_submitting(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    ref: Reference,
    pm: User,
) -> None:
    paint, dish, odd = planned["paint"], planned["dish"], planned["odd"]

    _draft(
        session,
        assessed,
        _select(dish, odd, swaps={dish.id: "APL-004"}, estimates={odd.id: Decimal("250.50")}),
        actor_id=pm.id,
        ref=ref,
    )

    session.expire_all()  # read back what was flushed
    assert assessed.stage == Stage.PLANNED
    assert _approvals(session, assessed) == []
    assert paint.included is False and dish.included is True and odd.included is True
    assert dish.primary_sku == "APL-004"
    assert dish.fallback_skus == ["APL-002", "APL-001"]
    assert dish.total == Decimal("699.00")
    assert odd.pm_estimate == Decimal("250.50")
    assert odd.materials == odd.total == Decimal("250.50")


def test_draft_needs_neither_a_line_nor_every_estimate(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    ref: Reference,
    pm: User,
) -> None:
    _draft(session, assessed, _select(planned["odd"]), actor_id=pm.id, ref=ref)
    assert planned["odd"].included is True and planned["odd"].pm_estimate is None

    _draft(session, assessed, _select(), actor_id=pm.id, ref=ref)
    assert [ln.included for ln in planned.values()] == [False, False, False]
    assert assessed.stage == Stage.PLANNED


def test_draft_with_an_invalid_swap_writes_nothing(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    ref: Reference,
    pm: User,
) -> None:
    paint, dish, odd = planned["paint"], planned["dish"], planned["odd"]
    before = _choices(paint, dish, odd)

    with pytest.raises(ValueError, match="swap"):
        _draft(
            session,
            assessed,
            _select(dish, swaps={dish.id: "PNT-001"}, estimates={odd.id: Decimal("9")}),
            actor_id=pm.id,
            ref=ref,
        )

    assert _choices(paint, dish, odd) == before


@pytest.mark.parametrize("who", ["not_pm", "other_units_pm"])
def test_draft_by_another_user_is_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    ref: Reference,
    pm: User,
    am: User,
    who: str,
) -> None:
    assessed.pm_user_id = pm.id
    actor_id = am.id if who == "not_pm" else _user(session, "pm2@example.com", ["pm"]).id
    session.flush()
    before = _choices(*planned.values())

    with pytest.raises(PermissionError):
        _draft(session, assessed, _select(planned["dish"]), actor_id=actor_id, ref=ref)

    assert _choices(*planned.values()) == before


def test_draft_after_submit_is_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    before = _choices(*planned.values())

    with pytest.raises(InvalidTransition):
        _draft(session, assessed, _select(planned["dish"]), actor_id=pm.id, ref=ref)

    assert _choices(*planned.values()) == before


@pytest.mark.parametrize("keep", [True, False], ids=["included", "excluded"])
def test_blank_estimate_clears_a_saved_one(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    ref: Reference,
    pm: User,
    keep: bool,
) -> None:
    odd = planned["odd"]
    saved = _select(odd, estimates={odd.id: Decimal("250.50")})
    _draft(session, assessed, saved, actor_id=pm.id, ref=ref)

    cleared = _select(odd) if keep else _select(planned["paint"])
    _draft(session, assessed, cleared, actor_id=pm.id, ref=ref)

    session.expire_all()
    assert odd.included is keep
    assert odd.pm_estimate is None
    assert odd.materials == Decimal("0")
    assert odd.total == odd.labor


def test_draft_re_reads_a_unit_submitted_since_the_session_first_read_it(
    tmp_path: Path, settings: Settings, ref: Reference
) -> None:
    """A draft save that loaded the unit before a submit committed must not write after it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine, lazy=True)
    with factory() as s:
        pm = _user(s, "pm@example.com", ["pm"])
        unit = Unit(code="U-RACE", label="Race", pm_user_id=pm.id)
        s.add(unit)
        s.flush()
        apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
        apply_event(s, unit.id, Event.PLANNER_RUN, actor_id=None)
        issue = _issue(s, unit)
        line = ScopeLine(
            unit_id=unit.id, issue_id=issue.id, room="Kitchen", tier="high", description="Shelf",
            measured_qty=Decimal("1"), qty_unit="each", materials=Decimal("0"),
            labor=Decimal("0"), total=Decimal("0"), procurement_needed=True, flags=[],
            fallback_skus=[], included=True, status="proposed", labor_rate=Decimal("0"),
        )  # fmt: skip
        s.add(line)
        s.commit()
        unit_id, line_id, pm_id = unit.id, line.id, pm.id

    with factory() as first:
        seen = first.get(Unit, unit_id)  # read while the unit was still planned
        assert seen is not None and seen.stage == Stage.PLANNED
        first.get(ScopeLine, line_id)
        with factory() as second:
            submit_scope(
                second,
                unit_id,
                ScopeSelection(frozenset({line_id}), {}, {line_id: Decimal("40")}),
                actor_id=pm_id,
                settings=settings,
                ref=ref,
                today=TODAY,
            )
            second.commit()

        with pytest.raises(InvalidTransition):
            save_scope_draft(
                first,
                unit_id,
                ScopeSelection(frozenset(), {}, {}),
                actor_id=pm_id,
                ref=ref,
                today=TODAY,
            )
        first.rollback()

    with factory() as s:
        stored = s.get(ScopeLine, line_id)
        assert stored is not None
        assert stored.included is True and stored.pm_estimate == Decimal("40.00")
    engine.dispose()


def test_threshold_comes_from_settings(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    low = settings.model_copy(update={"approval_threshold": Decimal("600.99")})
    stage = submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=low,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.AWAITING_AM_APPROVAL  # 601.00 > 600.99


def test_valid_swap_with_missing_estimate_changes_nothing(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    dish, odd = planned["dish"], planned["odd"]
    before = (dish.primary_sku, list(dish.fallback_skus), dish.total, dish.included, odd.included)
    with pytest.raises(MissingEstimate):
        submit_scope(
            session,
            assessed.id,
            _select(dish, odd, swaps={dish.id: "APL-004"}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    session.flush()
    session.expire_all()
    assert (dish.primary_sku, dish.fallback_skus, dish.total, dish.included, odd.included) == before


def test_non_string_line_ids_are_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    selection = ScopeSelection(frozenset({planned["paint"].id, cast(str, 7)}), {}, {})
    with pytest.raises(ValueError, match="not a proposed line"):
        submit_scope(
            session, assessed.id, selection, actor_id=pm.id, settings=settings, ref=ref, today=TODAY
        )


def test_scope_total_too_large_to_store_is_refused_before_any_write(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(planning, "MAX_SCOPE_TOTAL", Decimal("700"))
    odd = planned["odd"]
    with pytest.raises(ValueError, match="too large"):
        submit_scope(
            session,
            assessed.id,
            _select(planned["paint"], odd, estimates={odd.id: Decimal("100")}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=TODAY,
        )
    assert odd.pm_estimate is None
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED


def test_resubmit_after_rejection_clears_the_old_approval_from_excluded_lines(
    session: Session,
    assessed: Unit,
    awaiting: Approval,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
    am: User,
) -> None:
    odd = planned["odd"]
    assert odd.approval_id == awaiting.id
    decide_am_approval(
        session,
        assessed.id,
        approver_id=am.id,
        approve=False,
        note="No",
        today=TODAY,
        settings=settings,
        ref=ref,
    )

    stage = submit_scope(
        session,
        assessed.id,
        _select(planned["paint"]),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )

    assert stage is Stage.APPROVED
    assert odd.included is False
    assert odd.approval_id is None
    new = next(a for a in _approvals(session, assessed) if a.id != awaiting.id)
    assert planned["paint"].approval_id == new.id
    assert new.total == Decimal("601.00")
    assert awaiting.decision == "rejected"


# --- through the worker --------------------------------------------------------------------------


@pytest.fixture
def file_factory(tmp_path: Path) -> Iterator[Any]:
    from reno_agents.db.base import Base, make_engine, make_session_factory

    eng = make_engine(f"sqlite:///{tmp_path / 'planning.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


def _seed_job(factory: Any) -> tuple[str, str]:
    from reno_agents.db.base import utcnow
    from reno_agents.jobs.queue import enqueue

    with factory() as s:
        u = Unit(code="U-W-1", label="Worker unit")
        s.add(u)
        s.flush()
        apply_event(s, u.id, Event.ASSESSOR_RUN, actor_id=None)
        issue = _issue(s, u)
        job = enqueue(s, "plan_unit", unit_id=u.id)
        job.run_after = utcnow()
        s.commit()
        return u.id, issue.id


def test_worker_commits_planning_with_the_job(
    file_factory: Any,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    unit_id, issue_id = _seed_job(file_factory)
    model_override([_answer(_line(issue_id))])
    ctx = worker.WorkerContext(
        settings=settings,
        store=cast(Any, object()),
        ref=ref,
        notifier=MemoryNotifier(),
        today=lambda: TODAY,
    )

    assert worker.run_once(file_factory, ctx, "w1") is True

    with file_factory() as s:
        assert s.get(Unit, unit_id).stage == Stage.PLANNED  # type: ignore[union-attr]
        assert len(list(s.scalars(select(ScopeLine)))) == 1
        assert s.scalars(select(Job)).one().status == "done"


def test_worker_rolls_back_planning_when_the_model_fails(
    file_factory: Any,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    unit_id, issue_id = _seed_job(file_factory)
    model_override(["not json", "still not json"])
    ctx = worker.WorkerContext(
        settings=settings,
        store=cast(Any, object()),
        ref=ref,
        notifier=MemoryNotifier(),
        today=lambda: TODAY,
    )

    assert worker.run_once(file_factory, ctx, "w1") is True

    with file_factory() as s:
        assert s.get(Unit, unit_id).stage == Stage.ASSESSED  # type: ignore[union-attr]
        assert list(s.scalars(select(ScopeLine))) == []
        job = s.scalars(select(Job)).one()
        assert job.status == "queued" and job.attempts == 1
        assert "AgentOutputError" in (job.error or "")


# --- wave 2 merge decisions --------------------------------------------------------------------


def test_am_cannot_approve_a_scope_they_submitted(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    am: User,
) -> None:
    both = _user(session, "pm-am@example.com", ["pm", "asset_manager"])
    assessed.pm_user_id = both.id
    session.flush()
    odd = planned["odd"]
    stage = submit_scope(
        session,
        assessed.id,
        _select(odd, estimates={odd.id: Decimal("20000")}),
        actor_id=both.id,
        settings=settings,
        ref=ref,
        today=TODAY,
    )
    assert stage is Stage.AWAITING_AM_APPROVAL

    for approve in (True, False):
        with pytest.raises(PermissionError, match="own"):
            decide_am_approval(
                session,
                assessed.id,
                approver_id=both.id,
                approve=approve,
                note=None,
                today=TODAY,
                settings=settings,
                ref=ref,
            )
    [approval] = _approvals(session, assessed)
    assert approval.decision == "pending"
    session.refresh(assessed)
    assert assessed.stage == Stage.AWAITING_AM_APPROVAL

    # A different asset manager can still decide it.
    assert (
        decide_am_approval(
            session,
            assessed.id,
            approver_id=am.id,
            approve=True,
            note=None,
            today=TODAY,
            settings=settings,
            ref=ref,
        )
        is Stage.APPROVED
    )


def test_swap_to_an_item_expired_since_planning_refused(
    session: Session,
    assessed: Unit,
    planned: dict[str, ScopeLine],
    settings: Settings,
    ref: Reference,
    pm: User,
) -> None:
    dish = planned["dish"]
    assert _item(ref, "APL-004").approved_until == date(2027, 12, 31)
    with pytest.raises(ValueError, match="no longer an approved item"):
        submit_scope(
            session,
            assessed.id,
            _select(dish, swaps={dish.id: "APL-004"}),
            actor_id=pm.id,
            settings=settings,
            ref=ref,
            today=date(2028, 1, 1),
        )
    assert dish.primary_sku == "APL-002"
    session.refresh(assessed)
    assert assessed.stage == Stage.PLANNED

    # The last approved day still counts.
    stage = submit_scope(
        session,
        assessed.id,
        _select(dish, swaps={dish.id: "APL-004"}),
        actor_id=pm.id,
        settings=settings,
        ref=ref,
        today=date(2027, 12, 31),
    )
    assert stage is Stage.APPROVED
    assert dish.primary_sku == "APL-004"


# --- how a line is priced ----------------------------------------------------------------------


def _bare_line(**fields: Any) -> ScopeLine:
    values: dict[str, Any] = {
        "unit_id": "u",
        "tier": "high",
        "description": "Patch drywall",
        "measured_qty": Decimal("12"),
        "qty_unit": "sq_ft",
        "procurement_needed": False,
        "supply_install": False,
        "included": True,
    }
    return ScopeLine(**{**values, **fields})


def test_price_line_supply_install(ref: Reference) -> None:
    line = _bare_line(supply_install=True, si_price=Decimal("780"), task_code="L-PNT-WALL")

    cost = planning.price_line(line, item=None, ref=ref)

    assert (cost.purchase_qty, cost.materials, cost.labor, cost.total) == (
        None,
        Decimal("780.00"),
        Decimal("0.00"),
        Decimal("780.00"),
    )
    line.si_price = None
    with pytest.raises(MissingPrice):
        planning.price_line(line, item=None, ref=ref)


def test_price_line_override_beats_company_rate(ref: Reference) -> None:
    line = _bare_line(task_code="L-PNT-WALL", labor_rate=Decimal("4.50"))
    item = _item(ref, "PNT-001")

    assert planning.price_line(line, item=item, ref=ref).labor == Decimal("54.00")

    line.labor_rate = None  # no rate typed: the company rate for the task
    assert planning.effective_labor_rate(line, ref) == ref.labor["L-PNT-WALL"].rate
    line.task_code = None
    assert planning.effective_labor_rate(line, ref) is None


def test_reconcile_sets_source_original_and_rate(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
) -> None:
    paint = _issue(session, assessed)
    odd = _issue(session, assessed, category="other", description="Custom shelving broken")
    skipped = _issue(session, assessed, category="other", description="Loose handrail")
    _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(paint.id),
        _line(odd.id, group=None, task=None, qty="1", unit="each"),
    )
    session.expire_all()  # compare what was stored, not the objects in memory

    by_issue = {ln.issue_id: ln for ln in _lines_for(session, assessed)}

    assert by_issue[paint.id].labor_rate == ref.labor["L-PNT-WALL"].rate
    assert by_issue[odd.id].labor_rate is None
    assert by_issue[skipped.id].labor_rate is None
    for line in by_issue.values():
        assert line.source == "planner"
        assert line.edited_at is None
        assert line.labor_rate_overridden is False
        assert line.planner_original == planning.snapshot(line)
    original = by_issue[paint.id].planner_original
    assert original is not None
    assert original["measured_qty"] == "420"
    assert original["description"] == "Repaint kitchen walls"


# --- re-running the Planner keeps what people touched ------------------------------------------


def _touch(s: Session, line: ScopeLine, user: User) -> None:
    line.edited_by, line.edited_at = user.id, utcnow()
    s.flush()


def _manual(issue_id: str | None = None) -> LineEdit:
    return LineEdit(
        description="Deep clean the oven",
        room="Kitchen",
        tier="low",
        task_code=None,
        measured_qty=Decimal("1"),
        qty_unit="each",
        supply_install=True,
        sku=None,
        estimate=None,
        labor_rate=None,
        si_price=Decimal("120"),
        included=True,
        issue_id=issue_id,
    )


def test_rerun_keeps_touched_and_siblings_replans_rest(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    pm: User,
) -> None:
    a = _issue(session, assessed, description="Kitchen walls are scuffed")
    b = _issue(session, assessed, description="Hallway trim is chipped")
    first = _plan(
        session,
        assessed,
        settings,
        ref,
        model_override,
        _line(a.id, description="Repaint walls"),
        _line(a.id, description="Repaint ceiling", qty="100"),
        _line(b.id, group="PAINT-TRIM", task="L-PNT-TRIM", description="Repaint trim", qty="100"),
    )
    edited, sibling, other = first
    _touch(session, edited, pm)
    before = {ln.id: planning.snapshot(ln) for ln in (edited, sibling)}

    fake = model_override(
        [
            _answer(
                _line(a.id, description="A line nobody asked for"),
                _line(b.id, group="PAINT-TRIM", task="L-PNT-TRIM", qty="80"),
            )
        ]
    )
    new = run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)

    stored = {ln.id: ln for ln in _lines_for(session, assessed)}
    assert {i: planning.snapshot(stored[i]) for i in before} == before
    assert [ln.issue_id for ln in new] == [b.id]
    assert set(stored) == {edited.id, sibling.id, new[0].id}
    assert other.id not in stored
    sent = "".join(request_texts(fake.requests[0]))
    assert "Hallway trim is chipped" in sent
    assert "Kitchen walls are scuffed" not in sent


def test_rerun_keeps_manual_lines(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    pm: User,
) -> None:
    issue = _issue(session, assessed)
    [planned_line] = _plan(session, assessed, settings, ref, model_override, _line(issue.id))
    manual = add_line(session, assessed.id, _manual(), actor_id=pm.id, ref=ref, today=TODAY)

    new = _plan(session, assessed, settings, ref, model_override, _line(issue.id, qty="300"))

    assert {ln.id for ln in _lines_for(session, assessed)} == {manual.id, new[0].id}
    assert planned_line.id not in {ln.id for ln in _lines_for(session, assessed)}


def test_rerun_with_everything_kept_makes_no_model_call(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    pm: User,
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(session, assessed, settings, ref, model_override, _line(issue.id))
    _touch(session, line, pm)

    fake = model_override([])
    new = run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)

    assert new == []
    assert fake.requests == []
    assert [ln.id for ln in _lines_for(session, assessed)] == [line.id]
    runs = list(
        session.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == assessed.id, StageEvent.event == Event.PLANNER_RUN.value
            )
        )
    )
    assert len(runs) == 2


def test_kept_line_of_removed_issue_flagged(
    session: Session,
    assessed: Unit,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    pm: User,
) -> None:
    issue = _issue(session, assessed)
    [line] = _plan(session, assessed, settings, ref, model_override, _line(issue.id))
    _touch(session, line, pm)
    issue.removed = True
    session.flush()

    model_override([])
    run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)
    assert planning.FLAG_ISSUE_REMOVED in line.flags

    issue.removed = False  # restored: the flag goes away again
    session.flush()
    run_planning(session, assessed.id, settings=settings, ref=ref, today=TODAY)
    assert planning.FLAG_ISSUE_REMOVED not in line.flags


def test_edit_saved_while_the_planner_is_running_is_kept(
    tmp_path: Path,
    settings: Settings,
    ref: Reference,
    model_override: Callable[[list[str]], FakeLlm],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(engine)
    worker_sessions = make_session_factory(engine, lazy=True)
    web_sessions = make_session_factory(engine)
    with web_sessions() as s:
        unit = Unit(code="U-RACE", label="race")
        s.add(unit)
        s.flush()
        user = _user(s, "pm@example.com", ["pm"])
        unit.pm_user_id = user.id
        apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
        issue = _issue(s, unit)
        [line] = _plan(s, unit, settings, ref, model_override, _line(issue.id))
        s.commit()
        unit_id, issue_id, line_id, pm_id = unit.id, issue.id, line.id, user.id

    real = planning.run_with_retry

    async def leave_the_line_out_then_answer(*args: Any, **kwargs: Any) -> Any:
        with web_sessions() as other:
            nothing = ScopeSelection(frozenset(), {}, {})
            save_scope_draft(other, unit_id, nothing, actor_id=pm_id, ref=ref, today=TODAY)
            other.commit()
        return await real(*args, **kwargs)

    monkeypatch.setattr(planning, "run_with_retry", leave_the_line_out_then_answer)
    model_override([_answer(_line(issue_id, qty="300"))])
    with worker_sessions() as s:
        new = run_planning(s, unit_id, settings=settings, ref=ref, today=TODAY)
        s.commit()
        assert new == []
    with web_sessions() as s:
        [stored] = s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id))
        assert (stored.id, stored.included) == (line_id, False)
    engine.dispose()
