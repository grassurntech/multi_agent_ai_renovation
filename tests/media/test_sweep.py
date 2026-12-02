"""The ``sweep_media`` job: delete stored files no ``media``/``media_frames`` row points at."""

import hashlib
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fake_gcs import FakeClient
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import Media, MediaFrame, Unit
from reno_agents.jobs.worker import HANDLERS, load_handlers
from reno_agents.media.gcs import GcsMediaStore
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import media_sweep
from reno_agents.services.media_sweep import ORPHAN_MIN_AGE, sweep_orphans

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
RUN = "a1b2c3d4"  # a frame extraction's folder
OLD = NOW - ORPHAN_MIN_AGE - timedelta(minutes=1)
NEW = NOW - ORPHAN_MIN_AGE + timedelta(minutes=1)


def _put(store: LocalMediaStore, key: str, when: datetime) -> None:
    store.put(key, b"x")
    ts = when.timestamp()
    os.utime(store.local_path(key), (ts, ts))


def _media(s: Session, unit: Unit, key: str, phase: str = "before") -> Media:
    m = Media(
        unit_id=unit.id, phase=phase, room="Kitchen", kind="photo", mime="image/jpeg",
        storage_key=key, sha256=hashlib.sha256(key.encode()).hexdigest(), bytes=1, width=1,
        height=1,
    )  # fmt: skip
    s.add(m)
    s.flush()
    return m


def test_orphan_age_is_one_hour() -> None:
    assert timedelta(hours=1) == ORPHAN_MIN_AGE


def test_sweep_deletes_only_old_orphans(
    session: Session, unit: Unit, store: LocalMediaStore
) -> None:
    u = unit.id
    kept_media = f"{u}/{new_id()}.jpg"
    shared_after = _media(session, unit, kept_media, phase="after")  # two rows, one file
    _media(session, unit, kept_media, phase="before")
    video = _media(session, unit, f"{u}/{new_id()}.mp4")
    kept_frame = f"{u}/frames/{video.id}/{RUN}/000030.jpg"
    session.add(MediaFrame(media_id=video.id, ts_s=Decimal("3.0"), storage_key=kept_frame))
    session.flush()
    old_orphan = f"{u}/{new_id()}.jpg"
    old_orphan_frame = f"{u}/frames/{new_id()}/{RUN}/000000.jpg"
    old_frame_tmp = f"{u}/frames/{new_id()}/{RUN}/.tmp-q1w2e3"
    old_tmp = f"{u}/.tmp-abc123"  # a crash between write and rename
    young_orphan = f"{u}/{new_id()}.mov"  # an upload whose transaction may still commit
    for key in (kept_media, video.storage_key, kept_frame, old_orphan, old_orphan_frame, old_tmp,
                old_frame_tmp):  # fmt: skip
        _put(store, key, OLD)
    _put(store, young_orphan, NEW)

    deleted = sweep_orphans(session, store, now=NOW)

    assert sorted(deleted) == sorted([old_orphan, old_orphan_frame, old_tmp, old_frame_tmp])
    for key in (kept_media, video.storage_key, kept_frame, young_orphan):
        assert store.local_path(key).exists(), key
    for key in deleted:
        assert not store.local_path(key).exists()
    assert shared_after.storage_key == kept_media


def test_sweep_leaves_files_outside_the_key_layout(
    session: Session, store: LocalMediaStore
) -> None:
    """A bucket or folder shared with something else: only our own key shapes are ever deleted."""
    foreign = ["README.txt", "backups/db.sqlite", "x/y.jpg", f"{new_id()}/notes.txt"]
    for key in foreign:
        _put(store, key, OLD)
    assert sweep_orphans(session, store, now=NOW) == []
    assert all(store.local_path(k).exists() for k in foreign)


def test_sweep_skips_symlinks(session: Session, store: LocalMediaStore, tmp_path: Path) -> None:
    target = tmp_path / "outside.jpg"
    target.write_bytes(b"keep me")
    unit_dir = store.root / new_id()
    unit_dir.mkdir(parents=True)
    link = unit_dir / f"{new_id()}.jpg"
    link.symlink_to(target)
    os.utime(link, (OLD.timestamp(), OLD.timestamp()), follow_symlinks=False)
    assert sweep_orphans(session, store, now=NOW) == []
    assert target.read_bytes() == b"keep me" and link.is_symlink()


