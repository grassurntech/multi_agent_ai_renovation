"""Functional QA (Phase 2): focused unit/integration probes of intake and QA review contracts.

Independent QA, written against ``46e2066``. Tests pinning a real bug are strict ``xfail`` with
the finding id in the reason.
"""

import io
import os
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Unit
from reno_agents.media.intake import ingest_many
from reno_agents.media.store import LocalMediaStore

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        media_root=tmp_path / "media",
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


def _photo() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (120, 130, 140)).save(buf, format="JPEG")
    return buf.getvalue()


def test_after_upload_identical_to_a_before_photo_is_reported_stored_as_before(
    session: Session, unit: Unit, settings: Settings
) -> None:
    """F-4 repro: the per-unit dedup ignores phase and room. An ``after`` upload whose bytes match a
    ``before`` photo comes back in ``stored`` (no rejection) but is the ``before`` row."""
    store = LocalMediaStore(settings.media_root)
    data = _photo()
    ingest_many(
        session,
        store,
        unit_id=unit.id,
        files=[("k.jpg", data, "Kitchen")],
        phase="before",
        uploader_id=None,
        settings=settings,
    )
    result = ingest_many(
        session,
        store,
        unit_id=unit.id,
        files=[("k-after.jpg", data, "Bath 1")],
        phase="after",
        uploader_id=None,
        settings=settings,
    )
    assert result.rejected == []
    assert len(result.stored) == 1
    assert result.stored[0].phase == "before" and result.stored[0].room == "Kitchen"


@pytest.mark.xfail(
    strict=True,
    reason="F-4: a duplicate of media in another phase/room is reported as stored instead of "
    "rejected with a reason (the caller cannot tell no 'after' media was added)",
)
def test_after_upload_identical_to_before_is_rejected_with_reason(
    session: Session, unit: Unit, settings: Settings
) -> None:
    store = LocalMediaStore(settings.media_root)
    data = _photo()
    ingest_many(
        session,
        store,
        unit_id=unit.id,
        files=[("k.jpg", data, "Kitchen")],
        phase="before",
        uploader_id=None,
        settings=settings,
    )
    result = ingest_many(
        session,
        store,
        unit_id=unit.id,
        files=[("k-after.jpg", data, "Kitchen")],
        phase="after",
        uploader_id=None,
        settings=settings,
    )
    stored_after = [m for m in result.stored if m.phase == "after"]
    assert stored_after or result.rejected
