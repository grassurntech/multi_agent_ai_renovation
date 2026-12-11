"""Building a QA unit at realistic photo volume, and measuring what a QA request carries inline.

Shared by ``tests/live`` (the live volume run and its fake-model size check) and
``tests/services/test_qa_review.py`` (TD-015: QA batches stay under the inline cap). Import it as
``from qa_volume import ...``: ``tests/`` is on ``sys.path`` (see ``fakes.py``).
"""

import io
import random
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from google.adk.models.llm_request import LlmRequest
from PIL import Image, ImageDraw, ImageFilter
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Baseline, CostEntry, Issue, ScopeLine, Task, Unit, User
from reno_agents.domain.enums import Event, Severity, Tier
from reno_agents.domain.lifecycle import TransitionContext
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.units import apply_event

REPO = Path(__file__).resolve().parents[1]
SAMPLE = REPO / "data" / "sample"
ROOMS = ["Kitchen", "Bath 1", "Bedroom 1", "Bedroom 2", "Living", "Entry"]
START = date(2026, 11, 2)
FINISH = date(2026, 11, 13)
# Gemini rejects inline request data over 20 MB; other providers have similar or lower caps.
INLINE_REQUEST_LIMIT = 20 * 1024 * 1024


def repo_settings(**overrides: object) -> Settings:
    """Settings from the environment (models, video mode), with data paths fixed to the repo."""
    values: dict[str, object] = {
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def room_photo(seed: int, size: tuple[int, int] = (1600, 1200)) -> bytes:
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


@dataclass
class QaUnit:
    unit: Unit
    lines: list[ScopeLine]
    issues: list[Issue]
    store: LocalMediaStore
    settings: Settings


def qa_unit(session: Session, tmp_path: Path, photos: int, **settings: object) -> QaUnit:
    """A unit in stage ``complete`` with one approved line per room and ``photos`` photos,
    half before and half after, spread over the rooms."""
    s = repo_settings(media_root=tmp_path / "media", **settings)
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
        ctx=TransitionContext(rooms_missing_after_media=frozenset(), ready_by_set=True),
    )
    unit.approved_on = START
    unit.completed_on = FINISH

    half = photos // 2
    for phase, count, offset in (("before", half, 0), ("after", photos - half, 10_000)):
        files = [
            (f"{phase}-{i}.jpg", room_photo(offset + i), ROOMS[i % len(ROOMS)])
            for i in range(count)
        ]
        result = ingest_many(
            session, store, unit_id=unit.id, files=files, phase=phase, uploader_id=pm.id, settings=s
        )
        assert len(result.stored) == count, result.rejected
    session.flush()
    return QaUnit(unit, lines, issues, store, s)


def inline_bytes(request: LlmRequest) -> int:
    """Bytes of media sent inline in one model request."""
    return sum(
        len(p.inline_data.data or b"")
        for c in request.contents
        for p in (c.parts or [])
        if p.inline_data is not None
    )
