"""P3 re-check adversarial QA (backend): what a refused or failing run still costs.

Counts media reads and model calls, with ``FakeLlm`` and temp files only.
"""

import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from qa_volume import qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_ainj_agents import EMPTY_ASSESSMENT, _photos

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import Job, Unit
from reno_agents.domain.errors import RunTooLarge
from reno_agents.jobs import worker
from reno_agents.jobs.queue import enqueue
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.services import assessment, qa_review  # noqa: F401  (registers the handlers)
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


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-9: a QA run over the batch limit is refused only after a sizing pass that "
        "decodes and re-encodes EVERY photo (and extracts the frames of every video in frames "
        "mode, up to 10 min each). Assessment checks the limit before reading anything; QA does "
        "not, and a refused run can be requested again at once, each time paying for the pass."
    ),
)
def test_a_qa_run_that_will_be_refused_reads_no_media(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 40, qa_model="gemini-qa-test", video_mode="native",
                    batch_max_items=2)  # fmt: skip
    ref = load_reference(built.settings)
    reads: list[int] = []
    real = qa_review._media

    def counting(s: Session, st: Any, media: Any, **k: Any) -> Any:
        reads.append(len(media))
        return real(s, st, media, **k)

    monkeypatch.setattr(qa_review, "_media", counting)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: FakeLlm(["{}"] * 100))
    settings = built.settings.model_copy(update={"max_batches_per_run": 3})
    with pytest.raises(RunTooLarge):
        run_qa(session, built.store, built.unit.id, settings=settings, ref=ref)
    assert sum(reads) == 0, f"{sum(reads)} media items were decoded before the refusal"


def test_a_job_that_fails_on_its_last_batch_repeats_every_earlier_batch_on_each_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Observation (Low): nothing is kept between attempts, so a run whose last batch always
    answers badly costs ``attempts x (batches + 1)`` model calls (here 3 x 4 = 12, not 3)."""
    eng = make_engine(f"sqlite:///{tmp_path / 'spend.sqlite3'}")
    Base.metadata.create_all(eng)
    factory: sessionmaker[Session] = make_session_factory(eng, lazy=True)
    store = LocalMediaStore(tmp_path / "media")
    settings = _settings(tmp_path)
    with factory() as s:
        unit = Unit(code="U-SPEND", label="a")
        s.add(unit)
        s.flush()
        _photos(s, store, unit, 41)  # three batches of at most 20
        job = enqueue(s, "assess_unit", unit_id=unit.id)
        job.run_after = utcnow()
        s.commit()
        job_id = job.id
    # Two good answers, then garbage for the third batch (and its one retry), every attempt.
    fake = FakeLlm(([EMPTY_ASSESSMENT] * 2 + ["not json", "not json"]) * 3)
    monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
    ctx = worker.WorkerContext(
        settings=settings, store=store, ref=None,  # type: ignore[arg-type]
        notifier=MemoryNotifier(), today=lambda: date(2026, 12, 2),
    )  # fmt: skip
    for _ in range(5):
        with factory() as s:
            row = s.get(Job, job_id)
            assert row is not None
            if row.status in ("failed", "done"):
                break
            row.run_after = utcnow()
            s.commit()
        worker.run_once(factory, ctx, "w1")
    with factory() as s:
        row = s.scalars(select(Job).where(Job.id == job_id)).one()
        assert row.status == "failed" and row.attempts == 3
    assert len(fake.requests) == 12
    eng.dispose()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "P3RC-ABACK-10: the per-phase cap is checked in ``_persist``, after the file has been "
        "decoded, stripped and re-encoded (``_clean_photo``, under the process-wide DECODE_LOCK; "
        "for a video an ffmpeg run). Uploading to a full phase costs the same CPU as a valid "
        "upload, and every such upload queues on the lock ahead of real ones."
    ),
)
def test_a_file_for_a_full_phase_is_refused_before_it_is_decoded(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from PIL import Image

    from reno_agents.media import MediaRejected, intake

    def jpeg(i: int) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (i * 40 % 256, 9, 90)).save(buf, format="JPEG")
        return buf.getvalue()

    store = LocalMediaStore(tmp_path / "media")
    settings = _settings(tmp_path, max_media_per_unit_phase=2)
    unit = Unit(code="U-FULL", label="a")
    session.add(unit)
    session.flush()
    for i in range(2):
        intake.ingest_file(
            session, store, unit_id=unit.id, filename=f"{i}.jpg", data=jpeg(i), phase="before",
            room="Kitchen", uploader_id=None, settings=settings,
        )  # fmt: skip
    decoded: list[int] = []
    real = intake._clean_photo
    monkeypatch.setattr(
        intake, "_clean_photo", lambda *a, **k: (decoded.append(1), real(*a, **k))[1]
    )
    for i in range(2, 7):
        with pytest.raises(MediaRejected):
            intake.ingest_file(
                session, store, unit_id=unit.id, filename=f"{i}.jpg", data=jpeg(i),
                phase="before", room="Kitchen", uploader_id=None, settings=settings,
            )  # fmt: skip
    assert decoded == [], f"{len(decoded)} refused files were decoded first"
