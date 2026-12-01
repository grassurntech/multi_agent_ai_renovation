"""Live smoke tests against real model providers (Task 13). Skipped by default.

Run them with ``RENO_LIVE_TESTS=1`` and the provider's key in the environment::

    RENO_LIVE_TESTS=1 GOOGLE_API_KEY=... uv run pytest tests/live -v

- ``test_assessor_live_gemini``: the Assessor on two photos with a Gemini model.
- ``test_assessor_live_provider``: the same through LiteLLM, when ``RENO_ASSESSOR_MODEL`` names a
  provider model (contains ``/``) and ``OPENAI_API_KEY`` is set (needs ``reno-agents[providers]``).
- ``test_qa_live_realistic_volume`` (TD-015): ``run_qa`` on a unit with a realistic photo count
  (``RENO_LIVE_QA_PHOTOS``, default 60). QA batches the media by room, so each request must fit
  the configured QA provider.

``test_qa_volume_request_size`` is not live: it builds the same QA requests with a fake model and
records their size, so the TD-015 headroom is visible in every run.

These tests check shape and safety (valid output, only real ids), never the model's judgement.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest
from fakes import FakeLlm
from qa_volume import INLINE_REQUEST_LIMIT, inline_bytes, qa_unit, repo_settings, room_photo
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.agents.assessor import AssessorOutput, build_assessor_agent
from reno_agents.agents.runtime import run_with_retry
from reno_agents.db.models import Unit
from reno_agents.domain.enums import Stage
from reno_agents.media.adapter import media_parts
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.reference import load_reference
from reno_agents.services.qa_review import run_qa

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "media"
DEFAULT_GEMINI = "gemini-pro-latest"
PROVIDER_KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
_settings = repo_settings


def _require_key_for(model: str) -> None:
    if "/" in model:
        pytest.importorskip("litellm", reason="install reno-agents[providers] for LiteLLM models")
        provider = model.split("/", 1)[0]
        key = PROVIDER_KEYS.get(provider)
        if key is None:
            pytest.skip(f"no key mapping for provider {provider!r}; add it to PROVIDER_KEYS")
    else:
        key = "GOOGLE_API_KEY"
    if not os.environ.get(key):
        pytest.skip(f"{key} is not set")


# --- Assessor -----------------------------------------------------------------------------------


def _assess_two_photos(session: Session, unit: Unit, tmp_path: Path, model: str) -> None:
    settings = _settings(assessor_model=model, media_root=tmp_path / "media")
    store = LocalMediaStore(settings.media_root)
    result = ingest_many(
        session,
        store,
        unit_id=unit.id,
        files=[
            ("kitchen.jpg", (FIXTURES / "photo_gps.jpg").read_bytes(), "Kitchen"),
            ("bath.jpg", room_photo(1, (800, 600)), "Bath 1"),
        ],
        phase="before",
        uploader_id=None,
        settings=settings,
    )
    assert len(result.stored) == 2, result.rejected
    parts, refs = media_parts(session, store, result.stored, model=model, settings=settings)
    real_ids = {r.media_id for r in refs}

    answer = asyncio.run(run_with_retry(lambda: build_assessor_agent(model), parts, AssessorOutput))

    assert isinstance(answer, AssessorOutput)  # validated against the schema
    cited = {e.media_id for issue in answer.issues for e in issue.evidence}
    assert cited <= real_ids, f"model cited ids it was never given: {cited - real_ids}"


@pytest.mark.live
def test_assessor_live_gemini(session: Session, unit: Unit, tmp_path: Path) -> None:
    configured = _settings().assessor_model
    model = configured if "/" not in configured else DEFAULT_GEMINI
    _require_key_for(model)
    _assess_two_photos(session, unit, tmp_path, model)


@pytest.mark.live
def test_assessor_live_provider(session: Session, unit: Unit, tmp_path: Path) -> None:
    model = os.environ.get("RENO_ASSESSOR_MODEL", "")
    if "/" not in model:
        pytest.skip("RENO_ASSESSOR_MODEL is not a provider model (no '/')")
    if not os.environ.get("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY is not set")
    _require_key_for(model)
    _assess_two_photos(session, unit, tmp_path, model)


# --- QA at realistic media volume (TD-015) -------------------------------------------------------


def _photo_count() -> int:
    return int(os.environ.get("RENO_LIVE_QA_PHOTOS", "60"))


def test_qa_volume_request_size(
    session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Not live. Builds the QA requests for a 60-photo unit and records their size.

    QA batches the media by room within ``batch_max_items`` / ``batch_max_mb`` (TD-015), so every
    request must stay under Gemini's 20 MB inline limit.
    """
    world = qa_unit(session, tmp_path, 60, qa_model="gemini-qa-test")
    answer = {
        "lines": [{"line_id": ln.id, "verdict": "done_as_specified"} for ln in world.lines],
        "photos": [{"issue_id": i.id, "resolved_as_planned": True} for i in world.issues],
        "summary": "All rooms repainted.",
    }
    fake = FakeLlm([json.dumps(answer)] * 10)
    monkeypatch.setattr(qa_agent, "build_model", lambda _name: fake)

    report = run_qa(
        session,
        world.store,
        world.unit.id,
        settings=world.settings,
        ref=load_reference(world.settings),
    )

    assert report.decision == "pending" and world.unit.stage == Stage.QA_REVIEW
    assert report.result == "pass"
    sizes = [inline_bytes(r) for r in fake.requests]
    with capsys.disabled():
        print(
            f"\n[TD-015] QA requests for 60 photos: {len(sizes)} batches, largest "
            f"{max(sizes) / 1024 / 1024:.1f} MB inline, {sum(sizes) / 1024 / 1024:.1f} MB in all"
        )
    assert max(sizes) < INLINE_REQUEST_LIMIT, f"a QA batch carries {max(sizes)} bytes inline"


@pytest.mark.live
def test_qa_live_realistic_volume(session: Session, tmp_path: Path) -> None:
    """TD-015: the configured QA model on a unit with ``RENO_LIVE_QA_PHOTOS`` photos, batched."""
    model = _settings().qa_model
    _require_key_for(model)
    world = qa_unit(session, tmp_path, _photo_count())

    report = run_qa(
        session,
        world.store,
        world.unit.id,
        settings=world.settings,
        ref=load_reference(world.settings),
    )

    assert world.unit.stage == Stage.QA_REVIEW
    assert report.decision == "pending"
    judged = {row["line_id"] for row in report.line_verdicts}
    assert judged == {ln.id for ln in world.lines}  # verdicts cover exactly the approved lines
