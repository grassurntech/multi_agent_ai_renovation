"""P3 functional QA (core): two people act on the same unit at once, on SQLite (Review Focus 2).

SQLite is the default database (ARCHITECTURE.md). ``SELECT … FOR UPDATE`` is a no-op there, and
pysqlite only begins a transaction at the first write, so a service that reads, decides and then
writes can act on a state another request has already changed. Each test runs two real sessions
on one file database in two threads: A writes and holds its transaction open; B reads and decides
while A holds it; then A commits and B's write goes through.
"""

import os
import threading
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import QaReport, StageEvent, Unit, User
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import InvalidTransition
from reno_agents.reference import load_reference
from reno_agents.services.qa_review import decide_qa, request_qa_rerun
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 1)
HOLD_S = 1.5  # well inside SQLite's 5 s busy timeout, well over B's reads on a slow machine


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'race.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng)
    eng.dispose()


def _race(
    factory: sessionmaker[Session],
    first: Callable[[Session], Any],
    second: Callable[[Session], Any],
) -> list[BaseException | None]:
    """Run ``first`` (holds its write for ``HOLD_S``) and ``second`` (starts once ``first`` has
    written), each in its own session and thread. Returns each one's exception or ``None``."""
    wrote = threading.Event()
    results: list[BaseException | None] = [None, None]

    def run_first() -> None:
        try:
            with factory() as s:
                first(s)
                s.flush()
                wrote.set()
                threading.Event().wait(HOLD_S)
                s.commit()
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            results[0] = exc
            wrote.set()

    def run_second() -> None:
        wrote.wait(5)
        try:
            with factory() as s:
                second(s)
                s.commit()
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            results[1] = exc

    threads = [threading.Thread(target=run_first), threading.Thread(target=run_second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    return results


@pytest.fixture
def qa_unit(factory: sessionmaker[Session]) -> dict[str, str]:
    """A unit in qa_review with one pending QA report that passed (no note needed)."""
    with factory() as s:
        pm = User(email="pm@example.com", display_name="PM", roles=["pm"])
        r1 = User(email="qa1@example.com", display_name="QA 1", roles=["qa_reviewer"])
        r2 = User(email="qa2@example.com", display_name="QA 2", roles=["qa_reviewer"])
        s.add_all([pm, r1, r2])
        s.flush()
        unit = Unit(code="U-RACE", label="Race", stage=Stage.QA_REVIEW.value, pm_user_id=pm.id)
        unit.completed_on = TODAY
        s.add(unit)
        s.flush()
        s.add(
            StageEvent(
                unit_id=unit.id,
                event=Event.WORK_COMPLETED.value,
                from_stage=Stage.IN_PROGRESS.value,
                to_stage=Stage.COMPLETE.value,
                actor_user_id=pm.id,
            )
        )
        report = QaReport(
            unit_id=unit.id, result="pass", flags=[], scope_pct=Decimal("0"),
            photo_pct=Decimal("0"), budget_pct=Decimal("0"), timeline_pct=Decimal("0"),
            not_verifiable=0, photos_not_verifiable=0, not_verifiable_line_ids=[],
            budget_spent=Decimal("1"), budget_approved=Decimal("1"), planned_finish=TODAY,
            actual_finish=TODAY, line_verdicts=[], photo_results=[], summary="ok",
            model="fake", decision="pending",
        )  # fmt: skip
        s.add(report)
        s.commit()
        return {"unit": unit.id, "report": report.id, "r1": r1.id, "r2": r2.id}


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-7: on SQLite (the default database) two QA decisions on one report both "
    "apply: decide_qa's 'unit row locked first' is a no-op, so the second decides on stale state",
)
def test_two_reviewers_deciding_at_once_one_wins(
    factory: sessionmaker[Session], qa_unit: dict[str, str]
) -> None:
    settings = Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )
    ref = load_reference(settings)

    def decide(reviewer: str, passed: bool) -> Callable[[Session], Any]:
        return lambda s: decide_qa(
            s, qa_unit["unit"], report_id=qa_unit["report"], reviewer_id=qa_unit[reviewer],
            passed=passed, note="checked on site", today=TODAY, settings=settings, ref=ref,
        )  # fmt: skip

    errors = _race(factory, decide("r1", True), decide("r2", False))
    with factory() as s:
        events = [
            e.event
            for e in s.scalars(select(StageEvent).where(StageEvent.unit_id == qa_unit["unit"]))
            if e.event in (Event.QA_PASSED.value, Event.QA_FAILED.value)
        ]
        unit = s.get(Unit, qa_unit["unit"])
        report = s.get(QaReport, qa_unit["report"])
        assert unit is not None and report is not None
        stage, decision = unit.stage, report.decision
    assert errors[0] is None, errors
    # Exactly one decision; the second reviewer is told the report changed (QaChanged / 409).
    assert events == [Event.QA_PASSED.value], (events, stage, decision, errors)
    assert (stage, decision) == (Stage.READY_TO_LEASE.value, "passed")
    assert isinstance(errors[1], InvalidTransition), errors[1]


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-7: apply_event's locked re-read is a no-op on SQLite, so the same stage "
    "change applied by two requests at once is recorded twice instead of refusing the second",
)
def test_same_stage_change_twice_at_once_is_refused_once(
    factory: sessionmaker[Session], qa_unit: dict[str, str]
) -> None:
    def passed(reviewer: str) -> Callable[[Session], Any]:
        return lambda s: apply_event(
            s, qa_unit["unit"], Event.QA_PASSED, actor_id=qa_unit[reviewer]
        )

    errors = _race(factory, passed("r1"), passed("r2"))
    with factory() as s:
        events = [
            e.event
            for e in s.scalars(select(StageEvent).where(StageEvent.unit_id == qa_unit["unit"]))
            if e.event == Event.QA_PASSED.value
        ]
    assert errors[0] is None, errors
    assert len(events) == 1, (events, errors)
    assert isinstance(errors[1], InvalidTransition), errors[1]


def test_rerun_request_after_a_committed_decision_is_refused(
    factory: sessionmaker[Session], qa_unit: dict[str, str]
) -> None:
    """Sequential control for the races above: with no overlap the services do refuse."""
    with factory() as s:
        apply_event(s, qa_unit["unit"], Event.QA_PASSED, actor_id=qa_unit["r1"])
        s.commit()
    with factory() as s, pytest.raises(InvalidTransition):
        request_qa_rerun(s, qa_unit["unit"], actor_id=qa_unit["r2"])
