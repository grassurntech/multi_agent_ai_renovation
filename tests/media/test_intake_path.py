"""``ingest_path`` and ``put_file``: the streaming route for big files (Review Focus 1).

A video is never read into memory whole: it is cleaned and stored from files. These tests fake
ffmpeg (it isn't installed everywhere), so they pin the data flow, not the cleaning itself.
"""

import tracemalloc
from decimal import Decimal
from pathlib import Path

import pytest
from fake_gcs import FakeClient
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Media, Unit
from reno_agents.media import intake
from reno_agents.media.gcs import GcsMediaStore
from reno_agents.media.intake import Ingested, MediaRejected, ingest_file, ingest_path
from reno_agents.media.store import LocalMediaStore
from reno_agents.media.video import VideoInfo

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "media"
MOV_HEAD = b"\x00\x00\x00\x14ftypqt  "


def _fake_ffmpeg(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Path] | None = None) -> None:
    def fake_strip(src: Path, dst: Path) -> None:
        if seen is not None:
            seen["src"], seen["dst"] = src, dst
        with src.open("rb") as fin, dst.open("wb") as fout:  # a stream copy, in chunks
            while chunk := fin.read(1 << 20):
                fout.write(chunk)

    monkeypatch.setattr(intake, "strip_video_metadata", fake_strip)
    monkeypatch.setattr(
        intake, "probe", lambda p: VideoInfo(duration_s=Decimal("3"), width=160, height=120)
    )


def _ingest(
    s: Session, store: LocalMediaStore, unit: Unit, settings: Settings, path: Path
) -> Media:
    return _ingest_ex(s, store, unit, settings, path).media


def _ingest_ex(
    s: Session, store: LocalMediaStore, unit: Unit, settings: Settings, path: Path
) -> Ingested:
    return ingest_path(
        s, store, unit_id=unit.id, filename="x", path=path, phase="before", room="Kitchen",
        uploader_id=None, settings=settings,
    )  # fmt: skip


def test_put_file_local_copies_by_chunks_and_replaces(
    store: LocalMediaStore, tmp_path: Path
) -> None:
    src = tmp_path / "big.bin"
    src.write_bytes(b"abc" * 1000)
    store.put_file("u1/m1.mp4", src)
    assert store.get("u1/m1.mp4") == b"abc" * 1000
    src.write_bytes(b"new")
    store.put_file("u1/m1.mp4", src)  # overwrite
    assert store.get("u1/m1.mp4") == b"new"
    with pytest.raises(ValueError):
        store.put_file("../escape.mp4", src)
    assert not [p for p in store.root.rglob(".tmp-*")]


def test_put_file_gcs_uploads_the_file(tmp_path: Path) -> None:
    client = FakeClient()
    gcs = GcsMediaStore("example-media-bucket", client=client, cache_dir=tmp_path / "cache")
    src = tmp_path / "v.mp4"
    src.write_bytes(b"video-bytes")
    gcs.put_file("u1/m1.mp4", src)
    assert gcs.get("u1/m1.mp4") == b"video-bytes"


def test_ingest_path_photo_matches_ingest_file(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings, tmp_path: Path
) -> None:
    data = (FIXTURES / "photo_gps.jpg").read_bytes()
    f = tmp_path / "upload.part"
    f.write_bytes(data)
    first = _ingest_ex(session, store, unit, settings, f)
    via_path = first.media
    assert first.created
    again = _ingest_ex(session, store, unit, settings, f)
    assert again.media.id == via_path.id and not again.created  # the same file: not new
    via_bytes = ingest_file(
        session, store, unit_id=unit.id, filename="x", data=data, phase="before",
        room="Kitchen", uploader_id=None, settings=settings,
    )  # fmt: skip
    assert via_path.id == via_bytes.id  # same stripped bytes, same phase: the existing row
    assert via_path.mime == "image/jpeg"


def test_ingest_path_video_streams_clean_file_to_the_store(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Path] = {}
    _fake_ffmpeg(monkeypatch, seen)
    f = tmp_path / "upload.part"  # no suffix: the type comes from the bytes
    f.write_bytes(MOV_HEAD + b"BODY" * 100)
    m = _ingest(session, store, unit, settings, f)
    assert m.kind == "video" and m.mime == "video/quicktime" and m.storage_key.endswith(".mov")
    assert store.get(m.storage_key) == MOV_HEAD + b"BODY" * 100
    assert m.bytes == len(MOV_HEAD) + 400 and len(m.sha256) == 64
    assert (m.width, m.height) == (160, 120)
    assert f.exists()  # the caller's file is never consumed
    assert not seen["src"].exists() and not seen["dst"].exists()  # work files cleaned up


def test_ingest_path_video_peak_memory_is_far_below_the_file_size(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ffmpeg(monkeypatch)
    f = tmp_path / "upload.part"
    with f.open("wb") as fh:
        fh.write(MOV_HEAD)
        for _ in range(48):  # 48 MB: 12x the 4 MB allowance below
            fh.write(b"\x01" * (1 << 20))
    tracemalloc.start()
    try:
        _ingest(session, store, unit, settings, f)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * (1 << 20), f"peak {peak / 2**20:.1f} MB"


def test_ingest_path_refuses_oversize_video_by_file_size_first(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*a: object, **k: object) -> None:
        raise AssertionError("must not process an over-limit file")

    monkeypatch.setattr(intake, "strip_video_metadata", never)
    f = tmp_path / "upload.part"
    f.write_bytes(MOV_HEAD + b"\x00" * 64)
    with pytest.raises(MediaRejected, match="too large"):
        _ingest(session, store, unit, settings.model_copy(update={"max_video_mb": 0}), f)


def test_ingest_path_unknown_type_is_rejected(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings, tmp_path: Path
) -> None:
    f = tmp_path / "upload.part"
    f.write_bytes(b"MZ not a photo or video at all")
    with pytest.raises(MediaRejected, match="unsupported"):
        _ingest(session, store, unit, settings, f)
    assert not any(p.is_file() for p in store.root.rglob("*"))


def test_ingest_path_failed_video_leaves_no_object(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(src: Path, dst: Path) -> None:
        raise MediaRejected("corrupt or unreadable video")

    monkeypatch.setattr(intake, "strip_video_metadata", broken)
    f = tmp_path / "upload.part"
    f.write_bytes(MOV_HEAD + b"x" * 100)
    with pytest.raises(MediaRejected, match="corrupt"):
        _ingest(session, store, unit, settings, f)
    assert not any(p.is_file() for p in store.root.rglob("*"))
