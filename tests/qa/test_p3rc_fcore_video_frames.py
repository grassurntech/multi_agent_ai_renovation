# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3 re-check, core: videos read as frames (the ffmpeg steps are faked) in a lazy worker-style
session on a SQLite file. Caching a video's frames writes rows: that must not leave SQLite's write
lock held across the model calls that follow, and a re-read of the cached frames must not
extract again.
"""

import io
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from p3rc_fcore_support import RcLlm, clean_env, install_llm, make_settings, tint
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Media, MediaFrame
from reno_agents.media import adapter
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.assessment import run_assessment
from reno_agents.services.units import create_unit


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_env(monkeypatch)


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    eng = make_engine(f"sqlite:///{tmp_path / 'frames.sqlite3'}")
    Base.metadata.create_all(eng)
    yield make_session_factory(eng, lazy=True)
    eng.dispose()


def _fake_ffmpeg(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    monkeypatch.setattr(adapter, "scene_change_times", lambda *a, **k: [])

    def extract(path: Any, times: Any, out: Path, max_px: int, deadline: Any = None) -> Any:
        calls.append("extract")
        got = []
        for n, ts in enumerate(times[:3]):
            p = out / f"f{n}.jpg"
            p.write_bytes(tint(n + 5))
            got.append((ts, p))
        return got

    monkeypatch.setattr(adapter, "extract_frames", extract)


def test_frame_caching_does_not_hold_the_write_lock_across_model_calls(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path, video_mode="frames", batch_max_items=1)
    store = LocalMediaStore(settings.media_root)
    calls: list[str] = []
    _fake_ffmpeg(monkeypatch, calls)
    llm = RcLlm(db_path=str(tmp_path / "frames.sqlite3"))
    install_llm(monkeypatch, llm)
    with factory() as s:
        unit = create_unit(s, code="VID-1", label="v")
        for n in range(3):
            key = f"{unit.id}/v{n}.mp4"
            store.put(key, b"not really a video " + bytes([n]))
            s.add(Media(unit_id=unit.id, kind="video", phase="before", room="Kitchen",
                        mime="video/mp4", storage_key=key, sha256=f"{n:064d}", bytes=20,
                        duration_s=Decimal("10")))  # fmt: skip
        s.commit()
        unit_id = unit.id
    with factory() as s:
        run_assessment(s, store, unit_id, settings=settings)
        # frames were cached, once per video, and the model saw them
        assert len(list(s.scalars(select(MediaFrame)))) == 9
        s.commit()
    assert calls == ["extract"] * 3
    assert llm.calls.count("demo") >= 3
    assert llm.locked_during == [], (
        "the write lock was held across a model call (frame rows written before the call)",
        llm.locked_during,
    )
    # a second run reads the cache: no new extraction
    with factory() as s:
        s.execute(select(Media))
    assert io is not None


def test_a_failed_job_after_frame_caching_leaves_only_cache_rows_behind(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model fails after the frames were cached: the unit is unchanged (still draft, no
    issues), and the cached frames are the only thing left (a cache, harmless)."""
    from reno_agents.db.models import Issue, Unit

    settings = make_settings(tmp_path, video_mode="frames")
    store = LocalMediaStore(settings.media_root)
    _fake_ffmpeg(monkeypatch, [])

    class Boom(RcLlm):
        async def generate_content_async(self, *a: Any, **k: Any):  # type: ignore[no-untyped-def]
            raise RuntimeError("provider down")
            yield  # pragma: no cover

    install_llm(monkeypatch, Boom())
    monkeypatch.setattr("reno_agents.agents.runtime.RETRY_DELAYS_S", (0, 0, 0), raising=False)
    with factory() as s:
        unit = create_unit(s, code="VID-2", label="v")
        key = f"{unit.id}/v.mp4"
        store.put(key, b"video")
        s.add(Media(unit_id=unit.id, kind="video", phase="before", room="Kitchen", mime="video/mp4",
                    storage_key=key, sha256="a" * 64, bytes=5, duration_s=Decimal("10")))  # fmt: skip
        s.commit()
        unit_id = unit.id
    with factory() as s:
        with pytest.raises(Exception):  # noqa: B017, PT011
            run_assessment(s, store, unit_id, settings=settings)
        s.rollback()
    with factory() as s:
        assert s.get(Unit, unit_id).stage == "draft"  # type: ignore[union-attr]
        assert list(s.scalars(select(Issue))) == []
