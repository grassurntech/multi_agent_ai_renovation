"""Live smoke tests against real model providers (Task 13). Skipped by default.

Run them with ``RENO_LIVE_TESTS=1`` and the provider's key in the environment::

    RENO_LIVE_TESTS=1 GOOGLE_API_KEY=... uv run pytest tests/live -v

- ``test_assessor_live_gemini``: the Assessor on two photos with a Gemini model.
- ``test_assessor_live_provider``: the same through LiteLLM, when ``RENO_ASSESSOR_MODEL`` names a
  provider model (contains ``/``) and ``OPENAI_API_KEY`` is set (needs ``reno-agents[providers]``).
- ``test_qa_live_realistic_volume`` (TD-015): ``run_qa`` sends all of a unit's before and after
  media in one model call. This runs it on a unit with a realistic photo count
  (``RENO_LIVE_QA_PHOTOS``, default 60) to check the request fits the configured QA provider.

``test_qa_volume_request_size`` is not live: it builds the same QA request with a fake model and
records its size, so the TD-015 headroom is visible in every run.

These tests check shape and safety (valid output, only real ids), never the model's judgement.
"""

import asyncio
import io
import json
import os
import random
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fakes import FakeLlm
from PIL import Image, ImageDraw, ImageFilter
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.agents.assessor import AssessorOutput, build_assessor_agent
from reno_agents.agents.runtime import run_with_retry
from reno_agents.config import Settings
from reno_agents.db.models import (
    Approval,
    Baseline,
    CostEntry,
    Issue,
    ScopeLine,
    Task,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Severity, Stage, Tier
from reno_agents.domain.lifecycle import TransitionContext
from reno_agents.media.adapter import media_parts
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.reference import load_reference
from reno_agents.services.qa_review import run_qa
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
FIXTURES = REPO / "tests" / "fixtures" / "media"
DEFAULT_GEMINI = "gemini-pro-latest"
ROOMS = ["Kitchen", "Bath 1", "Bedroom 1", "Bedroom 2", "Living", "Entry"]
START = date(2026, 11, 2)
FINISH = date(2026, 11, 13)
# Gemini rejects inline request data over 20 MB; other providers have similar or lower caps.
INLINE_REQUEST_LIMIT = 20 * 1024 * 1024
PROVIDER_KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


def _settings(**overrides: object) -> Settings:
    """Settings from the environment (models, video mode), with data paths fixed to the repo."""
    values: dict[str, object] = {
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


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


def _room_photo(seed: int, size: tuple[int, int] = (1600, 1200)) -> bytes:
    """A photo-like JPEG (smooth shading, edges, mild grain) that compresses like a real one.

    Plain colour fills compress to a few KB and would understate the request size.
    """
    rng = random.Random(seed)
    small = Image.new("RGB", (48, 36))
    small.putdata(
        [
            (rng.randrange(80, 230), rng.randrange(80, 220), rng.randrange(70, 210))
            for _ in range(48 * 36)
        ]
    )
    img = small.resize(size, Image.Resampling.BICUBIC)
    draw = ImageDraw.Draw(img)
    for _ in range(12):  # wall edges, door frames, fixtures
        x0, y0 = rng.randrange(size[0]), rng.randrange(size[1])
        x1, y1 = x0 + rng.randrange(40, 500), y0 + rng.randrange(40, 400)
        draw.rectangle(
            (x0, y0, x1, y1), outline=(rng.randrange(256),) * 3, width=rng.randrange(2, 9)
        )
    grain = Image.effect_noise(size, 18).convert("RGB")
    img = Image.blend(img, grain, 0.08).filter(ImageFilter.SMOOTH)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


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
            ("bath.jpg", _room_photo(1, (800, 600)), "Bath 1"),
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


@dataclass
class QaUnit:
    unit: Unit
    lines: list[ScopeLine]
    issues: list[Issue]
    store: LocalMediaStore
    settings: Settings


def _qa_unit(session: Session, tmp_path: Path, photos: int, **settings: object) -> QaUnit:
    """A unit in stage ``complete`` with one approved line per room and ``photos`` photos,
    half before and half after, spread over the rooms."""
    s = _settings(media_root=tmp_path / "media", **settings)
    store = LocalMediaStore(s.media_root)
    pm = User(email="pm@example.com", display_name="pm", roles=["pm"])
    session.add(pm)
    unit = Unit(code="LIVE-QA-1", label="Sample unit", pm_user_id=pm.id)
    session.add(unit)
    session.flush()
    unit.pm_user_id = pm.id

    issues, lines = [], []
    for room in ROOMS:
        issue = Issue(
            unit_id=unit.id,
            room=room,
            category="paint",
            description=f"Scuffed walls in {room.lower()}",
            severity=Severity.MODERATE.value,
            confidence=0.9,
            source="assessor",
        )
        session.add(issue)
        session.flush()
        line = ScopeLine(
            unit_id=unit.id,
            issue_id=issue.id,
            tier=Tier.MEDIUM.value,
            description=f"Repaint {room.lower()} walls",
            task_code="L-PNT-WALL",
            substitution_group="PAINT-INT-WALL",
            primary_sku="PNT-002",
            fallback_skus=[],
            measured_qty=Decimal("200"),
            qty_unit="sq_ft",
            purchase_qty=1,
            materials=Decimal("38.00"),
            labor=Decimal("250.00"),
            total=Decimal("288.00"),
            procurement_needed=False,
            flags=[],
            included=True,
            is_change_request=False,
            status="done",
        )
        session.add(line)
        session.flush()
        session.add(
            Task(
                unit_id=unit.id,
                scope_line_id=line.id,
                trade="paint",
                hours=Decimal("4"),
                remaining_hours=Decimal("0"),
                status="done",
                planned_start=START,
                planned_finish=FINISH,
                done_on=FINISH,
            )
        )
        session.add(CostEntry(scope_line_id=line.id, kind="materials", amount=line.total))
        issues.append(issue)
        lines.append(line)

    budget = sum((ln.total for ln in lines), Decimal("0"))
    session.add(Approval(unit_id=unit.id, kind="scope", total=budget, decision="auto"))
    session.add(
        Baseline(
            unit_id=unit.id,
            version=1,
            start_on=START,
            planned_finish=FINISH,
            approved_budget=budget,
        )
    )
    session.flush()
    apply_event(session, unit.id, Event.ASSESSOR_RUN, actor_id=None)
    apply_event(session, unit.id, Event.PLANNER_RUN, actor_id=None)
    apply_event(
        session,
        unit.id,
        Event.SCOPE_SUBMITTED,
        actor_id=pm.id,
        ctx=TransitionContext(scope_total=budget, approval_threshold=s.approval_threshold),
    )
    apply_event(session, unit.id, Event.FIRST_PO_SIGNED, actor_id=pm.id)
    apply_event(
        session,
        unit.id,
        Event.WORK_COMPLETED,
        actor_id=pm.id,
        ctx=TransitionContext(rooms_missing_after_media=frozenset()),
    )
    unit.approved_on = START
    unit.completed_on = FINISH

    half = photos // 2
    for phase, count, offset in (("before", half, 0), ("after", photos - half, 10_000)):
        files = [
            (f"{phase}-{i}.jpg", _room_photo(offset + i), ROOMS[i % len(ROOMS)])
            for i in range(count)
        ]
        result = ingest_many(
            session, store, unit_id=unit.id, files=files, phase=phase, uploader_id=pm.id, settings=s
        )
        assert len(result.stored) == count, result.rejected
    session.flush()
    return QaUnit(unit, lines, issues, store, s)


def _inline_bytes(fake: FakeLlm) -> int:
    request = fake.requests[0]
    return sum(
        len(p.inline_data.data or b"")
        for c in request.contents
        for p in (c.parts or [])
        if p.inline_data is not None
    )


def _photo_count() -> int:
    return int(os.environ.get("RENO_LIVE_QA_PHOTOS", "60"))


def test_qa_volume_request_size(
    session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Not live. Builds the one-call QA request for a 60-photo unit and records its size.

    It fails if the request would pass Gemini's 20 MB inline limit, which is the point at which
    TD-015 (one QA call per unit) must be fixed by batching.
    """
    world = _qa_unit(session, tmp_path, 60, qa_model="gemini-qa-test")
    answer = {
        "lines": [{"line_id": ln.id, "verdict": "done_as_specified"} for ln in world.lines],
        "photos": [{"issue_id": i.id, "resolved_as_planned": True} for i in world.issues],
        "summary": "All rooms repainted.",
    }
    fake = FakeLlm([json.dumps(answer)])
    monkeypatch.setattr(qa_agent, "build_model", lambda _name: fake)

    report = run_qa(
        session,
        world.store,
        world.unit.id,
        settings=world.settings,
        ref=load_reference(world.settings),
    )

    assert report.decision == "pending" and world.unit.stage == Stage.QA_REVIEW
    assert len(fake.requests) == 1  # everything in one call (TD-015)
    size = _inline_bytes(fake)
    with capsys.disabled():
        print(f"\n[TD-015] QA request for 60 photos: {size / 1024 / 1024:.1f} MB inline")
    assert size < INLINE_REQUEST_LIMIT, (
        f"one QA call carries {size} bytes of media, over the 20 MB inline limit: batch QA"
    )


@pytest.mark.live
def test_qa_live_realistic_volume(session: Session, tmp_path: Path) -> None:
    """TD-015: the configured QA model on a unit with ``RENO_LIVE_QA_PHOTOS`` photos, one call."""
    model = _settings().qa_model
    _require_key_for(model)
    world = _qa_unit(session, tmp_path, _photo_count())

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
