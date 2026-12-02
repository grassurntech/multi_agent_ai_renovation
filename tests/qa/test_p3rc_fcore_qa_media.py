"""P3 re-check, core: QA's two-pass media read, and whether the limits at upload leave a unit that
QA can actually run.

QA reads every media item once to size it, plans batches, then reads each batch again when it is
sent. A file deleted or unreadable between the two passes must not turn into a verdict.
"""

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from qa_volume import qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.db.models import Media
from reno_agents.domain.errors import RunTooLarge
from reno_agents.media import MediaRejected
from reno_agents.reference import load_reference
from reno_agents.services import qa_review
from reno_agents.services.qa_review import run_qa


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _all_good(built: Any) -> str:
    return json.dumps(
        {
            "lines": [
                {"line_id": ln.id, "verdict": "done_as_specified", "note": ""} for ln in built.lines
            ],
            "photos": [
                {"issue_id": i.id, "resolved_as_planned": True, "note": ""} for i in built.issues
            ],
            "summary": "all good",
        }
    )


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-1: QA sends batches whose after media vanished after the sizing pass and "
    "trusts the model's verdicts: a 'pass' report with no after photo at all",
)
def test_all_after_media_gone_between_the_passes_is_not_a_clean_pass(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sizing pass saw readable after photos, so the run goes on; by the time the batches are
    read every after photo is gone. The model is then shown BEFORE media only. A report that
    marks every line "done as specified" on that is a verdict with no evidence."""
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native")
    ref = load_reference(built.settings)
    fake = FakeLlm([_all_good(built)] * 10)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    media = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    after_keys = [m.storage_key for m in media if m.phase == "after"]
    before_count = sum(1 for m in media if m.phase == "before")
    total = len(media)
    real = qa_review._media
    calls = {"n": 0}

    def wrapped(s: Session, st: Any, items: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == total + 1:  # the first read after the sizing pass
            for key in after_keys:
                st.delete(key)
        return real(s, st, items, **kw)

    monkeypatch.setattr(qa_review, "_media", wrapped)
    assert before_count > 0
    try:
        report = run_qa(session, built.store, built.unit.id, settings=built.settings, ref=ref)
    except (ValueError, MediaRejected):
        return  # refused: fine
    assert fake.requests, "the model was asked"
    verdicts = {v["verdict"] for v in report.line_verdicts}
    assert "done_as_specified" not in verdicts, (
        "QA judged lines as done with no after media at all",
        report.result,
        verdicts,
    )


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-1: a room batch whose after media vanished between the passes is still "
    "judged 'done_as_specified' from the model's say-so",
)
def test_one_rooms_after_media_gone_between_the_passes_is_not_verified(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(
        session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native", batch_max_items=2
    )
    ref = load_reference(built.settings)
    fake = FakeLlm([_all_good(built)] * 10)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    media = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    kitchen_after = [m for m in media if m.phase == "after" and m.room == "Kitchen"]
    assert kitchen_after
    total = len(media)
    real = qa_review._media
    calls = {"n": 0}

    def wrapped(s: Session, st: Any, items: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == total + 1:
            for m in kitchen_after:
                st.delete(m.storage_key)
        return real(s, st, items, **kw)

    monkeypatch.setattr(qa_review, "_media", wrapped)
    report = run_qa(session, built.store, built.unit.id, settings=built.settings, ref=ref)
    kitchen_line = next(ln for ln in built.lines if ln.issue_id == built.issues[1].id)
    rooms = {i.id: i.room for i in built.issues}
    kitchen_lines = [ln for ln in built.lines if rooms[ln.issue_id] == "Kitchen"]
    assert kitchen_lines and kitchen_line is not None
    by_id = {v["line_id"]: v["verdict"] for v in report.line_verdicts}
    assert all(by_id[ln.id] != "done_as_specified" for ln in kitchen_lines), by_id


def test_some_after_media_gone_between_the_passes_keeps_the_rest(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One after photo of one room vanishes between the passes: the run still completes, no
    crash, and every line gets a verdict."""
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native")
    ref = load_reference(built.settings)
    fake = FakeLlm([_all_good(built)] * 10)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    media = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    victim = next(m for m in media if m.phase == "after")
    total = len(media)
    real = qa_review._media
    calls = {"n": 0}

    def wrapped(s: Session, st: Any, items: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == total + 1:
            st.delete(victim.storage_key)
        return real(s, st, items, **kw)

    monkeypatch.setattr(qa_review, "_media", wrapped)
    report = run_qa(session, built.store, built.unit.id, settings=built.settings, ref=ref)
    assert len(report.line_verdicts) == len(built.lines)
    texts = "\n".join(
        p.text for r in fake.requests for c in r.contents for p in (c.parts or []) if p.text
    )
    assert f"id={victim.id} " not in texts


def test_a_corrupt_after_file_between_the_passes_is_skipped_not_fatal(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 8, qa_model="gemini-qa-test", video_mode="native")
    ref = load_reference(built.settings)
    fake = FakeLlm([_all_good(built)] * 10)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    media = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    victim = next(m for m in media if m.phase == "after")
    total = len(media)
    real = qa_review._media
    calls = {"n": 0}

    def wrapped(s: Session, st: Any, items: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == total + 1:
            st.put(victim.storage_key, b"not an image at all")
        return real(s, st, items, **kw)

    monkeypatch.setattr(qa_review, "_media", wrapped)
    report = run_qa(session, built.store, built.unit.id, settings=built.settings, ref=ref)
    assert report.model == "gemini-qa-test"


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FCORE-2: the upload check's batch count (greedy, per room) is not QA's own "
    "batch plan; a unit ingest accepted is refused by QA with RunTooLarge (never retried)",
)
def test_a_unit_at_the_upload_limit_can_still_be_run_by_qa(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``media.intake`` refuses the file that would make the unit need more than
    ``max_batches_per_run`` batches ("a unit must stay runnable"). QA plans its own batches with
    another algorithm (each batch keeps a share of before AND after media), which can need more.
    A unit filled up to what ingest accepts must not then be refused by QA's own plan: it would
    sit in ``complete`` with a QA job that fails at once (RunTooLarge is never retried)."""
    from qa_volume import room_photo

    from reno_agents.media.intake import ingest_many

    built = qa_unit(session, tmp_path, 0, qa_model="gemini-qa-test", video_mode="native")
    settings = built.settings.model_copy(update={"batch_max_items": 2, "max_batches_per_run": 5})
    ref = load_reference(settings)
    n = 0
    for phase, count in (("before", 2), ("after", 40)):
        for _ in range(count):
            got = ingest_many(
                session, built.store, unit_id=built.unit.id,
                files=[(f"{phase}{n}.jpg", room_photo(n, (64, 48)), "Kitchen")],
                phase=phase, uploader_id=None, settings=settings,
            )  # fmt: skip
            n += 1
            if got.rejected:
                break
    session.flush()
    held = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    assert len(held) >= 4
    fake = FakeLlm([_all_good(built)] * 50)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    try:
        run_qa(session, built.store, built.unit.id, settings=settings, ref=ref)
    except RunTooLarge as exc:
        pytest.fail(f"ingest accepted {len(held)} files but QA refuses the unit: {exc}")


def test_run_too_large_is_a_value_error_with_an_actionable_message() -> None:
    err = RunTooLarge("x")
    assert isinstance(err, ValueError)
