"""P3 re-check adversarial QA (backend): the new cost limits, attacked from every side an insider
with a login can reach: many requests, concurrent uploads, re-assess loops, packing differences
between the upload gate and the QA planner, and what a limit leaves behind.

Everything uses ``FakeLlm`` and temp files; nothing calls a model or the network.
"""

import io
import json
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm, request_texts
from PIL import Image
from qa_volume import qa_unit
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_ainj_agents import _photos, _user

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Issue, Media, Unit
from reno_agents.domain.errors import RunTooLarge
from reno_agents.media import intake
from reno_agents.media.intake import ingest_file, ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.reference import load_reference
from reno_agents.services.assessment import (
    MAX_ISSUE_ROWS_PER_UNIT,
    MAX_ISSUES_PER_UNIT,
    add_issue,
    remove_issue,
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


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    values: dict[str, Any] = {
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "assessor_model": "gemini-test",
        "qa_model": "gemini-qa-test",
        "media_root": tmp_path / "media",
        "video_mode": "native",
    }
    values.update(kw)
    return Settings(**values)


def _jpeg(i: int) -> bytes:
    """A distinct picture per ``i`` (random pixels: no two compress to the same bytes)."""
    import random

    rng = random.Random(i)
    img = Image.new("RGB", (16, 16))
    img.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(256)])
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


# --- concurrent uploads and the per-phase cap ---------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-7: the per-phase cap (and the batch gate) is a count read with no lock, in a "
        "session that is lazy on SQLite (the upload route and the CLI). Simultaneous uploads all "
        "read the same count and all pass. The overshoot is bounded only by how many requests "
        "run at once, and there is no way to delete media afterwards."
    ),
)
def test_simultaneous_uploads_cannot_exceed_the_per_phase_cap(tmp_path: Path) -> None:
    eng = make_engine(f"sqlite:///{tmp_path / 'cap.sqlite3'}")
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng, lazy=True)
    store = LocalMediaStore(tmp_path / "media")
    settings = _settings(tmp_path, max_media_per_unit_phase=3)
    with factory() as s:
        unit = Unit(code="U-RACE", label="a")
        s.add(unit)
        s.commit()
        unit_id = unit.id
        for i in range(2):
            ingest_file(
                s, store, unit_id=unit_id, filename=f"seed{i}.jpg", data=_jpeg(i), phase="before",
                room="Kitchen", uploader_id=None, settings=settings,
            )  # fmt: skip
            s.commit()
    n = 10
    barrier = threading.Barrier(n)
    real_existing = intake._existing

    def together(*a: Any, **k: Any) -> Any:
        found = real_existing(*a, **k)
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        return found

    intake._existing = together  # type: ignore[assignment]
    results: list[str] = []

    def upload(i: int) -> None:
        with factory() as s:
            try:
                ingest_file(
                    s, store, unit_id=unit_id, filename=f"r{i}.jpg", data=_jpeg(100 + i),
                    phase="before", room="Kitchen", uploader_id=None, settings=settings,
                )  # fmt: skip
                s.commit()
                results.append("stored")
            except Exception as exc:  # noqa: BLE001
                results.append(type(exc).__name__)

    try:
        threads = [threading.Thread(target=upload, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    finally:
        intake._existing = real_existing  # type: ignore[assignment]
    with factory() as s:
        held = s.scalar(select(func.count()).select_from(Media).where(Media.unit_id == unit_id))
    eng.dispose()
    assert held <= settings.max_media_per_unit_phase, f"{held} files held; results={results}"


# --- the upload gate promises "the unit stays runnable"; does QA agree? -------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-6: the upload gate counts batches with ``media.adapter.batches`` (greedy per "
        "room), but QA packs with ``_plan_batches``/``_chunks``, which makes every part keep a "
        "share of the BEFORE photos. One room with 1 before + 20 after photos is 6 batches to "
        "the gate and 7 to QA, so every upload is accepted and the QA run is then refused "
        "(RunTooLarge). No media can be removed, so the unit stays stuck. At default limits the "
        "same gap appears in about 2.5% of random 350-400 file units (gate 21, QA 28)."
    ),
)
def test_a_unit_the_upload_gate_accepted_can_still_be_qa_reviewed(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 0, qa_model="gemini-qa-test", video_mode="native",
                    batch_max_items=4, max_batches_per_run=6)  # fmt: skip
    settings = built.settings
    files = [("b0.jpg", _jpeg(1), "Kitchen")]
    for i in range(20):
        files.append((f"a{i}.jpg", _jpeg(10 + i), "Kitchen"))
    stored_before = ingest_many(
        session, built.store, unit_id=built.unit.id, files=files[:1], phase="before",
        uploader_id=None, settings=settings,
    )  # fmt: skip
    stored_after = ingest_many(
        session, built.store, unit_id=built.unit.id, files=files[1:], phase="after",
        uploader_id=None, settings=settings,
    )  # fmt: skip
    assert len(stored_before.stored) == 1 and len(stored_after.stored) == 20, (
        stored_before.rejected,
        stored_after.rejected,
    )  # the gate accepted every file
    ref = load_reference(settings)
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
    monkeypatch.setattr(qa_agent, "build_model", lambda name: FakeLlm([answer] * 30))
    try:
        run_qa(session, built.store, built.unit.id, settings=settings, ref=ref)
    except RunTooLarge as exc:
        pytest.fail(f"accepted at upload, refused by QA: {exc}")