def test_sweep_on_gcs(session: Session, unit: Unit, tmp_path: Path) -> None:
    client = FakeClient()
    store = GcsMediaStore("example-media-bucket", client=client, cache_dir=tmp_path)
    kept = f"{unit.id}/{new_id()}.jpg"
    orphan = f"{unit.id}/{new_id()}.jpg"
    _media(session, unit, kept)
    store.put(kept, b"k")
    store.put(orphan, b"o")
    for obj in client.bucket("example-media-bucket").objects.values():
        obj.updated = OLD
    assert sweep_orphans(session, store, now=NOW) == [orphan]
    assert list(client.bucket("example-media-bucket").objects) == [kept]


def test_sweep_of_a_store_that_cannot_list_does_nothing(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    class Opaque:
        def delete(self, key: str) -> None:
            raise AssertionError("must not delete")

    assert sweep_orphans(session, Opaque(), now=NOW) == []  # type: ignore[arg-type]
    assert "cannot list" in caplog.text


def test_sweep_media_handler_is_registered_and_uses_the_store(
    session: Session, unit: Unit, store: LocalMediaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "reno_agents.services.media_sweep" in load_handlers()
    assert HANDLERS["sweep_media"] is media_sweep.sweep_media
    orphan = f"{unit.id}/{new_id()}.jpg"
    _put(store, orphan, datetime.now(UTC) - timedelta(hours=2))
    ctx: Any = SimpleNamespace(store=store, settings=Settings())
    media_sweep.sweep_media(session, SimpleNamespace(unit_id=None, payload={}), ctx)  # type: ignore[arg-type]
    assert not store.local_path(orphan).exists()


def test_sweep_refuses_when_most_files_look_orphaned(
    session: Session, unit: Unit, store: LocalMediaStore
) -> None:
    """An empty or wrong database must not turn into "delete the whole media folder"."""
    from reno_agents.services.media_sweep import GUARD_MIN_FILES, SweepRefused

    keys = [f"{unit.id}/{new_id()}.jpg" for _ in range(GUARD_MIN_FILES + 5)]
    for key in keys:
        _put(store, key, OLD)  # none has a row
    with pytest.raises(SweepRefused, match="wrong database"):
        sweep_orphans(session, store, now=NOW)
    assert all(store.local_path(k).exists() for k in keys)


def test_sweep_guard_allows_a_minority_of_orphans(
    session: Session, unit: Unit, store: LocalMediaStore
) -> None:
    from reno_agents.services.media_sweep import GUARD_MIN_FILES

    kept = [f"{unit.id}/{new_id()}.jpg" for _ in range(GUARD_MIN_FILES * 2)]
    for key in kept:
        _media(session, unit, key)
        _put(store, key, OLD)
    orphans = [f"{unit.id}/{new_id()}.jpg" for _ in range(GUARD_MIN_FILES + 1)]
    for key in orphans:
        _put(store, key, OLD)
    assert sorted(sweep_orphans(session, store, now=NOW)) == sorted(orphans)


def test_sweep_guard_ignores_piled_up_orphan_frames(
    session: Session, unit: Unit, store: LocalMediaStore
) -> None:
    """Failed frame extractions leave many files; they must stay cleanable, not trip the guard."""
    from reno_agents.services.media_sweep import GUARD_MIN_FILES

    kept = f"{unit.id}/{new_id()}.mp4"
    _media(session, unit, kept)
    _put(store, kept, OLD)
    media_id = new_id()
    frames = [
        f"{unit.id}/frames/{media_id}/{new_id()[:8]}/{n:06d}.jpg"
        for n in range(GUARD_MIN_FILES * 5)
    ]
    for key in frames:
        _put(store, key, OLD)
    assert sorted(sweep_orphans(session, store, now=NOW)) == sorted(frames)
    assert store.local_path(kept).exists()
