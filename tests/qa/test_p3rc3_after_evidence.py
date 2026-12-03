"""P3RC3: can a QA line be judged done by a model call that never saw after media for its room?

Videos need no ffmpeg here (the two ffmpeg calls intake makes are replaced by a copy and a fixed
probe). Everything else is the product's own code with the default limits. The model is a
``FakeLlm`` that answers "done" only in calls whose message says there is no after media, and
"not verifiable" in the calls that do carry after media.
"""

import json
import os
import shutil
from collections.abc import AsyncGenerator, Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import request_texts
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import Field
from qa_volume import qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.db.models import Media, ScopeLine
from reno_agents.media import MB, intake
from reno_agents.media.intake import ingest_file
from reno_agents.reference import load_reference
from reno_agents.services.qa_review import run_qa

NO_AFTER = "AFTER media: photos and videos taken after the work. None."


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(intake, "strip_video_metadata", lambda src, dst: shutil.copyfile(src, dst))
    monkeypatch.setattr(
        intake, "probe", lambda path: SimpleNamespace(width=640, height=480, duration_s=Decimal(20))
    )
    yield


def _mp4(size: int, tag: int) -> bytes:
    head = b"\x00\x00\x00\x18ftypisom" + tag.to_bytes(4, "big")
    return head + b"\0" * (size - len(head))


class OnlyBlindCallsSayDone(BaseLlm):
    """Claims every line done when the call carries no after media, else cannot tell."""

    model: str = "fake-llm"
    built: Any = None
    seen: list[tuple[bool, str]] = Field(default_factory=list)  # (had no after media, rows)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        texts = request_texts(llm_request)
        blind = NO_AFTER in texts
        rows = next(t for t in texts if t.startswith("UNIT "))
        self.seen.append((blind, rows))
        verdict = "done_as_specified" if blind else "not_verifiable"
        text = json.dumps(
            {
                "lines": [
                    {"line_id": ln.id, "verdict": verdict, "note": ""} for ln in self.built.lines
                ],
                "photos": [
                    {"issue_id": i.id, "resolved_as_planned": True if blind else None, "note": ""}
                    for i in self.built.issues
                ],
                "summary": "s",
            }
        )
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def _add_video(session: Session, built: Any, phase: str, room: str | None, tag: int) -> None:
    ingest_file(
        session, built.store, unit_id=built.unit.id, filename=f"{phase}.mp4",
        data=_mp4(8 * MB, tag), phase=phase, room=room, uploader_id=None, settings=built.settings,
    )  # fmt: skip
    session.flush()


def _run(
    session: Session, built: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, OnlyBlindCallsSayDone]:
    fake = OnlyBlindCallsSayDone(built=built)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    report = run_qa(
        session, built.store, built.unit.id, settings=built.settings,
        ref=load_reference(built.settings),
    )  # fmt: skip
    return report, fake


def test_a_before_only_half_of_a_split_room_cannot_mark_the_line_done(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default limits. Kitchen holds one 8 MB before clip and one 8 MB after clip (two ordinary
    walkthrough videos, sent natively to a Gemini model)."""
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="auto")
    for m in session.scalars(select(Media).where(Media.room == "Kitchen")):
        session.delete(m)
    session.flush()
    _add_video(session, built, "before", "Kitchen", 1)
    _add_video(session, built, "after", "Kitchen", 2)

    report, fake = _run(session, built, monkeypatch)

    kitchen: ScopeLine = built.lines[0]
    blind_with_kitchen = [rows for blind, rows in fake.seen if blind and kitchen.id in rows]
    assert blind_with_kitchen, "expected a call carrying the Kitchen row with no after media"
    verdict = next(v for v in report.line_verdicts if v["line_id"] == kitchen.id)
    photo = next(p for p in report.photo_results if p["issue_id"] == kitchen.issue_id)
    assert verdict["verdict"] == "not_verifiable", verdict
    assert photo["resolved_as_planned"] is None, photo


def test_a_supporting_batch_with_only_before_media_cannot_mark_lines_done(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default limits. One extra 8 MB before clip of a room nobody raised an issue in, next to a
    Kitchen holding an 8 MB clip: they cannot share a batch."""
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="auto")
    _add_video(session, built, "before", "Exterior", 3)
    _add_video(session, built, "after", "Kitchen", 4)

    report, fake = _run(session, built, monkeypatch)

    assert any(blind for blind, _ in fake.seen), "expected a call with no after media"
    done = [v for v in report.line_verdicts if v["verdict"] == "done_as_specified"]
    assert not done, f"{len(done)} lines done on calls with no after media; result {report.result}"


def test_a_line_without_a_room_is_not_done_when_its_other_after_photo_is_unreadable(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change line stored before migration 0003 (no room, no issue): ``mark_work_complete``
    asks for an "Other" after photo. That photo is the unreadable one."""
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test")
    legacy = built.lines[0]
    issue_id = legacy.issue_id
    legacy.issue_id, legacy.room, legacy.is_change_request = None, None, True
    # keep rec.issues non-empty and the legacy line's old issue out of the picture
    built.issues = [i for i in built.issues if i.id != issue_id]
    built.lines = list(built.lines)
    session.flush()
    from qa_volume import room_photo

    other = ingest_file(
        session, built.store, unit_id=built.unit.id, filename="o.jpg", data=room_photo(77),
        phase="after", room="Other", uploader_id=None, settings=built.settings,
    )  # fmt: skip
    session.flush()
    built.store.delete(other.storage_key)

    fake = _AllDone(built=built)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    report = run_qa(
        session, built.store, built.unit.id, settings=built.settings,
        ref=load_reference(built.settings),
    )  # fmt: skip

    verdict = next(v for v in report.line_verdicts if v["line_id"] == legacy.id)
    assert verdict["verdict"] == "not_verifiable", verdict


class _AllDone(BaseLlm):
    model: str = "fake-llm"
    built: Any = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        text = json.dumps(
            {
                "lines": [
                    {"line_id": ln.id, "verdict": "done_as_specified", "note": ""}
                    for ln in self.built.lines
                ],
                "photos": [
                    {"issue_id": i.id, "resolved_as_planned": True, "note": ""}
                    for i in self.built.issues
                ],
                "summary": "s",
            }
        )
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def test_a_room_whose_only_after_file_is_unreadable_stays_blind_whatever_the_model_says(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the guard this change added holds for a plainly unreadable file."""
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test")
    kitchen = built.lines[0]
    after = session.scalars(
        select(Media).where(Media.room == "Kitchen", Media.phase == "after")
    ).one()
    built.store.delete(after.storage_key)
    fake = _AllDone(built=built)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    report = run_qa(
        session, built.store, built.unit.id, settings=built.settings,
        ref=load_reference(built.settings),
    )  # fmt: skip
    verdict = next(v for v in report.line_verdicts if v["line_id"] == kitchen.id)
    assert verdict["verdict"] == "not_verifiable"
    assert report.result == "needs_evidence"
