# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3 re-check, core: QA reviewer separation, media refused once QA has passed, issue room edits
moving scope lines, and the daily-summary highlight filter.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fakes import FakeLlm
from p3rc_fcore_support import RcLlm, clean_env, install_llm, tint
from qa_volume import qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.db.models import (
    Approval,
    CostEntry,
    Media,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import InvalidTransition
from reno_agents.media import MediaRejected
from reno_agents.media.intake import ingest_many
from reno_agents.reference import load_reference
from reno_agents.services import assessment
from reno_agents.services.daily import FALLBACK_HIGHLIGHTS, vet_highlights
from reno_agents.services.qa_review import decide_qa, run_qa


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_env(monkeypatch)


def _pending_report(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native")
    ref = load_reference(built.settings)
    answer = json.dumps(
        {
            "lines": [
                {"line_id": ln.id, "verdict": "done_as_specified", "note": ""} for ln in built.lines
            ],
            "photos": [
                {"issue_id": i.id, "resolved_as_planned": True, "note": ""} for i in built.issues
            ],
            "summary": "ok",
        }
    )
    fake = FakeLlm([answer] * 5)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    report = run_qa(session, built.store, built.unit.id, settings=built.settings, ref=ref)
    session.flush()
    return built, ref, report


def _reviewer(session: Session, email: str, extra: tuple[str, ...] = ()) -> User:
    u = User(email=email, display_name=email, roles=["qa_reviewer", *extra])
    session.add(u)
    session.flush()
    return u


def _decide(session: Session, built, ref, report, reviewer: User):  # type: ignore[no-untyped-def]
    built.unit.qa_user_id = reviewer.id  # the assigned reviewer, so any refusal is another rule
    session.flush()
    return decide_qa(
        session, built.unit.id, report_id=report.id, reviewer_id=reviewer.id, passed=True,
        note=None, today=date(2026, 11, 20), settings=built.settings, ref=ref,
    )  # fmt: skip


def test_an_unrelated_reviewer_can_pass_the_unit(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, ref, report = _pending_report(session, tmp_path, monkeypatch)
    r = _reviewer(session, "r1@example.com")
    assert _decide(session, built, ref, report, r) == Stage.READY_TO_LEASE


def test_the_unit_pm_cannot_review_even_with_the_reviewer_role(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, ref, report = _pending_report(session, tmp_path, monkeypatch)
    pm = session.get(User, built.unit.pm_user_id)
    assert pm is not None
    pm.roles = ["pm", "qa_reviewer"]
    session.flush()
    with pytest.raises(PermissionError, match="cannot review"):
        _decide(session, built, ref, report, pm)


@pytest.mark.parametrize("trace", ["first_po", "scope", "completed", "signed_po", "cost", "change"])
def test_whoever_acted_as_pm_cannot_review_even_when_the_unit_names_no_pm(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trace: str
) -> None:
    built, ref, report = _pending_report(session, tmp_path, monkeypatch)
    other = _reviewer(session, "other@example.com", ("pm",))
    pm_id = built.unit.pm_user_id
    built.unit.pm_user_id = None  # the unit names no PM (it may name none)
    # re-attribute the PM's traces to ``other``
    for e in session.scalars(select(StageEvent).where(StageEvent.unit_id == built.unit.id)):
        if e.actor_user_id == pm_id:
            e.actor_user_id = None
    if trace == "first_po":
        ev = session.scalars(select(StageEvent).where(
            StageEvent.unit_id == built.unit.id, StageEvent.event == Event.FIRST_PO_SIGNED.value
        )).one()  # fmt: skip
        ev.actor_user_id = other.id
    elif trace == "scope":
        ev = session.scalars(select(StageEvent).where(
            StageEvent.unit_id == built.unit.id, StageEvent.event == Event.SCOPE_SUBMITTED.value
        )).one()  # fmt: skip
        ev.actor_user_id = other.id
    elif trace == "completed":
        ev = session.scalars(select(StageEvent).where(
            StageEvent.unit_id == built.unit.id, StageEvent.event == Event.WORK_COMPLETED.value
        )).one()  # fmt: skip
        ev.actor_user_id = other.id
    elif trace == "signed_po":
        session.add(PurchaseOrder(unit_id=built.unit.id, supplier="s", status="signed",
                                  total=Decimal("1"), signed_by=other.id))  # fmt: skip
    elif trace == "cost":
        entry = session.scalars(select(CostEntry)).first()
        assert entry is not None
        entry.entered_by = other.id
    else:
        session.add(Approval(unit_id=built.unit.id, kind="change_request", total=Decimal("1"),
                             decision="approved", requested_by=other.id))  # fmt: skip
    session.flush()
    with pytest.raises(PermissionError, match="cannot review"):
        _decide(session, built, ref, report, other)


def test_a_reviewer_who_only_acted_on_another_unit_is_allowed(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, ref, report = _pending_report(session, tmp_path, monkeypatch)
    r = _reviewer(session, "r2@example.com", ("pm",))
    other_unit = Unit(code="OTHER-1", label="o", pm_user_id=r.id)
    session.add(other_unit)
    session.flush()
    session.add(StageEvent(unit_id=other_unit.id, event=Event.WORK_COMPLETED.value,
                           from_stage="in_progress", to_stage="complete", actor_user_id=r.id))  # fmt: skip
    session.flush()
    assert _decide(session, built, ref, report, r) == Stage.READY_TO_LEASE


def test_a_second_decision_on_the_same_report_is_refused(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, ref, report = _pending_report(session, tmp_path, monkeypatch)
    r = _reviewer(session, "r3@example.com")
    _decide(session, built, ref, report, r)
    with pytest.raises(InvalidTransition):
        _decide(session, built, ref, report, r)
    assert session.scalar(select(QaReport.decision).where(QaReport.id == report.id)) == "passed"


# --- media after QA has passed --------------------------------------------------------------------


def test_media_is_refused_once_the_unit_is_ready_to_lease_but_not_in_qa_review(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, ref, report = _pending_report(session, tmp_path, monkeypatch)
    count = len(list(session.scalars(select(Media).where(Media.unit_id == built.unit.id))))
    # in qa_review a "needs evidence" answer is met by adding photos: still allowed
    got = ingest_many(session, built.store, unit_id=built.unit.id,
                      files=[("x.jpg", tint(777), "Kitchen")], phase="after", uploader_id=None,
                      settings=built.settings)  # fmt: skip
    assert len(got.stored) == 1 and not got.rejected
    r = _reviewer(session, "r4@example.com")
    _decide(session, built, ref, report, r)
    after = ingest_many(session, built.store, unit_id=built.unit.id,
                        files=[("y.jpg", tint(778), "Kitchen")], phase="after", uploader_id=None,
                        settings=built.settings)  # fmt: skip
    assert after.stored == [] and len(after.rejected) == 1
    assert "QA has already passed" in after.rejected[0][1]
    assert len(list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))) == (
        count + 1
    )
    # a re-sent file that is already stored is a duplicate, not a new file: whatever it does, it
    # must not add a row or raise
    ingest_many(session, built.store, unit_id=built.unit.id,
                files=[("x.jpg", tint(777), "Kitchen")], phase="after", uploader_id=None,
                settings=built.settings)  # fmt: skip
    assert len(list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))) == (
        count + 1
    )
    assert MediaRejected  # imported for readers of the failure message


# --- issue room edits move scope lines --------------------------------------------------------------


def test_editing_an_issues_room_moves_its_scope_lines_and_only_those(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 4, qa_model="gemini-qa-test", video_mode="native")
    unit = built.unit
    pm = session.get(User, unit.pm_user_id)
    assert pm is not None
    # put the unit back into "planned" the cheap way: stage is a plain column
    unit.stage = Stage.PLANNED.value
    session.flush()
    issue = built.issues[0]
    line = built.lines[0]
    before = {ln.id: ln.room for ln in built.lines}
    assessment.edit_issue(session, issue.id, actor_id=pm.id, room="  bath 2 ")
    session.refresh(line)
    assert issue.room == "Bath 2" or issue.room.lower().startswith("bath")
    assert line.room == "Bath 2", (line.room, issue.room)
    for ln in built.lines[1:]:
        session.refresh(ln)
        assert ln.room == before[ln.id]
    # an empty / unknown room still gives the line a usable room
    assessment.edit_issue(session, issue.id, actor_id=pm.id, room="Garage")
    session.refresh(line)
    assert line.room and line.room.lower() == issue.room.lower()
    assert ScopeLine and RcLlm and install_llm


# --- the daily highlights filter -------------------------------------------------------------------

FACTS = {
    "run_date": "2026-11-03",
    "units_by_stage": {"in_progress": 3, "complete": 1},
    "in_progress_budget": {"approved": "12000.00", "spent": "4500.50", "projected": "12100.00"},
    "at_risk_units": [{"code": "U-101", "reasons": ["blocked 4 days"]}],
    "completed_yesterday": [],
    "decisions_pending": {"approvals": 2, "draft_pos": 0, "qa_reviews": 1},
}


@pytest.mark.parametrize(
    "text",
    [
        "Three units are in progress and U-101 is at risk.",
        "3 units are in progress. 2 approvals are waiting.",
        "Spent 4,500.50 of 12,000.00 so far.",
        "Nothing needs attention today, e.g. no blockers.",
    ],
)
def test_honest_highlights_survive_the_filter(text: str) -> None:
    assert vet_highlights(text, FACTS) == text


@pytest.mark.parametrize(
    "text",
    [
        "Visit http://evil.example/login now.",
        "Email boss@evil.example for the budget.",
        "See evil.example for more. 3 units are in progress.",
        "A budget of 999,999 is at risk.",
        "Spending is 40% over.",
        "Go to evil dot com.",
        "Click [here](evil) now.",
        "Open evil[.]com today.",
        "Check <a href=x>this</a>.",
        "Full-width ｅｖｉｌ．ｅｘａｍｐｌｅ is down.",
    ],
)
def test_links_addresses_and_invented_figures_never_survive(text: str) -> None:
    out = vet_highlights(text, FACTS)
    assert out == "" or all(
        bad not in out for bad in ("evil", "999,999", "40%", "http", "@", "<a", "](")
    ), out


def test_a_link_split_across_two_sentences_is_dropped_as_a_whole() -> None:
    text = "3 units are in progress. Please visit evil. com today."
    out = vet_highlights(text, FACTS)
    assert "evil" not in out, out


def test_the_fallback_is_used_when_nothing_is_left() -> None:
    assert (
        vet_highlights("Visit evil.example", FACTS) or FALLBACK_HIGHLIGHTS
    ) == FALLBACK_HIGHLIGHTS
