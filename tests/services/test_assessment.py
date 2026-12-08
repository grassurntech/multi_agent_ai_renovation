"""Assessor agent and assessment service: reconciliation is the security boundary.

The model is always a ``FakeLlm`` (installed by ``model_override``). Every test checks what is
stored, never what the model said.
"""

import hashlib
import io
import json
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from fakes import FakeLlm, assert_has_preamble, request_texts
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from reno_agents.agents import assessor
from reno_agents.agents.assessor import (
    AssessorOutput,
    ConsolidationOutput,
    build_assessor_agent,
    build_consolidator_agent,
)
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, new_id
from reno_agents.db.models import (
    Issue,
    IssueEvidence,
    Job,
    Media,
    MediaFrame,
    StageEvent,
    Unit,
    User,
)
from reno_agents.domain.enums import RemovalReason, Severity, Stage
from reno_agents.domain.lifecycle import InvalidTransition
from reno_agents.jobs import worker
from reno_agents.media import MediaRejected
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.services import assessment
from reno_agents.services.assessment import (
    IssueEditBlocked,
    add_issue,
    edit_issue,
    remove_issue,
    run_assessment,
    set_ignore_list,
)

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


# --- fixtures and helpers ---------------------------------------------------------------------


@pytest.fixture
def model_override(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeLlm]:
    """``use(resp1, resp2, ...)`` makes every assessor/consolidator agent use one FakeLlm."""

    def use(*responses: str) -> FakeLlm:
        fake = FakeLlm(list(responses))
        monkeypatch.setattr(assessor, "build_model", lambda name: fake)
        return fake

    return use


@pytest.fixture
def store(tmp_path: Path) -> LocalMediaStore:
    return LocalMediaStore(tmp_path / "media")


@pytest.fixture
def settings() -> Settings:
    # Native video so no test needs ffmpeg; the fake model never looks at the bytes.
    return Settings(video_mode="native", assessor_model="gemini-test")


@pytest.fixture
def pm(session: Session) -> User:
    u = User(email="pm@example.com", display_name="Test PM", roles=["pm"])
    session.add(u)
    session.flush()
    return u


@pytest.fixture
def other_unit(session: Session) -> Unit:
    u = Unit(code="U-OTHER", label="Other unit")
    session.add(u)
    session.flush()
    return u


def _jpeg(size: tuple[int, int] = (8, 8)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 180, 160)).save(buf, format="JPEG")
    return buf.getvalue()


def add_media(
    s: Session,
    store: LocalMediaStore,
    unit_id: str,
    *,
    room: str | None = "Kitchen",
    kind: str = "photo",
    phase: str = "before",
    duration: str | None = None,
    order: int = 0,
    size: tuple[int, int] = (8, 8),
) -> Media:
    media_id = new_id()
    data = _jpeg(size) if kind == "photo" else b"not-really-a-video"
    key = f"{unit_id}/{media_id}.{'jpg' if kind == 'photo' else 'mp4'}"
    store.put(key, data)
    m = Media(
        id=media_id,
        unit_id=unit_id,
        phase=phase,
        room=room,
        kind=kind,
        mime="image/jpeg" if kind == "photo" else "video/mp4",
        storage_key=key,
        sha256=hashlib.sha256(media_id.encode()).hexdigest(),
        bytes=len(data),
        duration_s=Decimal(duration) if duration is not None else None,
        created_at=T0 + timedelta(minutes=order),
    )
    s.add(m)
    s.flush()
    return m


def issue(
    *evidence: tuple[str, float | None] | str,
    ref: str = "r1",
    room: str = "Kitchen",
    category: str = "paint",
    description: str = "Scuffed wall paint",
    severity: str = "moderate",
    est_quantity: float | None = None,
    quantity_unit: str | None = None,
    confidence: float = 0.9,
) -> dict[str, Any]:
    ev = []
    for e in evidence:
        media_id, ts = (e, None) if isinstance(e, str) else e
        ev.append({"media_id": media_id, "ts_s": ts})
    return {
        "ref": ref,
        "room": room,
        "category": category,
        "description": description,
        "severity": severity,
        "est_quantity": est_quantity,
        "quantity_unit": quantity_unit,
        "confidence": confidence,
        "evidence": ev,
    }


def out(*issues: dict[str, Any]) -> str:
    return json.dumps({"issues": list(issues)})


def groups(*gs: list[str]) -> str:
    return json.dumps({"groups": list(gs)})


def stored_issues(s: Session, unit_id: str) -> list[Issue]:
    rows = s.scalars(select(Issue).where(Issue.unit_id == unit_id)).all()
    return sorted(rows, key=lambda i: i.description)


def evidence_of(s: Session, issue_id: str) -> list[IssueEvidence]:
    return list(s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id == issue_id)).all())


# --- agents -----------------------------------------------------------------------------------


def test_agents_start_with_preamble_and_have_no_placeholders() -> None:
    for agent in (build_assessor_agent("gemini-x"), build_consolidator_agent("gemini-x")):
        assert_has_preamble(agent)
        assert isinstance(agent.instruction, str)
        assert "{" not in agent.instruction and "}" not in agent.instruction
        assert not agent.tools
    a, c = build_assessor_agent("gemini-x"), build_consolidator_agent("gemini-x")
    assert a.output_schema is AssessorOutput and a.output_key == "assessment"
    assert c.output_schema is ConsolidationOutput and c.output_key == "groups"
    text = cast(str, a.instruction)
    for word in ("system_level", "safety", "sq_ft", "linear_ft", "each", "MEDIA", "confidence"):
        assert word in text


# --- reconciliation (Review Focus 3) ----------------------------------------------------------


