"""P3RC3: how many model calls can one unit reach at the default limits? (measurement)

Real default ``Settings`` limits, the product's own worker, queue, batching and retry code. Media
rows are written directly (all they would take through the upload form is 200 files per phase of
8 to 16 MB each) over a store that hands back one shared block of bytes, so nothing large touches
the disk. The model is a counter that keeps no requests.
"""

import json
import os
from collections.abc import AsyncGenerator, Iterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import Field
from qa_volume import qa_unit
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.db.base import make_session_factory, new_id, utcnow
from reno_agents.db.models import Job, Media
from reno_agents.jobs.queue import enqueue
from reno_agents.jobs.worker import WorkerContext, run_once
from reno_agents.media import MB
from reno_agents.notify.base import LogNotifier
from reno_agents.reference import load_reference
from reno_agents.services.assessment import check_run_size


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


BLOCK = b"\0" * (8 * MB)


class _Store:
    """Every key reads back as the same 8 MB clip."""

    def get(self, key: str) -> bytes:
        return BLOCK


class _Counter(BaseLlm):
    """Per run: each batch's first answer is invalid and its retry valid, except the last
    batch, whose retry is invalid too (so the whole job fails and is tried again)."""

    model: str = "fake-llm"
    built: Any = None
    calls: list[int] = Field(default_factory=lambda: [0])
    per_run: int = 800

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.calls[0] += 1
        n = (self.calls[0] - 1) % self.per_run + 1
        good = n % 2 == 0 and n != self.per_run
        text = json.dumps({"lines": [], "photos": [], "summary": ""}) if good else "not json at all"
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def test_one_queued_qa_job_reaches_2400_model_calls_at_default_limits(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="auto")
    settings = built.settings
    assert (settings.max_media_per_unit_phase, settings.max_batches_per_run) == (200, 400)
    session.execute(delete(Media))
    for phase, room in (("before", "Bath 2"), ("after", "Kitchen")):
        for _ in range(200):
            mid = new_id()
            session.add(
                Media(
                    id=mid, unit_id=built.unit.id, phase=phase, room=room, kind="video",
                    mime="video/mp4", storage_key=mid, sha256=mid.replace("-", "") * 2,
                    bytes=8 * MB, width=640, height=480, duration_s=Decimal(20),
                )
            )  # fmt: skip
    job = enqueue(session, "qa_unit", unit_id=built.unit.id)
    session.commit()
    job_id = job.id

    fake = _Counter(built=built)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    ctx = WorkerContext(
        settings=settings, store=_Store(), ref=load_reference(settings),  # type: ignore[arg-type]
        notifier=LogNotifier(), today=lambda: utcnow().date(),
    )  # fmt: skip
    factory = make_session_factory(session.get_bind(), lazy=True)  # type: ignore[arg-type]
    session.close()
    at = utcnow()
    for attempt in range(1, 4):
        at += timedelta(hours=1)
        assert run_once(factory, ctx, "w1", now=lambda at=at: at) is True
        print(f"attempt {attempt}: {fake.calls[0]} model calls so far")
    with factory() as s:
        done = s.get(Job, job_id)
        assert done is not None and done.status == "failed" and done.attempts == 3, done.error
    assert fake.calls[0] == 2400

    # and nothing stops the same insider asking again: a failed job is simply queued anew
    with factory() as s:
        again = enqueue(s, "qa_unit", unit_id=built.unit.id)
        assert again.id != job_id and again.status == "queued"
        s.rollback()


def test_assessment_batches_follow_stored_size_so_200_large_photos_mean_200_calls(
    session: Session, tmp_path: Path
) -> None:
    """Assessment batches by *stored* bytes, though photos are shrunk before they are sent."""
    built = qa_unit(session, tmp_path, 12)
    rows = [
        Media(id=str(i), unit_id=built.unit.id, phase="before", room="Kitchen", kind="photo",
              mime="image/jpeg", storage_key=str(i), bytes=8 * MB)
        for i in range(200)
    ]  # fmt: skip
    groups = check_run_size(rows, built.settings)
    assert len(groups) == 200  # worst per job: (200 * 2 + 2 consolidation) * 3 attempts = 1206
    assert list(session.scalars(select(Job))) == []
