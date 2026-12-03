"""P3 re-check adversarial QA (backend): does a worker job (or the CLI) still hold SQLite's write
lock while it waits for a model, so the web app's writes time out?

The worker and CLI sessions are lazy (``make_session_factory(..., lazy=True)``): a session that has
only read holds no lock. A session that has WRITTEN holds it until commit. Every model call here
runs a probe from a second connection (``BEGIN IMMEDIATE`` with a 50 ms timeout) and records
whether the write lock was free at that moment.
"""

import hashlib
import json
import os
import sqlite3
from collections.abc import AsyncGenerator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from qa_volume import qa_unit
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_ainj_agents import EMPTY_ASSESSMENT, _photos

from reno_agents.agents import assessor as assessor_agent
from reno_agents.agents import qa as qa_agent
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, new_id
from reno_agents.db.models import Media, Unit
from reno_agents.media import adapter
from reno_agents.media.store import LocalMediaStore
from reno_agents.reference import load_reference
from reno_agents.services.assessment import run_assessment
from reno_agents.services.qa_review import run_qa

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _locked(path: Path) -> bool:
    con = sqlite3.connect(path, timeout=0.05, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        con.close()


class ProbeLlm(FakeLlm):
    """A FakeLlm that records, at every call, whether another writer could have written."""

    db_path: Path
    locked_during_call: list[bool] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.locked_during_call.append(_locked(self.db_path))
        async for r in super().generate_content_async(llm_request, stream):
            yield r


def _probe(db_path: Path, responses: list[str]) -> ProbeLlm:
    fake = ProbeLlm(responses, db_path=db_path)
    fake.locked_during_call = []
    return fake


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[Path, sessionmaker[Session]]]:
    path = tmp_path / "locks.sqlite3"
    eng = make_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    yield path, make_session_factory(eng, lazy=True)  # the worker's and the CLI's factory
    eng.dispose()


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    values: dict[str, Any] = {
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "assessor_model": "gemini-test",
        "qa_model": "gemini-qa-test",
        "media_root": tmp_path / "media",
    }
    values.update(kw)
    return Settings(**values)


def _fake_video_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ffmpeg here: stand in for the extraction, keep every database write as it is."""

    def extract(path: Path, times: Any, out_dir: Path, max_px: int, **_: Any) -> list[Any]:
        out = []
        for i, t in enumerate(list(times)[:3]):
            f = out_dir / f"{i}.jpg"
            f.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
            out.append((float(t), f))
        return out

    monkeypatch.setattr(adapter, "extract_frames", extract)
    monkeypatch.setattr(adapter, "scene_change_times", lambda *a, **k: [])


def _add_video(s: Session, store: LocalMediaStore, unit: Unit, phase: str, room: str) -> None:
    media_id = new_id()
    key = f"{unit.id}/{media_id}.mp4"
    store.put(key, b"not-a-real-video")
    s.add(
        Media(
            id=media_id, unit_id=unit.id, phase=phase, room=room, kind="video", mime="video/mp4",
            storage_key=key, sha256=hashlib.sha256(media_id.encode()).hexdigest(), bytes=16,
            duration_s=Decimal("12"),
        )
    )  # fmt: skip
    s.flush()


# --- control: photos only ------------------------------------------------------------------------


def test_assessing_photos_never_holds_the_write_lock_across_a_model_call(
    db: tuple[Path, sessionmaker[Session]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, factory = db
    store = LocalMediaStore(tmp_path / "media")
    with factory() as s:
        unit = Unit(code="U-L-1", label="a")
        s.add(unit)
        s.flush()
        _photos(s, store, unit, 45)  # three batches
        s.commit()
        fake = _probe(path, [EMPTY_ASSESSMENT] * 5)
        monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
        run_assessment(s, store, unit.id, settings=_settings(tmp_path))
    assert len(fake.locked_during_call) == 3
    assert fake.locked_during_call == [False, False, False]


# --- the video path writes MediaFrame rows before the model calls. Held: the rows go in under a
# SAVEPOINT that SQLite commits on release, so no write transaction stays open. -------------------


def test_assessing_a_video_does_not_hold_the_write_lock_across_model_calls(
    db: tuple[Path, sessionmaker[Session]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, factory = db
    _fake_video_pipeline(monkeypatch)
    store = LocalMediaStore(tmp_path / "media")
    with factory() as s:
        unit = Unit(code="U-L-2", label="a")
        s.add(unit)
        s.flush()
        _add_video(s, store, unit, "before", "Kitchen")
        _photos(s, store, unit, 25, room="Bath")  # a later batch: its model call comes after
        s.commit()
        fake = _probe(path, [EMPTY_ASSESSMENT] * 5)
        monkeypatch.setattr(assessor_agent, "build_model", lambda name: fake)
        run_assessment(s, store, unit.id, settings=_settings(tmp_path, video_mode="frames"))
    assert fake.locked_during_call, "no model call was made"
    assert not any(fake.locked_during_call), fake.locked_during_call


def test_qa_with_a_video_does_not_hold_the_write_lock_across_model_calls(
    db: tuple[Path, sessionmaker[Session]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, factory = db
    _fake_video_pipeline(monkeypatch)
    with factory() as s:
        built = qa_unit(s, tmp_path, 12, qa_model="gemini-qa-test", video_mode="frames",
                        batch_max_items=4)  # fmt: skip
        _add_video(s, built.store, built.unit, "after", "Kitchen")
        s.commit()
        ref = load_reference(built.settings)
        answer = json.dumps(
            {
                "lines": [
                    {"line_id": ln.id, "verdict": "done_as_specified", "note": ""}
                    for ln in built.lines
                ],
                "photos": [
                    {"issue_id": i.id, "resolved_as_planned": True, "note": ""}
                    for i in built.issues
                ],
                "summary": "ok",
            }
        )
        fake = _probe(path, [answer] * 20)
        monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
        run_qa(s, built.store, built.unit.id, settings=built.settings, ref=ref)
    assert fake.locked_during_call
    assert not any(fake.locked_during_call), fake.locked_during_call