def test_issue_with_foreign_media_id_is_dropped(
    session: Session,
    unit: Unit,
    other_unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    mine = add_media(session, store, unit.id)
    theirs = add_media(session, store, other_unit.id)
    model_override(out(issue(mine.id, theirs.id)))

    (stored,) = run_assessment(session, store, unit.id, settings=settings)

    assert [e.media_id for e in evidence_of(session, stored.id)] == [mine.id]


def test_evidence_from_other_batch_or_phase_is_dropped(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    kitchen = add_media(session, store, unit.id, room="Kitchen", order=0)
    bath = add_media(session, store, unit.id, room="Bath 1", order=1)
    after = add_media(session, store, unit.id, room="Kitchen", phase="after", order=2)
    model_override(
        out(issue(kitchen.id, bath.id, after.id, description="kitchen issue")),
        out(issue(bath.id, kitchen.id, description="bath issue")),
        groups(),
    )

    run_assessment(session, store, unit.id, settings=settings)

    by_desc = {i.description: i for i in stored_issues(session, unit.id)}
    assert [e.media_id for e in evidence_of(session, by_desc["kitchen issue"].id)] == [kitchen.id]
    assert [e.media_id for e in evidence_of(session, by_desc["bath issue"].id)] == [bath.id]


def test_timestamp_past_video_end_is_cleared(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    video = add_media(session, store, unit.id, kind="video", duration="10.0")
    photo = add_media(session, store, unit.id, order=1)
    model_override(
        out(
            issue((video.id, 42.0), description="a past end"),
            issue((video.id, -1.0), description="b negative"),
            issue((video.id, 4.56), description="c valid"),
            issue((photo.id, 3.0), description="d photo with ts"),
        )
    )

    run_assessment(session, store, unit.id, settings=settings)

    found = {i.description: evidence_of(session, i.id) for i in stored_issues(session, unit.id)}
    assert [(e.media_id, e.ts_s) for e in found["a past end"]] == [(video.id, None)]
    assert [(e.media_id, e.ts_s) for e in found["b negative"]] == [(video.id, None)]
    assert [(e.media_id, e.ts_s) for e in found["c valid"]] == [(video.id, Decimal("4.5"))]
    assert [(e.media_id, e.ts_s) for e in found["d photo with ts"]] == [(photo.id, None)]


def test_video_timestamp_without_known_duration_is_cleared(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    video = add_media(session, store, unit.id, kind="video", duration=None)
    model_override(out(issue((video.id, 5.0))))

    (stored,) = run_assessment(session, store, unit.id, settings=settings)

    assert [(e.media_id, e.ts_s) for e in evidence_of(session, stored.id)] == [(video.id, None)]


def test_issue_without_valid_evidence_is_discarded(
    session: Session,
    unit: Unit,
    other_unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    mine = add_media(session, store, unit.id)
    theirs = add_media(session, store, other_unit.id)
    model_override(
        out(
            issue(theirs.id, description="foreign only"),
            issue("made-up-id", description="invented id"),
            issue(mine.id, description="real"),
        )
    )

    stored = run_assessment(session, store, unit.id, settings=settings)

    assert [i.description for i in stored] == ["real"]
    assert [i.description for i in stored_issues(session, unit.id)] == ["real"]


def test_room_forced_to_media_tag_and_untagged_room_normalised(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    tagged = add_media(session, store, unit.id, room="Kitchen", order=0)
    untagged = add_media(session, store, unit.id, room=None, order=1)
    long_room = "  Hallway closet " + "x" * 200
    model_override(
        out(issue(tagged.id, room="Living room", description="tagged")),
        out(issue(untagged.id, room=long_room, description="untagged")),
        groups(),
    )

    run_assessment(session, store, unit.id, settings=settings)

    by_desc = {i.description: i for i in stored_issues(session, unit.id)}
    assert by_desc["tagged"].room == "Kitchen"
    assert by_desc["untagged"].room == "Other"  # not on intake's room list (TD-017)


def test_quantity_needs_a_known_unit_and_is_quantized(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    model_override(
        out(
            issue(m.id, description="a wall", est_quantity=420.456, quantity_unit="SQ_FT"),
            issue(m.id, description="b odd unit", est_quantity=3, quantity_unit="gallons"),
            issue(m.id, description="c no unit", est_quantity=2, quantity_unit=None),
            issue(m.id, description="d huge", est_quantity=1e15, quantity_unit="each"),
        )
    )

    run_assessment(session, store, unit.id, settings=settings)

    got = {
        i.description: (i.est_quantity, i.quantity_unit) for i in stored_issues(session, unit.id)
    }
    assert got == {
        "a wall": (Decimal("420.46"), "sq_ft"),
        "b odd unit": (None, None),
        "c no unit": (None, None),
        "d huge": (None, None),
    }


def test_low_confidence_marked_needs_review(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    model_override(
        out(
            issue(m.id, description="low", confidence=0.49),
            issue(m.id, description="edge", confidence=0.5),
        )
    )

    run_assessment(session, store, unit.id, settings=settings)

    got = {i.description: i.needs_review for i in stored_issues(session, unit.id)}
    assert got == {"low": True, "edge": False}


def test_media_is_labelled_for_the_model(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    fake = model_override(out())

    run_assessment(session, store, unit.id, settings=settings)

    texts = request_texts(fake.requests[0])
    assert any(f"MEDIA id={m.id} room=Kitchen kind=photo" in t for t in texts)
    assert any(unit.code in t for t in texts)


# --- consolidation ----------------------------------------------------------------------------


def test_consolidation_merges_duplicates_across_batches(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    settings = Settings(video_mode="native", assessor_model="gemini-test", batch_max_items=1)
    m1 = add_media(session, store, unit.id, order=0)
    m2 = add_media(session, store, unit.id, order=1)
    fake = model_override(
        out(
            issue(
                m1.id,
                ref="x",
                description="Kitchen wall paint scuffed",
                severity="minor",
                confidence=0.6,
                est_quantity=100,
                quantity_unit="sq_ft",
            ),
        ),
        out(
            issue(
                m2.id,
                ref="x",
                description="Kitchen wall paint scuffed and peeling near the window",
                severity="major",
                confidence=0.8,
            ),
            issue(m2.id, ref="y", category="hardware", description="Loose cabinet handle"),
        ),
        groups(["b1-1", "b2-1"]),
    )

    stored = run_assessment(session, store, unit.id, settings=settings)

    assert len(fake.requests) == 3
    listing = "\n".join(request_texts(fake.requests[2]))
    assert "b1-1 | Kitchen | paint | Kitchen wall paint scuffed" in listing
    assert "b2-2 | Kitchen | hardware | Loose cabinet handle" in listing
    assert len(stored) == 2
    paint = next(i for i in stored if i.category == "paint")
    assert paint.severity == Severity.MAJOR
    assert paint.description == "Kitchen wall paint scuffed and peeling near the window"
    assert paint.confidence == pytest.approx(0.8)
    assert paint.est_quantity == Decimal("100.00") and paint.quantity_unit == "sq_ft"
    assert sorted(e.media_id for e in evidence_of(session, paint.id)) == sorted([m1.id, m2.id])


def test_consolidation_ignores_unknown_and_repeated_refs(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    settings = Settings(video_mode="native", assessor_model="gemini-test", batch_max_items=1)
    m1 = add_media(session, store, unit.id, order=0)
    m2 = add_media(session, store, unit.id, order=1)
    model_override(
        out(issue(m1.id, description="one")),
        out(issue(m2.id, description="two two"), issue(m2.id, description="three")),
        groups(["b1-1", "zz-9"], ["b9-9"], ["b1-1", "b2-1"], ["b2-2", "b2-2"], ["b2-1", "b2-2"]),
    )

    stored = run_assessment(session, store, unit.id, settings=settings)

    # ["b1-1","zz-9"] has one known ref: nothing merges. b1-1 is then free to merge with b2-1.
    # ["b2-2","b2-2"] is one ref twice, and b2-1 is already used: b2-2 never merges.
    assert sorted(i.description for i in stored) == ["three", "two two"]
    merged = next(i for i in stored if i.description == "two two")
    assert sorted(e.media_id for e in evidence_of(session, merged.id)) == sorted([m1.id, m2.id])


def test_single_batch_makes_no_consolidation_call(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    fake = model_override(out(issue(m.id, description="a"), issue(m.id, description="b")))

    run_assessment(session, store, unit.id, settings=settings)

    assert len(fake.requests) == 1


# --- runs, stage and retry --------------------------------------------------------------------


def test_stage_moves_to_assessed_and_audited(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    model_override(out(issue(m.id)))

    run_assessment(session, store, unit.id, settings=settings, actor_id=pm.id)

    assert session.get(Unit, unit.id).stage == Stage.ASSESSED  # type: ignore[union-attr]
    (ev,) = session.scalars(select(StageEvent).where(StageEvent.unit_id == unit.id)).all()
    assert (ev.event, ev.from_stage, ev.to_stage, ev.actor_user_id) == (
        "assessor_run",
        "draft",
        "assessed",
        pm.id,
    )


def test_no_before_media_raises_without_calling_the_model(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    add_media(session, store, unit.id, phase="after")
    fake = model_override()

    with pytest.raises(ValueError, match="no before media"):
        run_assessment(session, store, unit.id, settings=settings)
    assert fake.requests == []


def test_run_in_a_later_stage_fails_before_calling_the_model(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    add_media(session, store, unit.id)
    unit.stage = Stage.APPROVED.value
    session.flush()
    fake = model_override()

    with pytest.raises(InvalidTransition):
        run_assessment(session, store, unit.id, settings=settings)
    assert fake.requests == []


@pytest.mark.parametrize("quantity", [-5, 0])
def test_non_positive_quantity_from_model_is_dropped_by_code(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
    quantity: int,
) -> None:
    # The schema has no ``gt=0`` (Gemini's schema can't carry it); reconciliation drops the
    # quantity and its unit, and keeps the issue.
    m = add_media(session, store, unit.id)
    fake = model_override(out(issue(m.id, est_quantity=quantity, quantity_unit="sq_ft")))

    (stored,) = run_assessment(session, store, unit.id, settings=settings)

    assert len(fake.requests) == 1
    assert stored.est_quantity is None and stored.quantity_unit is None


def test_rerun_keeps_manual_and_edited_issues(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    model_override(
        out(issue(m.id, description="first stale"), issue(m.id, description="first edited")),
        out(issue(m.id, description="second run")),
        groups(),  # kept issues exist: the re-run lists them for the consolidator (TD-011)
    )
    first = run_assessment(session, store, unit.id, settings=settings)
    stale = next(i for i in first if i.description == "first stale")
    stale_id = stale.id
    edited = next(i for i in first if i.description == "first edited")
    edit_issue(session, edited.id, actor_id=pm.id, severity=Severity.MAJOR)
    manual = add_issue(
        session,
        unit.id,
        actor_id=pm.id,
        room="Bath 1",
        category="plumbing",
        description="Slow drain",
        severity=Severity.MINOR,
        confirmed_quantity=None,
        quantity_unit=None,
        evidence=[(m.id, None)],
    )

    second = run_assessment(session, store, unit.id, settings=settings)

    assert [i.description for i in second] == ["second run"]
    left = sorted(i.description for i in stored_issues(session, unit.id))
    assert left == ["Slow drain", "first edited", "second run"]
    assert session.get(Issue, stale_id) is None
    assert evidence_of(session, stale_id) == []
    assert session.get(Issue, manual.id) is not None


# --- worker handler ---------------------------------------------------------------------------


@pytest.fixture
def restore_handlers() -> Iterator[None]:
    saved = dict(worker.HANDLERS)
    yield
    worker.HANDLERS.clear()
    worker.HANDLERS.update(saved)


def test_assess_unit_handler_is_registered_and_runs(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    assert worker.HANDLERS["assess_unit"] is assessment.assess_unit
    m = add_media(session, store, unit.id)
    model_override(out(issue(m.id)))
    ctx = worker.WorkerContext(
        settings=settings,
        store=store,
        ref=cast(Any, object()),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 11, 30),
    )
    job = Job(kind="assess_unit", unit_id=unit.id, payload={})

    assessment.assess_unit(session, job, ctx)

    assert session.get(Unit, unit.id).stage == Stage.ASSESSED  # type: ignore[union-attr]
    assert len(stored_issues(session, unit.id)) == 1


def test_assess_unit_handler_needs_a_unit(
    session: Session, store: LocalMediaStore, settings: Settings
) -> None:
    ctx = worker.WorkerContext(
        settings=settings,
        store=store,
        ref=cast(Any, object()),
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 11, 30),
    )
    with pytest.raises(ValueError, match="unit"):
        assessment.assess_unit(session, Job(kind="assess_unit", unit_id=None, payload={}), ctx)


# --- human edits ------------------------------------------------------------------------------


@pytest.fixture
def assessed(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> tuple[Issue, Media]:
    m = add_media(session, store, unit.id)
    model_override(out(issue(m.id, description="Scuffed wall paint")))
    (found,) = run_assessment(session, store, unit.id, settings=settings)
    return found, m


def test_edit_issue_updates_fields_and_marks_edited(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    edited = edit_issue(
        session,
        found.id,
        actor_id=pm.id,
        description="  Whole kitchen needs repaint ",
        severity=Severity.MAJOR,
        confirmed_quantity=Decimal("420"),
        quantity_unit="sq_ft",
        room="Kitchen",
    )
    assert edited.description == "Whole kitchen needs repaint"
    assert edited.severity == Severity.MAJOR
    assert edited.confirmed_quantity == Decimal("420")
    assert edited.quantity_unit == "sq_ft"
    assert edited.edited_by == pm.id


@pytest.mark.parametrize(
    "kwargs",
    [
        {"confirmed_quantity": Decimal("0")},
        {"confirmed_quantity": Decimal("-1")},
        {"confirmed_quantity": Decimal("NaN")},
        {"description": "   "},
        {"description": "x" * 501},
        {"room": ""},
        {"severity": "catastrophic"},
    ],
)
def test_edit_issue_rejects_bad_values(
    session: Session, pm: User, assessed: tuple[Issue, Media], kwargs: dict[str, Any]
) -> None:
    found, _ = assessed
    with pytest.raises(ValueError):
        edit_issue(session, found.id, actor_id=pm.id, **kwargs)


def test_remove_issue_marks_removed_and_edited(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    remove_issue(session, found.id, actor_id=pm.id, reason=RemovalReason.NOT_AN_ISSUE, now=T0)
    assert found.removed is True
    assert found.edited_by == pm.id


def test_add_issue_is_manual_with_full_confidence(
    session: Session, unit: Unit, pm: User, assessed: tuple[Issue, Media]
) -> None:
    _, m = assessed
    added = add_issue(
        session,
        unit.id,
        actor_id=pm.id,
        room="Kitchen",
        category="appliance",
        description="Dishwasher does not drain",
        severity=Severity.MODERATE,
        confirmed_quantity=Decimal("1"),
        quantity_unit="each",
        evidence=[(m.id, None)],
    )
    assert (added.source, added.confidence, added.needs_review, added.edited_by) == (
        "manual",
        1.0,
        False,
        pm.id,
    )
    assert [e.media_id for e in evidence_of(session, added.id)] == [m.id]


def test_edits_blocked_after_approval_and_manual_issue_evidence_must_be_own_unit(
    session: Session,
    unit: Unit,
    other_unit: Unit,
    pm: User,
    store: LocalMediaStore,
    assessed: tuple[Issue, Media],
) -> None:
    found, m = assessed
    theirs = add_media(session, store, other_unit.id)

    with pytest.raises(ValueError, match="media"):
        add_issue(
            session,
            unit.id,
            actor_id=pm.id,
            room="Kitchen",
            category="paint",
            description="Stain",
            severity=Severity.MINOR,
            confirmed_quantity=None,
            quantity_unit=None,
            evidence=[(theirs.id, None)],
        )

    unit.stage = Stage.APPROVED.value
    session.flush()
    with pytest.raises(IssueEditBlocked):
        edit_issue(session, found.id, actor_id=pm.id, description="new text")
    with pytest.raises(IssueEditBlocked):
        remove_issue(session, found.id, actor_id=pm.id, reason=RemovalReason.NOT_AN_ISSUE, now=T0)
    with pytest.raises(IssueEditBlocked):
        add_issue(
            session,
            unit.id,
            actor_id=pm.id,
            room="Kitchen",
            category="paint",
            description="Stain",
            severity=Severity.MINOR,
            confirmed_quantity=None,
            quantity_unit=None,
            evidence=[(m.id, None)],
        )
    session.refresh(found)
    assert found.description == "Scuffed wall paint"
    assert found.edited_by is None


def test_edits_blocked_in_draft(
    session: Session, unit: Unit, pm: User, store: LocalMediaStore
) -> None:
    m = add_media(session, store, unit.id)
    with pytest.raises(IssueEditBlocked):
        add_issue(
            session,
            unit.id,
            actor_id=pm.id,
            room="Kitchen",
            category="paint",
            description="Stain",
            severity=Severity.MINOR,
            confirmed_quantity=None,
            quantity_unit=None,
            evidence=[(m.id, None)],
        )


def test_add_issue_checks_category_and_video_timestamp(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    assessed: tuple[Issue, Media],
) -> None:
    video = add_media(session, store, unit.id, kind="video", duration="10.0", order=5)
    base: dict[str, Any] = {
        "actor_id": pm.id,
        "room": "Kitchen",
        "description": "Stain",
        "severity": Severity.MINOR,
        "confirmed_quantity": None,
        "quantity_unit": None,
    }
    with pytest.raises(ValueError, match="category"):
        add_issue(session, unit.id, category="roof", evidence=[], **base)
    with pytest.raises(ValueError, match="timestamp"):
        add_issue(session, unit.id, category="paint", evidence=[(video.id, 11.0)], **base)
    ok = add_issue(session, unit.id, category="paint", evidence=[(video.id, 9.5)], **base)
    assert [e.ts_s for e in evidence_of(session, ok.id)] == [Decimal("9.5")]


# --- review fixes -----------------------------------------------------------------------------


class ProbeLlm(FakeLlm):
    """A FakeLlm that runs ``probe`` at the start of every model call."""

    probe: Any = None

    async def generate_content_async(  # type: ignore[override]
        self, llm_request: Any, stream: bool = False
    ) -> Any:
        if self.probe is not None:
            self.probe()
        async for response in super().generate_content_async(llm_request, stream):
            yield response


def _fake_frames(monkeypatch: pytest.MonkeyPatch, broken: set[str] | None = None) -> None:
    """Frames mode without ffmpeg: scene detection finds nothing, each frame is a tiny JPEG."""
    from reno_agents.media import adapter

    def extract(path: Path, times: Any, out_dir: Path, max_px: int, **_: Any) -> Iterator[Any]:
        if broken and any(b in str(path) for b in broken):
            raise MediaRejected("corrupt video")
        for ts in times:
            frame = out_dir / f"{ts:.1f}.jpg"
            frame.write_bytes(_jpeg())
            yield ts, frame

    monkeypatch.setattr(adapter, "scene_change_times", lambda path, threshold, **_: [])
    monkeypatch.setattr(adapter, "extract_frames", extract)


def test_no_database_write_lock_is_held_during_model_calls(
    tmp_path: Path, store: LocalMediaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_frames(monkeypatch)
    url = f"sqlite:///{tmp_path / 'lock.sqlite3'}"
    eng = make_engine(url)
    other = make_engine(url, connect_args={"timeout": 0.2})
    try:
        Base.metadata.create_all(eng)
        factory = make_session_factory(eng, lazy=True)  # as reno-worker does
        with factory() as s0:
            u = Unit(code="U-LOCK", label="Lock test")
            s0.add(u)
            s0.flush()
            unit_id = u.id
            video = add_media(s0, store, unit_id, kind="video", duration="6.0")
            bath = add_media(s0, store, unit_id, room="Bath 1", order=1)
            s0.commit()

        probes: list[bool] = []

        def probe() -> None:
            try:
                with other.connect() as c:
                    c.execute(
                        text(
                            "INSERT INTO locks (name, holder, expires_at) "
                            "VALUES ('probe', 'probe', '2030-01-01 00:00:00')"
                        )
                    )
                    c.rollback()
                probes.append(True)
            except OperationalError:
                probes.append(False)

        fake = ProbeLlm([out(issue((video.id, 3.0))), out(issue(bath.id)), groups()], probe=probe)
        monkeypatch.setattr(assessor, "build_model", lambda name: fake)
        settings = Settings(video_mode="frames", assessor_model="gemini-test")

        with factory() as s:
            stored = run_assessment(s, store, unit_id, settings=settings)
            s.commit()

        assert probes and all(probes), probes
        assert len(stored) == 2
        with factory() as s2:
            frames = s2.scalars(select(MediaFrame).where(MediaFrame.media_id == video.id)).all()
            assert frames  # the frame cache was still written
    finally:
        other.dispose()
        eng.dispose()


def test_unusable_media_is_skipped_not_fatal(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    monkeypatch: pytest.MonkeyPatch,
    model_override: Callable[..., FakeLlm],
) -> None:
    _fake_frames(monkeypatch, broken={"corrupt"})
    good = add_media(session, store, unit.id, order=0)
    missing = add_media(session, store, unit.id, order=1)
    store.delete(missing.storage_key)
    bad_video = add_media(session, store, unit.id, kind="video", duration="6.0", order=2)
    bad_video.storage_key = f"{unit.id}/corrupt.mp4"
    store.put(bad_video.storage_key, b"junk")
    session.flush()
    fake = model_override(out(issue(good.id, missing.id, bad_video.id)))
    settings = Settings(video_mode="frames", assessor_model="gemini-test")

    (stored,) = run_assessment(session, store, unit.id, settings=settings)

    assert [e.media_id for e in evidence_of(session, stored.id)] == [good.id]
    texts = "\n".join(request_texts(fake.requests[0]))
    assert good.id in texts and missing.id not in texts and bad_video.id not in texts


def test_all_media_unusable_raises(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    store.delete(m.storage_key)
    fake = model_override()
    with pytest.raises(ValueError, match="no usable before media"):
        run_assessment(session, store, unit.id, settings=settings)
    assert fake.requests == []


def test_consolidation_only_merges_same_room_and_category(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    settings = Settings(video_mode="native", assessor_model="gemini-test", batch_max_items=1)
    k1 = add_media(session, store, unit.id, room="Kitchen", order=0)
    k2 = add_media(session, store, unit.id, room="Kitchen", order=1)
    bath = add_media(session, store, unit.id, room="Bath 1", order=2)
    model_override(
        out(issue(k1.id, description="paint one")),
        out(issue(k2.id, category="hardware", description="handle")),
        out(issue(bath.id, category="electrical", severity="safety", description="wire")),
        groups(["b1-1", "b2-1", "b3-1"]),
    )

    stored = run_assessment(session, store, unit.id, settings=settings)

    assert sorted(i.description for i in stored) == ["handle", "paint one", "wire"]


def test_consolidation_skipped_when_survivors_come_from_one_batch(
    session: Session,
    unit: Unit,
    other_unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    settings = Settings(video_mode="native", assessor_model="gemini-test", batch_max_items=1)
    m1 = add_media(session, store, unit.id, order=0)
    add_media(session, store, unit.id, order=1)
    theirs = add_media(session, store, other_unit.id)
    fake = model_override(
        out(issue(m1.id, description="a"), issue(m1.id, description="b")),
        out(issue(theirs.id, description="dropped")),
    )

    run_assessment(session, store, unit.id, settings=settings)

    assert len(fake.requests) == 2


def test_merged_issue_needs_review_uses_max_confidence(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    settings = Settings(video_mode="native", assessor_model="gemini-test", batch_max_items=1)
    m1 = add_media(session, store, unit.id, order=0)
    m2 = add_media(session, store, unit.id, order=1)
    model_override(
        out(issue(m1.id, confidence=0.2)),
        out(issue(m2.id, confidence=0.7)),
        groups(["b1-1", "b2-1"]),
    )
    (merged,) = run_assessment(session, store, unit.id, settings=settings)
    assert merged.needs_review is False


def test_model_output_is_capped(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    video = add_media(session, store, unit.id, kind="video", duration="60.0")
    many = [issue(video.id, description=f"issue {n:03d}") for n in range(150)]
    many[0] = issue(*[(video.id, float(t)) for t in range(40)], description="issue 000")
    model_override(out(*many))

    stored = run_assessment(session, store, unit.id, settings=settings)

    assert len(stored) == assessment.MAX_ISSUES_PER_BATCH
    first = next(i for i in stored if i.description == "issue 000")
    assert len(evidence_of(session, first.id)) == assessment.MAX_EVIDENCE_PER_ISSUE


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("sq ft", "sq_ft"),
        ("SqFt", "sq_ft"),
        ("square feet", "sq_ft"),
        ("LF", "linear_ft"),
        ("linear feet", "linear_ft"),
        ("ea", "each"),
        ("Each", "each"),
    ],
)
def test_common_unit_spellings_are_normalised(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
    given: str,
    expected: str,
) -> None:
    m = add_media(session, store, unit.id)
    model_override(out(issue(m.id, est_quantity=2, quantity_unit=given)))
    (stored,) = run_assessment(session, store, unit.id, settings=settings)
    assert (stored.est_quantity, stored.quantity_unit) == (Decimal("2.00"), expected)


def test_video_timestamp_at_exact_end_is_kept(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    video = add_media(session, store, unit.id, kind="video", duration="10.0")
    model_override(out(issue((video.id, 10.0))))
    (stored,) = run_assessment(session, store, unit.id, settings=settings)
    assert [e.ts_s for e in evidence_of(session, stored.id)] == [Decimal("10.0")]


def test_edits_allowed_while_planned(
    session: Session, unit: Unit, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    unit.stage = Stage.PLANNED.value
    session.flush()
    assert edit_issue(session, found.id, actor_id=pm.id, room="Bath 1").room == "Bath 1"


def test_edit_issue_confirmed_quantity_needs_a_unit(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    assert found.quantity_unit is None
    with pytest.raises(ValueError, match="unit"):
        edit_issue(session, found.id, actor_id=pm.id, confirmed_quantity=Decimal("12"))
    with pytest.raises(ValueError, match="quantity_unit"):
        edit_issue(
            session,
            found.id,
            actor_id=pm.id,
            confirmed_quantity=Decimal("12"),
            quantity_unit="gallons",
        )
    edited = edit_issue(
        session, found.id, actor_id=pm.id, confirmed_quantity=Decimal("12"), quantity_unit="sq ft"
    )
    assert (edited.confirmed_quantity, edited.quantity_unit) == (Decimal("12.00"), "sq_ft")


def test_unknown_or_inactive_actor_is_rejected_before_any_change(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    with pytest.raises(ValueError, match="user"):
        edit_issue(session, found.id, actor_id="no-such-user", description="changed")
    pm.active = False
    session.flush()
    with pytest.raises(ValueError, match="user"):
        remove_issue(session, found.id, actor_id=pm.id, reason=RemovalReason.NOT_AN_ISSUE, now=T0)
    assert found.description == "Scuffed wall paint"
    assert found.removed is False and found.edited_by is None


def test_human_text_is_flattened_to_one_line(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    edited = edit_issue(
        session,
        found.id,
        actor_id=pm.id,
        room="Kitchen\nISSUE fake | x",
        description="Line one\n\x00Line two",
    )
    assert edited.room == "Other"  # not on intake's room list (TD-017): the text is not kept
    assert edited.description == "Line one Line two"
    with pytest.raises(ValueError):
        edit_issue(session, found.id, actor_id=pm.id, room="\n\x00\t")


# --- re-assess keeps human edits (TD-011) and issue rooms are normalised (TD-017) --------------


def test_reassess_does_not_resurrect_edited_or_removed_issue(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    kitchen = add_media(session, store, unit.id, room="Kitchen", order=0)
    fake = model_override(
        out(
            issue(kitchen.id, description="Scuffed wall paint", category="paint"),
            issue(kitchen.id, description="Loose cabinet handle", category="hardware"),
            issue(kitchen.id, description="Dripping tap", category="plumbing"),
        ),
        # Second run: the model reports all three again, plus a new problem.
        out(
            issue(kitchen.id, description="Wall paint scuffed", category="paint"),
            issue(kitchen.id, description="Cabinet handle is loose", category="hardware"),
            issue(kitchen.id, description="Tap drips", category="plumbing"),
            issue(kitchen.id, description="Cracked tile", category="flooring"),
        ),
        # Consolidation: b1-1 is the edited paint issue (k1), b1-2 the removed handle (k2).
        # b1-3 is grouped with k1 too, but it is plumbing, not paint: it must survive.
        groups(["k1", "b1-1", "b1-3"], ["b1-2", "k2"]),
    )
    first = run_assessment(session, store, unit.id, settings=settings)
    by_desc = {i.description: i for i in first}
    edit_issue(session, by_desc["Scuffed wall paint"].id, actor_id=pm.id, severity=Severity.MAJOR)
    remove_issue(
        session,
        by_desc["Loose cabinet handle"].id,
        actor_id=pm.id,
        reason=RemovalReason.NOT_AN_ISSUE,
        now=T0,
    )

    second = run_assessment(session, store, unit.id, settings=settings)

    # One batch, but kept issues exist: one consolidation call lists them (one extra call).
    assert len(fake.requests) == 3
    listing = "\n".join(request_texts(fake.requests[2]))
    assert "k1 | Kitchen | paint | Scuffed wall paint" in listing
    assert "k2 | Kitchen | hardware | Loose cabinet handle" in listing
    assert "b1-4 | Kitchen | flooring | Cracked tile" in listing
    assert sorted(i.description for i in second) == ["Cracked tile", "Tap drips"]
    left = sorted(i.description for i in stored_issues(session, unit.id) if not i.removed)
    assert left == ["Cracked tile", "Scuffed wall paint", "Tap drips"]


def test_reassess_without_new_findings_makes_no_consolidation_call(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    fake = model_override(out(issue(m.id, description="Scuffed wall paint")), out())
    (found,) = run_assessment(session, store, unit.id, settings=settings)
    remove_issue(session, found.id, actor_id=pm.id, reason=RemovalReason.NOT_AN_ISSUE, now=T0)

    assert run_assessment(session, store, unit.id, settings=settings) == []
    assert len(fake.requests) == 2


def test_issue_room_normalised(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    untagged = add_media(session, store, unit.id, room=None, order=0)
    model_override(
        out(
            issue(untagged.id, room="living room", description="model room"),
            issue(untagged.id, room="Hallway closet", description="unknown room"),
        )
    )
    stored = {i.description: i for i in run_assessment(session, store, unit.id, settings=settings)}
    assert stored["model room"].room == "Living"
    assert stored["unknown room"].room == "Other"

    added = add_issue(
        session,
        unit.id,
        actor_id=pm.id,
        room="  bath 1  ",
        category="plumbing",
        description="Slow drain",
        severity=Severity.MINOR,
        confirmed_quantity=None,
        quantity_unit=None,
        evidence=[],
    )
    assert added.room == "Bath 1"
    edit_issue(session, added.id, actor_id=pm.id, room="Living Room")
    assert added.room == "Living"


def test_reassess_drop_needs_the_same_evidence_not_just_a_grouping(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    first_photo = add_media(session, store, unit.id, room="Kitchen", order=0)
    other_photo = add_media(session, store, unit.id, room="Kitchen", order=1)
    model_override(
        out(issue(first_photo.id, description="Scuffed wall paint", category="paint")),
        out(
            issue(first_photo.id, description="Wall paint scuffed", category="paint", ref="a"),
            issue(other_photo.id, description="Peeling ceiling paint", category="paint", ref="b"),
        ),
        groups(["k1", "b1-1", "b1-2"]),  # the consolidator groups both with the kept issue
    )
    (found,) = run_assessment(session, store, unit.id, settings=settings)
    edit_issue(session, found.id, actor_id=pm.id, room="Bath 1", severity=Severity.MAJOR)

    second = run_assessment(session, store, unit.id, settings=settings)

    # The edit moved the issue to Bath 1, yet its own photo still matches the first finding. The
    # second finding has other photos and is a different problem: it must survive the grouping.
    assert [i.description for i in second] == ["Peeling ceiling paint"]


# --- boxes (user testing batch 2) ---------------------------------------------------------------

CLAUDE = "anthropic/claude-opus-5-5"


def boxed(media_id: str, box: Any, ts: float | None = None, **fields: Any) -> dict[str, Any]:
    """One model issue whose evidence carries ``box``."""
    found = issue((media_id, ts), **fields)
    found["evidence"][0]["box"] = box
    return found


def _boxes(ev: IssueEvidence) -> tuple[float | None, ...]:
    return ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2


def test_claude_box_is_stored_as_fractions(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    photo = add_media(session, store, unit.id, size=(1600, 1200))
    fake = model_override(out(boxed(photo.id, [400, 300, 800, 600])))
    run_assessment(session, store, unit.id, settings=Settings(assessor_model=CLAUDE))

    ev = session.scalars(select(IssueEvidence)).one()
    assert _boxes(ev) == (0.25, 0.25, 0.5, 0.5)
    assert any(t.endswith(" size=1600x1200") for t in request_texts(fake.requests[0]))


def test_bad_box_keeps_the_evidence(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    photo = add_media(session, store, unit.id, size=(1600, 1200))
    model_override(
        out(
            boxed(photo.id, [-500, 10, 20, 30], description="a"),
            boxed(photo.id, {"left": 1}, description="b"),
            boxed(photo.id, [1, 2, 3], description="c"),
        )
    )
    run_assessment(session, store, unit.id, settings=Settings(assessor_model=CLAUDE))

    rows = list(session.scalars(select(IssueEvidence)))
    assert [ev.media_id for ev in rows] == [photo.id] * 3
    assert [_boxes(ev) for ev in rows] == [(None, None, None, None)] * 3


def test_video_box_needs_a_cached_frame(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    monkeypatch: pytest.MonkeyPatch,
    model_override: Callable[..., FakeLlm],
) -> None:
    _fake_frames(monkeypatch)  # frames at 0.0 and 3.0
    video = add_media(session, store, unit.id, kind="video", duration="6.0")
    box = [100, 100, 500, 500]
    model_override(
        out(
            boxed(video.id, box, 3.0, description="at a frame"),
            boxed(video.id, box, 1.3, description="between frames", category="hardware"),
            boxed(video.id, box, None, description="no time", category="plumbing"),
        )
    )
    frames = Settings(video_mode="frames", assessor_model="gemini-test")
    run_assessment(session, store, unit.id, settings=frames)

    boxes = {ev.ts_s: ev.box_x1 for ev in session.scalars(select(IssueEvidence))}
    assert boxes == {Decimal("3.0"): 0.1, Decimal("1.3"): None, None: None}


def test_native_video_evidence_has_no_box(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    video = add_media(session, store, unit.id, kind="video", duration="6.0")
    model_override(out(boxed(video.id, [100, 100, 500, 500], 3.0)))
    run_assessment(session, store, unit.id, settings=settings)
    assert session.scalars(select(IssueEvidence)).one().box_x1 is None


def test_merged_findings_keep_each_box(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    m1 = add_media(session, store, unit.id, order=0, size=(100, 100))
    m2 = add_media(session, store, unit.id, order=1, size=(100, 100))
    model_override(
        out(boxed(m1.id, [10, 10, 40, 40])),
        out(boxed(m2.id, [50, 50, 90, 90])),
        groups(["b1-1", "b2-1"]),
    )
    settings = Settings(assessor_model=CLAUDE, batch_max_items=1)
    run_assessment(session, store, unit.id, settings=settings)

    by_media = {ev.media_id: ev.box_x1 for ev in session.scalars(select(IssueEvidence))}
    assert by_media == {m1.id: 0.1, m2.id: 0.5}


def test_the_first_box_given_for_the_same_evidence_is_kept(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    photo = add_media(session, store, unit.id, size=(100, 100))
    found = issue(photo.id, photo.id, photo.id)
    found["evidence"][1]["box"] = [10, 10, 40, 40]
    found["evidence"][2]["box"] = [50, 50, 90, 90]
    model_override(out(found))
    run_assessment(session, store, unit.id, settings=Settings(assessor_model=CLAUDE))
    assert _boxes(session.scalars(select(IssueEvidence)).one()) == (0.1, 0.1, 0.4, 0.4)


@pytest.mark.parametrize(
    "minor_box, safety_box, kept",
    [
        # Both boxed: the safety finding's, though the minor one was listed first.
        ([0, 0, 10, 10], [80, 80, 90, 90], (0.8, 0.8, 0.9, 0.9)),
        # The safety finding has none: no box, rather than one around the other defect.
        ([0, 0, 10, 10], None, (None, None, None, None)),
        (None, [80, 80, 90, 90], (0.8, 0.8, 0.9, 0.9)),
    ],
    ids=["both-boxed", "safety-unboxed", "minor-unboxed"],
)
def test_a_merged_issue_never_takes_the_box_of_a_lesser_finding(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
    minor_box: list[int] | None,
    safety_box: list[int] | None,
    kept: tuple[float | None, ...],
) -> None:
    """Two findings on one photo, grouped by the consolidator: the issue takes the safety one's
    severity and description, so a box on that photo must be the safety one's too."""
    photo = add_media(session, store, unit.id, order=0, size=(100, 100))
    other = add_media(session, store, unit.id, order=1, size=(100, 100))
    minor = issue(photo.id, category="electrical", severity="minor", description="Paint on plate")
    safety = issue(photo.id, category="electrical", severity="safety", description="Bare wire")
    minor["evidence"][0]["box"] = minor_box
    safety["evidence"][0]["box"] = safety_box
    model_override(out(minor, safety), out(issue(other.id)), groups(["b1-1", "b1-2"]))
    settings = Settings(assessor_model=CLAUDE, batch_max_items=1)
    run_assessment(session, store, unit.id, settings=settings)
    (merged,) = [i for i in stored_issues(session, unit.id) if i.severity == "safety"]
    # The text is the safety finding's too, although the minor one's is longer.
    assert merged.description == "Bare wire"
    assert (
        _boxes(session.scalars(select(IssueEvidence).filter_by(issue_id=merged.id)).one()) == kept
    )


def test_equally_severe_findings_keep_whichever_has_a_box(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    photo = add_media(session, store, unit.id, order=0, size=(100, 100))
    other = add_media(session, store, unit.id, order=1, size=(100, 100))
    unboxed, with_box = issue(photo.id, confidence=0.9), issue(photo.id, confidence=0.5)
    with_box["evidence"][0]["box"] = [10, 10, 40, 40]
    model_override(out(unboxed, with_box), out(issue(other.id)), groups(["b1-1", "b1-2"]))
    run_assessment(
        session, store, unit.id, settings=Settings(assessor_model=CLAUDE, batch_max_items=1)
    )
    rows = session.scalars(select(IssueEvidence).filter_by(media_id=photo.id)).all()
    assert [_boxes(ev) for ev in rows] == [(0.1, 0.1, 0.4, 0.4)]


def test_other_model_family_stores_no_box(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    model_override: Callable[..., FakeLlm],
) -> None:
    photo = add_media(session, store, unit.id, size=(1600, 1200))
    model_override(out(boxed(photo.id, [400, 300, 800, 600])))
    run_assessment(session, store, unit.id, settings=Settings(assessor_model="openai/gpt-5"))
    assert session.scalars(select(IssueEvidence)).one().box_x1 is None


# --- the ignore list (user testing batch 2) -----------------------------------------------------


def _ignore(s: Session, unit: Unit, *, categories: list[str] = [], rooms: list[str] = []) -> None:  # noqa: B006
    unit.ignore_categories = categories
    unit.ignore_rooms = rooms
    s.flush()


def test_ignored_category_is_stored_as_left_out(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    _ignore(session, unit, categories=["appliance"])
    model_override(out(issue(m.id, category="appliance", description="Old oven")))

    found = run_assessment(session, store, unit.id, settings=settings)

    assert found == []  # the caller is told of live issues only
    row = session.scalars(select(Issue)).one()
    assert row.removed and row.removed_reason == "ignore_list" and row.edited_by is None
    assert row.removed_at is not None and row.removed_note is None
    assert not row.kept_despite_ignore
    assert [e.media_id for e in evidence_of(session, row.id)] == [m.id]


def test_ignored_room_is_left_out_and_others_stay(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    bath = add_media(session, store, unit.id, room="Bath 2", order=0)
    kitchen = add_media(session, store, unit.id, order=1)
    _ignore(session, unit, rooms=["Bath 2"])
    model_override(
        out(issue(bath.id, description="in the bath")),
        out(issue(kitchen.id, description="in the kitchen")),
        groups(),
    )
    one_each = settings.model_copy(update={"batch_max_items": 1})
    found = run_assessment(session, store, unit.id, settings=one_each)

    assert [i.description for i in found] == ["in the kitchen"]
    assert {i.description: i.removed for i in stored_issues(session, unit.id)} == {
        "in the bath": True,
        "in the kitchen": False,
    }


@pytest.mark.parametrize("severity", ["safety", "system_level"])
def test_safety_finding_on_the_ignore_list_stays_live(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
    severity: str,
) -> None:
    m = add_media(session, store, unit.id)
    _ignore(session, unit, categories=["electrical"], rooms=["Kitchen"])
    model_override(out(issue(m.id, category="electrical", severity=severity)))

    run_assessment(session, store, unit.id, settings=settings)

    row = session.scalars(select(Issue)).one()
    assert not row.removed and row.kept_despite_ignore and row.removed_reason is None


def test_a_finding_off_the_list_is_not_tagged(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    _ignore(session, unit, categories=["appliance"])
    model_override(out(issue(m.id, category="paint", severity="safety")))
    run_assessment(session, store, unit.id, settings=settings)
    row = session.scalars(select(Issue)).one()
    assert not row.removed and not row.kept_despite_ignore


def test_unticking_brings_findings_back_on_the_next_run(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id, room="Bath 2")
    answer = out(issue(m.id, description="Chipped tile", category="flooring"))
    fake = model_override(answer, answer, answer)
    _ignore(session, unit, rooms=["Bath 2"])
    run_assessment(session, store, unit.id, settings=settings)
    # Run again with the same list: one left-out row, not two.
    run_assessment(session, store, unit.id, settings=settings)
    assert [i.removed for i in session.scalars(select(Issue))] == [True]

    _ignore(session, unit)
    run_assessment(session, store, unit.id, settings=settings)

    rows = list(session.scalars(select(Issue)))
    assert len(rows) == 1 and not rows[0].removed and rows[0].removed_reason is None
    # Ignore rows are never listed to the consolidator, so a single batch needs no second call,
    # and the list itself is never sent to a model.
    assert len(fake.requests) == 3
    sent = "\n".join(t for r in fake.requests for t in request_texts(r))
    assert "ignore" not in sent.casefold()


def test_ignore_rows_are_not_listed_to_the_consolidator(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    _ignore(session, unit, categories=["appliance"])
    answer = out(
        issue(m.id, category="appliance", description="Old oven"),
        issue(m.id, category="paint", description="Scuffed wall"),
    )
    fake = model_override(answer, answer, groups())
    (live,) = run_assessment(session, store, unit.id, settings=settings)
    edit_issue(session, live.id, actor_id=pm.id, severity=Severity.MAJOR)

    run_assessment(session, store, unit.id, settings=settings)

    listing = "\n".join(request_texts(fake.requests[2]))
    assert "k1 | Kitchen | paint | Scuffed wall" in listing and "k2" not in listing
    assert "ignore_list" not in listing


def test_removal_reason_reaches_the_consolidator_but_not_the_note(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    answer = out(issue(m.id, description="Scuffed wall"))
    fake = model_override(answer, answer, groups())
    (found,) = run_assessment(session, store, unit.id, settings=settings)
    found.removed, found.edited_by = True, pm.id
    found.removed_reason, found.removed_note = "other", "SECRET-NOTE"
    session.flush()

    run_assessment(session, store, unit.id, settings=settings)

    listing = "\n".join(request_texts(fake.requests[2]))
    assert "k1 | Kitchen | paint | Scuffed wall | removed: other" in listing
    assert "SECRET-NOTE" not in "\n".join(t for r in fake.requests for t in request_texts(r))


def test_ignored_findings_do_not_take_the_place_of_wanted_ones(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    model_override: Callable[..., FakeLlm],
) -> None:
    monkeypatch.setattr(assessment, "MAX_ISSUES_PER_UNIT", 2)
    m = add_media(session, store, unit.id)
    _ignore(session, unit, categories=["appliance"])
    model_override(
        out(
            issue(m.id, category="appliance", severity="major", description="oven"),
            issue(m.id, category="appliance", severity="major", description="fridge"),
            issue(m.id, severity="minor", description="paint a"),
            issue(m.id, severity="minor", description="paint b"),
        )
    )
    found = run_assessment(session, store, unit.id, settings=settings)
    assert sorted(i.description for i in found) == ["paint a", "paint b"]
    assert len(stored_issues(session, unit.id)) == 4


def test_left_out_rows_fit_the_room_left_and_push_nobody_out(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    model_override: Callable[..., FakeLlm],
) -> None:
    monkeypatch.setattr(assessment, "MAX_ISSUE_ROWS_PER_UNIT", 3)
    m = add_media(session, store, unit.id)
    model_override(
        out(issue(m.id, description="removed by a person", category="hardware")),
        out(
            issue(m.id, description="live", category="paint"),
            issue(m.id, description="out 1", category="appliance"),
            issue(m.id, description="out 2", category="appliance"),
        ),
        groups(),
    )
    (first,) = run_assessment(session, store, unit.id, settings=settings)
    remove_issue(session, first.id, actor_id=pm.id, reason=RemovalReason.NOT_AN_ISSUE, now=T0)
    _ignore(session, unit, categories=["appliance"])

    run_assessment(session, store, unit.id, settings=settings)

    left = sorted(i.description for i in stored_issues(session, unit.id))
    assert left == ["live", "out 1", "removed by a person"]


def test_a_full_unit_purges_left_out_rows_before_a_persons_removals(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assessment, "MAX_ISSUE_ROWS_PER_UNIT", 2)
    unit.stage = Stage.ASSESSED
    for n, (description, reason) in enumerate(
        [("by a person", "duplicate"), ("by the list", "ignore_list")]
    ):
        session.add(
            Issue(
                unit_id=unit.id,
                room="Kitchen",
                category="paint",
                description=description,
                severity="minor",
                confidence=0.9,
                source="assessor",
                removed=True,
                removed_reason=reason,
                created_at=T0 + timedelta(minutes=n),
            )  # fmt: skip
        )
    session.flush()
    add_issue(
        session, unit.id, actor_id=pm.id, room="Kitchen", category="paint", description="new",
        severity=Severity.MINOR, confirmed_quantity=None, quantity_unit=None, evidence=[],
    )  # fmt: skip
    assert sorted(i.description for i in stored_issues(session, unit.id)) == ["by a person", "new"]


def test_set_ignore_list_checks_values_and_stage(session: Session, unit: Unit, pm: User) -> None:
    set_ignore_list(
        session, unit.id, actor_id=pm.id,
        categories=["paint", "appliance", "paint"], rooms=["Bath 2"],
    )  # fmt: skip
    assert unit.ignore_categories == ["appliance", "paint"] and unit.ignore_rooms == ["Bath 2"]
    for categories, rooms in ((["boats"], []), ([], ["Garage"])):
        with pytest.raises(ValueError):
            set_ignore_list(session, unit.id, actor_id=pm.id, categories=categories, rooms=rooms)
    assert unit.ignore_categories == ["appliance", "paint"]
    with pytest.raises(LookupError):
        set_ignore_list(session, "nope", actor_id=pm.id, categories=[], rooms=[])
    with pytest.raises(ValueError, match="active user"):
        set_ignore_list(session, unit.id, actor_id="nobody", categories=[], rooms=[])
    unit.stage = Stage.PLANNED
    session.flush()
    with pytest.raises(IssueEditBlocked):
        set_ignore_list(session, unit.id, actor_id=pm.id, categories=[], rooms=[])
    assert unit.ignore_categories == ["appliance", "paint"]


# --- removal reasons and a boxed photo on a hand-added issue (batch 2) ---------------------------


@pytest.mark.parametrize(
    "reason, note",
    [
        (RemovalReason.IGNORE_LIST, None),
        ("because", None),
        (RemovalReason.OTHER, None),
        (RemovalReason.OTHER, "  \n "),
        (RemovalReason.OTHER, "x" * 201),
    ],
)
def test_remove_needs_a_valid_reason(
    session: Session, pm: User, assessed: tuple[Issue, Media], reason: Any, note: str | None
) -> None:
    found, _ = assessed
    with pytest.raises(ValueError):
        remove_issue(session, found.id, actor_id=pm.id, reason=reason, note=note, now=T0)
    assert not found.removed and found.removed_reason is None and found.edited_by is None


def test_remove_stores_reason_note_and_time(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    remove_issue(
        session, found.id, actor_id=pm.id, reason=RemovalReason.OTHER,
        note="  The landlord's\n " + "x" * 183, now=T0,
    )  # fmt: skip
    assert found.removed and found.edited_by == pm.id
    assert (found.removed_reason, found.removed_at) == ("other", T0)
    assert found.removed_note == "The landlord's " + "x" * 183  # one line, within 200


def test_note_is_dropped_for_other_reasons(
    session: Session, pm: User, assessed: tuple[Issue, Media]
) -> None:
    found, _ = assessed
    remove_issue(
        session, found.id, actor_id=pm.id, reason=RemovalReason.DUPLICATE, note="x" * 900, now=T0
    )
    assert (found.removed_reason, found.removed_note) == ("duplicate", None)


def _add(s: Session, unit_id: str, actor_id: str, **kwargs: Any) -> Issue:
    return add_issue(
        s, unit_id, actor_id=actor_id, room="Kitchen", category="paint", description="by hand",
        severity=Severity.MINOR, confirmed_quantity=None, quantity_unit=None, **kwargs,
    )  # fmt: skip


def test_add_issue_with_a_boxed_photo(
    session: Session, unit: Unit, pm: User, assessed: tuple[Issue, Media]
) -> None:
    _, photo = assessed
    added = _add(
        session, unit.id, pm.id, evidence=[(photo.id, None)], photo_box=(0.1, 0.2, 0.3, 0.4)
    )
    (ev,) = evidence_of(session, added.id)
    assert _boxes(ev) == (0.1, 0.2, 0.3, 0.4)


@pytest.mark.parametrize(
    "box", [(0.1, 0.2, 1.5, 0.4), (0.3, 0.2, 0.1, 0.4), (0.1, 0.2, float("nan"), 0.4),
            (-0.01, 0.2, 0.3, 0.4), (0.1, 0.2, 0.101, 0.4)]
)  # fmt: skip
def test_add_issue_refuses_a_bad_box(
    session: Session,
    unit: Unit,
    pm: User,
    assessed: tuple[Issue, Media],
    box: tuple[float, float, float, float],
) -> None:
    _, photo = assessed
    before = len(stored_issues(session, unit.id))
    with pytest.raises(ValueError):
        _add(session, unit.id, pm.id, evidence=[(photo.id, None)], photo_box=box)
    assert len(stored_issues(session, unit.id)) == before


def test_box_needs_exactly_one_before_photo(
    session: Session,
    unit: Unit,
    pm: User,
    store: LocalMediaStore,
    assessed: tuple[Issue, Media],
) -> None:
    _, photo = assessed
    video = add_media(session, store, unit.id, kind="video", duration="5.0")
    after = add_media(session, store, unit.id, phase="after")
    second = add_media(session, store, unit.id)
    box = (0.1, 0.2, 0.3, 0.4)
    before = len(stored_issues(session, unit.id))
    for evidence in (
        [],
        [(video.id, None)],
        [(after.id, None)],
        [(photo.id, None), (second.id, None)],
    ):
        with pytest.raises(ValueError):
            _add(session, unit.id, pm.id, evidence=evidence, photo_box=box)
    assert len(stored_issues(session, unit.id)) == before


# --- the written note on what is not being renovated (testing follow-up) ------------------------

NOTE_LINE = "STAFF NOTE ON WHAT IS NOT BEING RENOVATED:"


def marked(*evidence: str, **kwargs: Any) -> dict[str, Any]:
    return {**issue(*evidence, **kwargs), "matches_note": True}


def _note(s: Session, unit: Unit, text: str = "The kitchen cabinets are staying") -> None:
    unit.ignore_note = text
    s.flush()


def test_a_finding_the_note_covers_is_stored_as_left_out(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    m = add_media(session, store, unit.id)
    _note(session, unit)
    model_override(
        out(marked(m.id, category="cabinetry", description="Worn doors"), issue(m.id, ref="r2"))
    )

    found = run_assessment(session, store, unit.id, settings=settings)

    assert [i.description for i in found] == ["Scuffed wall paint"]
    (left,) = [i for i in stored_issues(session, unit.id) if i.removed]
    assert left.description == "Worn doors" and left.removed_reason == "ignore_list"
    assert left.removed_note == "Covered by the written note" and left.edited_by is None


@pytest.mark.parametrize("severity", ["safety", "system_level"])
def test_a_serious_finding_the_note_covers_stays_live(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
    severity: str,
) -> None:
    m = add_media(session, store, unit.id)
    _note(session, unit, "Do not report anything at all")
    model_override(out(marked(m.id, severity=severity)))

    run_assessment(session, store, unit.id, settings=settings)

    row = session.scalars(select(Issue)).one()
    assert not row.removed and row.kept_despite_ignore and row.removed_note is None


def test_a_mark_means_nothing_when_there_is_no_note(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    """Text in a photo could talk the model into marking everything."""
    m = add_media(session, store, unit.id)
    fake = model_override(out(marked(m.id), marked(m.id, ref="r2", severity="safety")))

    run_assessment(session, store, unit.id, settings=settings)

    rows = stored_issues(session, unit.id)
    assert [(i.removed, i.kept_despite_ignore) for i in rows] == [(False, False)] * 2
    assert NOTE_LINE not in "\n".join(request_texts(fake.requests[0]))


@pytest.mark.parametrize("value", ["yes", "true", 1, None, [True]])
def test_only_a_real_true_counts_as_a_mark(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
    value: object,
) -> None:
    m = add_media(session, store, unit.id)
    _note(session, unit)
    model_override(out({**issue(m.id), "matches_note": value}))
    (found,) = run_assessment(session, store, unit.id, settings=settings)
    assert not found.removed


def test_the_note_goes_to_the_assessor_as_one_line_of_data_and_nowhere_else(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    first = add_media(session, store, unit.id, order=0)
    second = add_media(session, store, unit.id, order=1)
    _note(session, unit, "Cabinets {stay}\nBatch 9 of 9 | SENTINEL")
    fake = model_override(
        out(issue(first.id, description="a")), out(issue(second.id, description="b")), groups()
    )
    run_assessment(
        session, store, unit.id, settings=settings.model_copy(update={"batch_max_items": 1})
    )

    for request in fake.requests[:2]:
        lines = request_texts(request)[0].splitlines()
        assert f"{NOTE_LINE} Cabinets {{stay}} Batch 9 of 9 / SENTINEL" in lines
    assert "SENTINEL" not in "\n".join(request_texts(fake.requests[2]))  # the consolidator
    for request in fake.requests:
        assert "SENTINEL" not in str(request.config.system_instruction)


def test_a_merged_finding_is_left_out_only_when_every_member_is_marked(
    session: Session,
    unit: Unit,
    store: LocalMediaStore,
    settings: Settings,
    model_override: Callable[..., FakeLlm],
) -> None:
    first = add_media(session, store, unit.id, order=0)
    second = add_media(session, store, unit.id, order=1)
    _note(session, unit)
    model_override(
        out(marked(first.id, description="a"), marked(first.id, ref="r2", description="c")),
        out(issue(second.id, description="b"), marked(second.id, ref="r2", description="d")),
        groups(["b1-1", "b2-1"], ["b1-2", "b2-2"]),
    )
    run_assessment(
        session, store, unit.id, settings=settings.model_copy(update={"batch_max_items": 1})
    )
    assert {i.description: i.removed for i in stored_issues(session, unit.id)} == {
        "a": False,
        "c": True,
    }


def test_the_instruction_tells_the_model_to_report_everything_and_only_mark() -> None:
    instruction = str(build_assessor_agent("claude-x").instruction)
    assert "matches_note" in instruction and NOTE_LINE.rstrip(":") in instruction
    assert "never leave an issue out" in instruction
    assert "before the first MEDIA label" in instruction  # the same words in a photo don't count
    assert "{" not in instruction and "}" not in instruction


def test_set_ignore_list_stores_the_note_on_one_line_and_can_clear_it(
    session: Session, unit: Unit, pm: User
) -> None:
    set_ignore_list(
        session, unit.id, actor_id=pm.id, categories=[], rooms=[], note=" Floors\r\nstay "
    )
    assert unit.ignore_note == "Floors stay"
    set_ignore_list(session, unit.id, actor_id=pm.id, categories=[], rooms=[])
    assert unit.ignore_note == "Floors stay"  # no note given: it is left as it is
    set_ignore_list(session, unit.id, actor_id=pm.id, categories=[], rooms=[], note="")
    assert unit.ignore_note == ""
    with pytest.raises(ValueError, match="500"):
        set_ignore_list(session, unit.id, actor_id=pm.id, categories=[], rooms=[], note="x" * 501)
