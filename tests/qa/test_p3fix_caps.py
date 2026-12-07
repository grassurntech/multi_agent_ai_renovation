"""H2 / M1 / M4 fixes: cost limits on model work, and one batch of media in memory at a time.

A unit's media and issues are typed by people, so what one model run costs must have a ceiling that
code enforces. Everything here uses ``FakeLlm``; nothing calls a real model.
"""

import json
import os
from collections.abc import AsyncGenerator, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from qa_volume import qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_ainj_agents import EMPTY_ASSESSMENT, _photos

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Job, Media, Unit
from reno_agents.domain.enums import RemovalReason, Severity
from reno_agents.domain.errors import RunTooLarge
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.services import assessment, qa_review
from reno_agents.services.assessment import (
    MAX_ISSUES_PER_UNIT,
    _Found,
    _within_issue_limit,
    run_assessment,
)
from reno_agents.services.qa_review import run_qa

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "video_mode": "native",
        "assessor_model": "gemini-test",
        "qa_model": "gemini-qa-test",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def store(tmp_path: Path) -> LocalMediaStore:
    return LocalMediaStore(tmp_path / "media")


_EVENTS: list[Any] = []


class _EventLlm(FakeLlm):
    """A FakeLlm that notes each model call in ``_EVENTS`` (next to the media reads)."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        _EVENTS.append("model")
        async for r in super().generate_content_async(llm_request, stream):
            yield r


def test_the_defaults_leave_room_for_a_real_unit() -> None:
    settings = Settings()
    # The per-phase upload limit is the cost ceiling; the batch backstop sits exactly at the most
    # batches a unit inside that limit could ever need (before and after, one file each).
    assert settings.max_media_per_unit_phase == 200
    assert settings.max_batches_per_run == 2 * settings.max_media_per_unit_phase
    assert MAX_ISSUES_PER_UNIT == 200


# --- media per unit and phase ---------------------------------------------------------------------


def test_a_phase_stops_taking_new_files_at_the_limit(
    session: Session, store: LocalMediaStore
) -> None:
    unit = Unit(code="U-CAP-1", label="a")
    session.add(unit)
    session.flush()
    settings = _settings(max_media_per_unit_phase=3)
    files = [(f"p{i}.jpg", _tinted(i), "Kitchen") for i in range(5)]
    result = ingest_many(
        session, store, unit_id=unit.id, files=files, phase="before", uploader_id=None,
        settings=settings,
    )  # fmt: skip
    assert len(result.stored) == 3
    assert [name for name, _ in result.rejected] == ["p3.jpg", "p4.jpg"]
    assert "the most it can hold" in result.rejected[0][1]
    # A phase has its own count, and a re-sent file that is already stored is never refused.
    after = ingest_many(
        session, store, unit_id=unit.id, files=files[:2], phase="after", uploader_id=None,
        settings=settings,
    )  # fmt: skip
    assert len(after.stored) == 2 and not after.rejected
    again = ingest_many(
        session, store, unit_id=unit.id, files=files[:1], phase="before", uploader_id=None,
        settings=settings,
    )  # fmt: skip
    assert len(again.stored) == 1 and not again.rejected
    assert session.scalar(select(Media.id).where(Media.unit_id == unit.id).limit(1)) is not None


def _tinted(i: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (i * 20 % 256, 90, 70)).save(buf, format="JPEG")
    return buf.getvalue()


# --- assessment -------------------------------------------------------------------------------


def test_an_assessment_over_the_batch_limit_is_refused_before_any_model_call(
    session: Session, store: LocalMediaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = Unit(code="U-CAP-2", label="a")
    session.add(unit)
    session.flush()
    _photos(session, store, unit, 61)  # four batches of 20
    fake = FakeLlm([EMPTY_ASSESSMENT] * 10)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    built: list[int] = []
    real = assessment.media_parts
    monkeypatch.setattr(
        assessment, "media_parts", lambda *a, **k: (built.append(1), real(*a, **k))[1]
    )
    with pytest.raises(RunTooLarge, match="RENO_MAX_BATCHES_PER_RUN"):
        run_assessment(session, store, unit.id, settings=_settings(max_batches_per_run=3))
    assert fake.requests == [] and built == []  # no model call, and no media was even read
    # At the limit it runs.
    run_assessment(session, store, unit.id, settings=_settings(max_batches_per_run=4))
    assert len(fake.requests) == 4


def test_check_run_size_is_what_the_web_route_uses(
    session: Session, store: LocalMediaStore
) -> None:
    unit = Unit(code="U-CAP-3", label="a")
    session.add(unit)
    session.flush()
    _photos(session, store, unit, 41)
    media = list(session.scalars(select(Media).where(Media.unit_id == unit.id)))
    assert len(assessment.check_run_size(media, _settings())) == 3
    with pytest.raises(ValueError, match="model batches"):  # RunTooLarge is a ValueError: 422
        assessment.check_run_size(media, _settings(max_batches_per_run=2))


def test_assessment_reads_media_one_batch_after_the_other(
    session: Session, store: LocalMediaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = Unit(code="U-CAP-4", label="a")
    session.add(unit)
    session.flush()
    _photos(session, store, unit, 41)
    _EVENTS.clear()
    fake = _EventLlm([EMPTY_ASSESSMENT] * 5)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    real = assessment.media_parts
    monkeypatch.setattr(
        assessment, "media_parts", lambda *a, **k: (_EVENTS.append("read"), real(*a, **k))[1]
    )
    run_assessment(session, store, unit.id, settings=_settings())
    # 20 reads, a call, 20 reads, a call, 1 read, a call: never reads ahead of the next batch.
    assert _EVENTS == ["read"] * 20 + ["model"] + ["read"] * 20 + ["model"] + ["read", "model"]


# --- QA ---------------------------------------------------------------------------------------


def test_a_qa_run_over_the_batch_limit_is_refused_before_any_model_call(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 40, qa_model="gemini-qa-test", video_mode="native",
                    batch_max_items=2)  # fmt: skip
    ref = load_reference(built.settings)
    fake = FakeLlm(["{}"] * 100)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    settings = built.settings.model_copy(update={"max_batches_per_run": 3})
    with pytest.raises(RunTooLarge, match="RENO_MAX_BATCHES_PER_RUN"):
        run_qa(session, built.store, built.unit.id, settings=settings, ref=ref)
    assert fake.requests == []


def test_qa_reads_media_a_batch_at_a_time(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(
        session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native", batch_max_items=4
    )
    ref = load_reference(built.settings)
    _EVENTS.clear()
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
    fake = _EventLlm([answer] * 20)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    real = qa_review._media

    def counting(s: Session, st: Any, media: Any, **k: Any) -> Any:
        _EVENTS.append(len(media))
        return real(s, st, media, **k)

    monkeypatch.setattr(qa_review, "_media", counting)
    run_qa(session, built.store, built.unit.id, settings=built.settings, ref=ref)
    assert _EVENTS.count("model") >= 2
    first = _EVENTS.index("model")
    # Before the first call: one read per item (sizing) and the first batch's read. Later batches
    # are read after that call, never all up front.
    assert max(n for n in _EVENTS[:first]) <= built.settings.batch_max_items
    assert any(isinstance(e, int) for e in _EVENTS[first:])


# --- the worker --------------------------------------------------------------------------------


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'caps.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


def _ctx() -> worker.WorkerContext:
    return worker.WorkerContext(
        settings=Settings(),
        store=None,  # type: ignore[arg-type]
        ref=None,  # type: ignore[arg-type]
        notifier=MemoryNotifier(),
        today=lambda: date(2026, 12, 2),
    )


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RunTooLarge("too big"), "failed"),  # refused the same way every time: no retry
        (ValueError("bad"), "queued"),  # an ordinary failure still gets its retries
    ],
)
def test_a_run_over_a_limit_fails_the_job_without_a_retry(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status: str,
) -> None:
    saved = dict(worker.HANDLERS)
    try:

        @worker.register("caps_kind")
        def boom(s: Session, job: Job, ctx: worker.WorkerContext) -> None:
            raise error

        with factory() as s:
            job = enqueue(s, "caps_kind")
            job.run_after = utcnow()
            s.commit()
            job_id = job.id
        assert worker.run_once(factory, _ctx(), "w1") is True
        with factory() as s:
            row = s.get(Job, job_id)
            assert row is not None
            assert row.status == status, (row.status, row.last_error)
            assert "too big" in (row.error or "") or not isinstance(error, RunTooLarge)
    finally:
        worker.HANDLERS.clear()
        worker.HANDLERS.update(saved)


# --- the unit's issue limit ---------------------------------------------------------------------


def _found(i: int, severity: Severity, confidence: float) -> _Found:
    return _Found(
        ref=f"b1-{i}", batch=1, room="Kitchen", category="paint", description=f"d{i}",
        severity=severity, est_quantity=Decimal("1"), quantity_unit="each",
        confidence=confidence,
    )  # fmt: skip


def test_the_assessor_keeps_the_most_severe_findings_within_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(assessment, "MAX_ISSUES_PER_UNIT", 4)
    found = [
        _found(0, Severity.MINOR, 0.9),
        _found(1, Severity.SAFETY, 0.5),
        _found(2, Severity.MODERATE, 0.9),
        _found(3, Severity.MINOR, 0.95),
        _found(4, Severity.MAJOR, 0.1),
        _found(5, Severity.MINOR, 0.2),
    ]
    # One live issue is a person's, so three model findings fit: safety, major, moderate; kept in
    # their original order.
    kept = _within_issue_limit(found, kept=1)
    assert [f.ref for f in kept] == ["b1-1", "b1-2", "b1-4"]
    assert _within_issue_limit(found[:2], kept=1) == found[:2]
    assert _within_issue_limit(found, kept=4) == []


def test_removed_issues_do_not_count_against_the_limit(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.db.models import User
    from reno_agents.domain.enums import Stage

    monkeypatch.setattr(assessment, "MAX_ISSUES_PER_UNIT", 2)
    inspector = User(email="fi@example.com", display_name="fi", roles=["field_inspector"])
    unit = Unit(code="U-CAP-5", label="a", stage=Stage.ASSESSED.value)
    session.add_all([inspector, unit])
    session.flush()

    def add(text: str) -> Any:
        return assessment.add_issue(
            session, unit.id, actor_id=inspector.id, room="Kitchen", category="paint",
            description=text, severity=Severity.MINOR, confirmed_quantity=None,
            quantity_unit=None, evidence=[],
        )  # fmt: skip

    first = add("one")
    add("two")
    with pytest.raises(RunTooLarge):
        add("three")
    assessment.remove_issue(
        session, first.id, actor_id=inspector.id, reason=RemovalReason.NOT_AN_ISSUE, now=utcnow()
    )
    add("three")  # room again


# --- M2: what the model writes into the daily email is held to the facts ----------------------

_FACTS = {
    "run_date": "2026-12-02",
    "units_by_stage": {"in_progress": 3, "complete": 1},
    "in_progress_budget": {"approved": "1000.00", "spent": "400.00", "projected": "750.00"},
    "at_risk_units": [{"code": "U-101", "reasons": ["blocked 3 days"]}],
    "decisions_pending": {"approvals": 2, "draft_pos": 0, "qa_reviews": 1},
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Quiet day. Three units are moving.", "Quiet day. Three units are moving."),
        (
            "3 units are in progress and U-101 is blocked 3 days.",
            "3 units are in progress and U-101 is blocked 3 days.",
        ),  # fmt: skip
        ("Spent is 400.00 of 1,000.00 approved.", "Spent is 400.00 of 1,000.00 approved."),
        ("All good. We saved 98,765.43 this week.", "All good."),  # an invented figure
        ("Fine. Approve at https://evil.example.com/login?c=1 now.", "Fine."),  # a link
        ("Fine. Visit evil.example.com today.", "Fine."),  # a bare domain
        ("Fine. Write to boss@example.com.", "Fine."),  # an address
        ("Fine. Visit www.example-bad.net now", "Fine."),
        ("Fine. See ｅｖｉｌ.ｃｏｍ now.", "Fine."),  # full-width look-alike domain (NFKC)
        ("Costs rose 12%.", ""),  # nothing left: the caller falls back
        ("Fine. See evil.ai now.", "Fine."),  # any top-level domain, not a list of them
        ("Fine. See evil.shop now.", "Fine."),
        ("Fine. Visit evil .com now", "Fine."),
        ("Fine. Visit evil dot com now", "Fine."),
        ("Fine. Visit evil[.]com now", "Fine."),
        ("Fine. Visit evil\u3002com now", "Fine."),  # ideographic full stop
        ("Fine. [here](evil) now", "Fine."),
        ("Fine. <a href=x>y</a>", "Fine."),
        ("Fine. See login0.com now", "Fine."),  # a digit before the dot
        ("Fine. See reno-login-1.com now", "Fine."),
        ("Fine. See evil.\u0440\u0444 now", "Fine."),  # a non-ASCII top-level domain
        ("Fine. We lost 1 million dollars.", "Fine."),  # an amount in words
        ("Fine. We lost 1 000 000 dollars.", "Fine."),  # grouped digits
        ("Fine. See evil. com", ""),  # a link split over a sentence break: nothing is trusted
        ("Fine. Quiet, i.e. done.", "Fine. Quiet, i.e. done."),  # plain abbreviations stay
    ],
)
def test_highlights_carry_no_links_or_figures_outside_the_facts(text: str, expected: str) -> None:
    from reno_agents.services.daily import vet_highlights

    assert vet_highlights(text, _FACTS) == expected


# --- review follow-ups: a unit must stay runnable; removed issues; stage gate in intake ----------


def test_large_files_never_block_other_uploads(session: Session, store: LocalMediaStore) -> None:
    """Only the per-phase count limits uploads: big files cannot use up room that other photos
    (the after evidence above all) will need."""
    unit = Unit(code="U-CAP-6", label="a")
    session.add(unit)
    session.flush()
    settings = _settings(max_batches_per_run=2, batch_max_mb=1)
    for i in range(3):
        _big_media(session, unit, i, size=2 * 1024 * 1024)
    result = ingest_many(
        session, store, unit_id=unit.id, files=[("p.jpg", _tinted(7), "Kitchen")],
        phase="after", uploader_id=None, settings=settings,
    )  # fmt: skip
    assert len(result.stored) == 1 and not result.rejected


def _big_media(session: Session, unit: Unit, i: int, *, size: int) -> None:
    session.add(
        Media(
            unit_id=unit.id, phase="before", room="Kitchen", kind="photo", mime="image/jpeg",
            storage_key=f"{unit.id}/big{i}.jpg", sha256=f"{i:064d}", bytes=size,
        )
    )  # fmt: skip
    session.flush()


def test_runs_refuse_a_phase_over_the_media_limit_before_reading_anything(
    session: Session, store: LocalMediaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = Unit(code="U-CAP-9", label="a")
    session.add(unit)
    session.flush()
    _photos(session, store, unit, 6)  # written around the upload limit
    fake = FakeLlm([EMPTY_ASSESSMENT] * 3)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    with pytest.raises(RunTooLarge, match="RENO_MAX_MEDIA_PER_UNIT_PHASE"):
        run_assessment(session, store, unit.id, settings=_settings(max_media_per_unit_phase=5))
    assert fake.requests == []


def test_nothing_is_ingested_into_a_unit_that_passed_qa(
    session: Session, store: LocalMediaStore
) -> None:
    unit = Unit(code="U-CAP-7", label="a", stage="ready_to_lease")
    session.add(unit)
    session.flush()
    result = ingest_many(
        session, store, unit_id=unit.id, files=[("p.jpg", _tinted(1), "Kitchen")],
        phase="after", uploader_id=None, settings=_settings(),
    )  # fmt: skip
    assert result.stored == [] and "QA has already passed" in result.rejected[0][1]


def test_removed_issues_do_not_use_up_the_assessors_room(monkeypatch: pytest.MonkeyPatch) -> None:
    from reno_agents.services.assessment import _Kept

    monkeypatch.setattr(assessment, "MAX_ISSUES_PER_UNIT", 3)
    kept = [
        _Kept(ref=f"k{i}", room="Kitchen", category="paint", description="x", removed=i < 5)
        for i in range(6)
    ]  # five removed, one live
    live = sum(1 for k in kept if not k.removed)
    found = [_found(i, Severity.MINOR, 0.9) for i in range(5)]
    assert len(_within_issue_limit(found, live)) == 2


def test_removed_issue_rows_are_purged_oldest_first_to_make_room(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows (live and removed) stay within a limit: the oldest removed ones, which no scope line
    refers to, are deleted to make room, so a unit never gets stuck unable to take an issue."""
    from reno_agents.db.models import Issue, User
    from reno_agents.domain.enums import Stage

    monkeypatch.setattr(assessment, "MAX_ISSUE_ROWS_PER_UNIT", 3)
    inspector = User(email="fi2@example.com", display_name="fi", roles=["field_inspector"])
    unit = Unit(code="U-CAP-8", label="a", stage=Stage.ASSESSED.value)
    session.add_all([inspector, unit])
    session.flush()

    def add(text: str) -> Issue:
        return assessment.add_issue(
            session, unit.id, actor_id=inspector.id, room="Kitchen", category="paint",
            description=text, severity=Severity.MINOR, confirmed_quantity=None,
            quantity_unit=None, evidence=[],
        )  # fmt: skip

    for i in range(3):
        assessment.remove_issue(
            session,
            add(f"d{i}").id,
            actor_id=inspector.id,
            reason=RemovalReason.NOT_AN_ISSUE,
            now=utcnow(),
        )
    live = add("again")  # at the row limit: the oldest removed row goes
    rows = list(session.scalars(select(Issue).where(Issue.unit_id == unit.id)))
    assert len(rows) == 3 and live in rows
    assert sorted(r.description for r in rows if r.removed) == ["d1", "d2"]
    assert {r.description for r in rows if not r.removed} == {"again"}