def test_the_planner_prompt_stays_under_its_limit_at_the_issue_limit(
    session: Session,
) -> None:
    from datetime import date

    from reno_agents.agents.planner import PLANNER_MAX_CHARS, planner_message

    unit = Unit(code="U-PL", label="a")
    session.add(unit)
    session.flush()
    issues = [
        Issue(
            unit_id=unit.id, room="R" * 60, category="paint", description="d" * 500,
            severity="minor", confidence=0.9, source="assessor",
        )
        for _ in range(MAX_ISSUES_PER_UNIT)
    ]  # fmt: skip
    session.add_all(issues)
    session.flush()
    ref = load_reference(_settings(Path("/nonexistent")))
    parts = planner_message(issues, ref, date(2026, 12, 2))
    assert sum(len(p.text or "") for p in parts) < PLANNER_MAX_CHARS


# --- re-assess loops: removed rows -------------------------------------------------------------


def _assess_answer(media_id: str, cycle: int, count: int) -> str:
    return json.dumps(
        {
            "issues": [
                {
                    "ref": f"r{i}",
                    "room": "Kitchen",
                    "category": "paint",
                    "description": f"cycle {cycle} issue {i} " + "x" * 450,
                    "severity": "minor",
                    "est_quantity": None,
                    "quantity_unit": None,
                    "confidence": 0.9,
                    "evidence": [{"media_id": media_id}],
                }
                for i in range(count)
            ]
        }
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-8: MAX_ISSUE_ROWS_PER_UNIT (800) is checked only in add_issue. A re-assess "
        "inserts the model's new findings without looking at it, and removing them only flags "
        "the rows, so assess -> remove-all -> assess grows the table, and the consolidator "
        "request (it lists every removed row, 500 characters each) grows with it, without "
        "bound."
    ),
)
def test_assess_remove_assess_loop_cannot_grow_a_unit_past_the_issue_row_limit(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalMediaStore(tmp_path / "media")
    unit = Unit(code="U-LOOP", label="a")
    session.add(unit)
    session.flush()
    _photos(session, store, unit, 1)
    actor = _user(session, ["pm"], "loop@example.com")
    media_id = session.scalars(select(Media.id).where(Media.unit_id == unit.id)).one()
    cycles = 10
    responses: list[str] = []
    for c in range(cycles):
        responses.append(_assess_answer(media_id, c, 100))
        if c:
            responses.append(json.dumps({"groups": []}))
    fake = FakeLlm(responses)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    settings = _settings(tmp_path)
    for _ in range(cycles):
        run_assessment(session, store, unit.id, settings=settings, actor_id=actor.id)
        for issue in list(
            session.scalars(select(Issue).where(Issue.unit_id == unit.id, Issue.removed.is_(False)))
        ):
            remove_issue(session, issue.id, actor_id=actor.id)
    rows = session.scalar(select(func.count()).select_from(Issue).where(Issue.unit_id == unit.id))
    biggest = max(
        (
            len("".join(request_texts(r)))
            for r in fake.requests
            if "already on record" in "".join(request_texts(r))
        ),
        default=0,
    )
    assert rows <= MAX_ISSUE_ROWS_PER_UNIT, (
        f"{rows} issue rows after {cycles} cycles; largest consolidator request {biggest:,} chars"
    )


def test_manual_issue_adds_stop_at_the_row_limit(session: Session) -> None:
    unit = Unit(code="U-ROWS", label="a")
    session.add(unit)
    session.flush()
    actor = _user(session, ["pm"], "rows@example.com")
    unit.stage = "assessed"
    session.flush()
    with pytest.raises(RunTooLarge):
        for i in range(MAX_ISSUE_ROWS_PER_UNIT + 5):
            issue = add_issue(
                session, unit.id, room="Kitchen", category="paint", description=f"d{i}",
                severity="minor", actor_id=actor.id, confirmed_quantity=None,
                quantity_unit=None, evidence=[],
            )  # fmt: skip
            remove_issue(session, issue.id, actor_id=actor.id)  # removed rows still count
    total = session.scalar(select(func.count()).select_from(Issue).where(Issue.unit_id == unit.id))
    assert total <= MAX_ISSUE_ROWS_PER_UNIT


# --- a removed issue stays removed only if the model says so ------------------------------------


def test_a_removed_issue_is_revived_when_the_consolidator_does_not_group_it(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Observation (Medium, by design TD-011): "a re-run never revives a removed issue" depends on
    the consolidator model grouping the new finding with the removed one; code only checks a
    group the model gives it. An empty groups answer brings the removed finding back."""
    store = LocalMediaStore(tmp_path / "media")
    unit = Unit(code="U-REV", label="a")
    session.add(unit)
    session.flush()
    _photos(session, store, unit, 1)
    actor = _user(session, ["pm"], "rev@example.com")
    media_id = session.scalars(select(Media.id).where(Media.unit_id == unit.id)).one()
    answer = _assess_answer(media_id, 0, 1)
    fake = FakeLlm([answer, answer, json.dumps({"groups": []})])
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    settings = _settings(tmp_path)
    run_assessment(session, store, unit.id, settings=settings, actor_id=actor.id)
    first = session.scalars(select(Issue).where(Issue.unit_id == unit.id)).one()
    remove_issue(session, first.id, actor_id=actor.id)
    run_assessment(session, store, unit.id, settings=settings, actor_id=actor.id)
    live = list(
        session.scalars(select(Issue).where(Issue.unit_id == unit.id, Issue.removed.is_(False)))
    )
    assert len(live) == 1  # the same finding is back as a new live issue


def test_unused_helper_names_are_importable() -> None:
    # keeps the shared helpers imported above honest for linters
    assert callable(make_session_factory) and isinstance(sessionmaker, type)
    assert isinstance(Callable, object)
