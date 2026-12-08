"""The model media adapter: video mode, labelled parts, frame caching and batching."""

import io
import re
from decimal import Decimal
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Media, MediaFrame, Unit
from reno_agents.media import MB
from reno_agents.media import adapter as adapter_mod
from reno_agents.media.adapter import MediaRef, batches, is_gemini, media_parts, use_native_video
from reno_agents.media.intake import ingest_file
from reno_agents.media.store import LocalMediaStore


@pytest.mark.parametrize(
    "model,expected",
    [
        ("gemini-pro-latest", True),
        ("gemini-flash-latest", True),
        ("gemini/gemini-pro", False),  # through LiteLLM: not native
        ("openai/gpt-vision-example", False),
        ("claude-example", False),
    ],
)
def test_is_gemini(model: str, expected: bool) -> None:
    assert is_gemini(model) is expected


@pytest.mark.parametrize(
    "model,size_mb,mode,expected",
    [
        ("gemini-pro-latest", 19, "auto", True),
        ("gemini-pro-latest", 21, "auto", False),
        ("openai/gpt-vision-example", 1, "auto", False),
        ("openai/gpt-vision-example", 1, "native", True),
        ("gemini-pro-latest", 1, "frames", False),
    ],
)
def test_video_mode(model: str, size_mb: int, mode: str, expected: bool) -> None:
    settings = Settings(video_mode=mode)  # type: ignore[arg-type]
    assert use_native_video(model, size_mb * MB, settings) is expected


def test_video_mode_limit_is_inclusive() -> None:
    assert use_native_video("gemini-pro-latest", 20 * MB, Settings()) is True
    assert use_native_video("gemini-pro-latest", 20 * MB + 1, Settings()) is False


def test_parts_are_labelled_with_media_id(
    session: Session, store: LocalMediaStore, sample_photo: Media
) -> None:
    parts, refs = media_parts(
        session, store, [sample_photo], model="gemini-pro-latest", settings=Settings()
    )
    assert parts[0].text is not None
    assert parts[0].text.startswith(f"MEDIA id={sample_photo.id}")
    blob = parts[1].inline_data
    assert blob is not None and blob.data is not None
    sent = Image.open(io.BytesIO(blob.data)).size
    assert parts[0].text == (
        f"MEDIA id={sample_photo.id} room=Kitchen kind=photo size={sent[0]}x{sent[1]}"
    )
    assert refs[0].media_id == sample_photo.id
    assert refs == [MediaRef(media_id=sample_photo.id, room="Kitchen", ts_s=None, size=sent)]
    assert len(parts) == 2
    blob = parts[1].inline_data
    assert blob is not None and blob.mime_type == "image/jpeg"


def test_unknown_room_label(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (9, 9, 9)).save(buf, format="PNG")
    m = ingest_file(
        session, store, unit_id=unit.id, filename="a.png", data=buf.getvalue(), phase="before",
        room=None, uploader_id=None, settings=settings,
    )  # fmt: skip
    parts, _ = media_parts(session, store, [m], model="gemini-pro-latest", settings=settings)
    assert parts[0].text == f"MEDIA id={m.id} room=unknown kind=photo size=8x8"


def test_photos_are_resized_for_the_model(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (400, 100), (200, 10, 10)).save(buf, format="PNG")
    m = ingest_file(
        session, store, unit_id=unit.id, filename="wide.png", data=buf.getvalue(),
        phase="before", room="Living", uploader_id=None, settings=settings,
    )  # fmt: skip
    small = settings.model_copy(update={"model_image_max_px": 100})
    parts, _ = media_parts(session, store, [m], model="gemini-pro-latest", settings=small)
    blob = parts[1].inline_data
    assert blob is not None and blob.data is not None
    assert Image.open(io.BytesIO(blob.data)).size == (100, 25)


def _fake_video(
    session: Session, store: LocalMediaStore, unit: Unit, *, size: int = 1000,
    duration: str = "10", room: str | None = "Kitchen",
) -> Media:  # fmt: skip
    m = Media(
        unit_id=unit.id, phase="before", room=room, kind="video", mime="video/mp4",
        storage_key=f"{unit.id}/v{size}{room}.mp4", sha256=f"sha-{size}-{room}", bytes=size,
        width=160, height=120, duration_s=Decimal(duration),
    )  # fmt: skip
    store.put(m.storage_key, b"\x00" * 16)
    session.add(m)
    session.flush()
    return m


def test_native_video_is_one_labelled_part(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    v = _fake_video(session, store, unit)
    parts, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=settings)
    assert [p.text for p in parts if p.text] == [f"MEDIA id={v.id} room=Kitchen kind=video"]
    blob = parts[1].inline_data
    assert blob is not None and blob.mime_type == "video/mp4"
    assert refs == [MediaRef(media_id=v.id, room="Kitchen", ts_s=None)]


def test_frames_are_cached_and_reused(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ffmpeg: frames mode extracts once, stores rows, and reuses them next time."""
    calls = {"scene": 0, "extract": 0}

    def fake_scene(path: Path, threshold: float, *, deadline: float | None = None) -> list[float]:
        calls["scene"] += 1
        assert threshold == settings.scene_threshold
        return [4.2]

    def fake_extract(
        path: Path,
        timestamps: list[float],
        out_dir: Path,
        max_px: int,
        *,
        deadline: float | None = None,
    ) -> list[tuple[float, Path]]:
        calls["extract"] += 1
        assert max_px == settings.model_image_max_px
        out = []
        for t in timestamps:
            p = out_dir / f"{t}.jpg"
            buf = io.BytesIO()
            Image.new("RGB", (16, 12), (int(t * 10), 0, 0)).save(buf, format="JPEG")
            p.write_bytes(buf.getvalue())
            out.append((t, p))
        return out

    monkeypatch.setattr(adapter_mod, "scene_change_times", fake_scene)
    monkeypatch.setattr(adapter_mod, "extract_frames", fake_extract)
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit, duration="10")

    parts, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    labels = [p.text for p in parts if p.text]
    assert labels == [
        f"MEDIA id={v.id} room=Kitchen kind=video size=16x12 t={t}s"
        for t in ("0.0", "3.0", "4.2", "6.0", "9.0")
    ]
    assert [r.ts_s for r in refs] == [0.0, 3.0, 4.2, 6.0, 9.0]
    assert [r.size for r in refs] == [(16, 12)] * 5
    rows = session.scalars(select(MediaFrame).where(MediaFrame.media_id == v.id)).all()
    assert sorted(r.ts_s for r in rows) == [Decimal(x) for x in ("0", "3", "4.2", "6", "9")]
    assert all(store.local_path(r.storage_key).exists() for r in rows)

    parts2, refs2 = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    assert calls == {"scene": 1, "extract": 1}
    assert refs2 == refs and [p.text for p in parts2] == [p.text for p in parts]
    count = session.scalar(select(func.count()).select_from(MediaFrame))
    assert count == 5


@pytest.mark.requires_ffmpeg
def test_video_as_frames_labels_each_timestamp(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    video_fixture: Path,
) -> None:
    v = ingest_file(
        session, store, unit_id=unit.id, filename="v.mp4", data=video_fixture.read_bytes(),
        phase="before", room="Bath 1", uploader_id=None, settings=settings,
    )  # fmt: skip
    frames = settings.model_copy(update={"video_mode": "frames"})
    parts, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    labels = [p.text for p in parts if p.text]
    blob = parts[1].inline_data
    assert blob is not None and blob.data is not None
    frame = Image.open(io.BytesIO(blob.data))
    assert frame.format == "JPEG"
    w, h = frame.size
    assert labels == [f"MEDIA id={v.id} room=Bath 1 kind=video size={w}x{h} t=0.0s"]
    assert refs == [MediaRef(media_id=v.id, room="Bath 1", ts_s=0.0, size=(w, h))]


def test_photo_label_gives_the_sent_size(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (3000, 2000), (20, 30, 40)).save(buf, format="JPEG")
    m = ingest_file(
        session, store, unit_id=unit.id, filename="big.jpg", data=buf.getvalue(),
        phase="before", room="Living", uploader_id=None, settings=settings,
    )  # fmt: skip
    sized = settings.model_copy(update={"model_image_max_px": 1600})
    parts, refs = media_parts(session, store, [m], model="gemini-pro-latest", settings=sized)
    assert parts[0].text is not None and parts[0].text.endswith(" size=1600x1067")
    assert refs[0].size == (1600, 1067)


def test_native_video_has_no_size(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    v = _fake_video(session, store, unit)
    parts, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=settings)
    assert parts[0].text is not None and "size=" not in parts[0].text
    assert refs[0].size is None


def test_unreadable_frame_has_no_size(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_frames(monkeypatch)
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit, duration="2")
    media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    for row in session.scalars(select(MediaFrame).where(MediaFrame.media_id == v.id)):
        store.put(row.storage_key, b"not a jpeg")
    parts, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    assert parts[0].text == f"MEDIA id={v.id} room=Kitchen kind=video t=0.0s"
    assert refs[0].size is None


# --- batches ---------------------------------------------------------------------------------


def _m(room: str | None, size: int, kind: str = "photo") -> Media:
    return Media(
        unit_id="u", phase="before", room=room, kind=kind, mime="image/jpeg",
        storage_key="k", sha256="s", bytes=size,
    )  # fmt: skip


def test_batches_respect_limits_and_group_rooms() -> None:
    kitchen = [_m("Kitchen", 10) for _ in range(5)]
    unknown = [_m(None, 10), _m(None, 10)]
    bath = [_m("Bath 1", 40), _m("Bath 1", 40), _m("Bath 1", 40)]
    video = _m("Bath 1", 500, kind="video")  # bigger than the byte limit on its own
    media = [unknown[0], kitchen[0], bath[0], kitchen[1], *kitchen[2:], unknown[1], bath[1],
             video, bath[2]]  # fmt: skip

    out = batches(media, max_items=2, max_bytes=100)

    assert out == [
        kitchen[0:2], kitchen[2:4], kitchen[4:5],
        bath[0:2], [video], [bath[2]],
        unknown,
    ]  # fmt: skip
    for batch in out:
        assert len({m.room for m in batch}) == 1
        assert len(batch) <= 2
        assert len(batch) == 1 or sum(m.bytes for m in batch) <= 100
    flat = [m for b in out for m in b]
    assert sorted(map(id, flat)) == sorted(map(id, media))


def test_batches_empty() -> None:
    assert batches([], max_items=20, max_bytes=15 * MB) == []


def _patch_frames(
    monkeypatch: pytest.MonkeyPatch, *, scene: object = None, produce: bool = True
) -> dict[str, int]:
    calls = {"scene": 0, "extract": 0}

    def fake_scene(path: Path, threshold: float, *, deadline: float | None = None) -> list[float]:
        calls["scene"] += 1
        if isinstance(scene, Exception):
            raise scene
        return []

    def fake_extract(
        path: Path,
        timestamps: list[float],
        out_dir: Path,
        max_px: int,
        *,
        deadline: float | None = None,
    ) -> list[tuple[float, Path]]:
        calls["extract"] += 1
        if not produce:
            return []
        out = []
        for t in timestamps:
            p = out_dir / f"{t}.jpg"
            buf = io.BytesIO()
            Image.new("RGB", (4, 4)).save(buf, format="JPEG")
            p.write_bytes(buf.getvalue())
            out.append((t, p))
        return out

    monkeypatch.setattr(adapter_mod, "scene_change_times", fake_scene)
    monkeypatch.setattr(adapter_mod, "extract_frames", fake_extract)
    return calls


def test_cached_frames_come_back_in_time_order(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_frames(monkeypatch)
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit, duration="20")
    _, first = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    session.expire_all()
    _, again = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    expected = [0.0, 3.0, 6.0, 9.0, 12.0, 15.0, 18.0]
    assert [r.ts_s for r in first] == expected
    assert [r.ts_s for r in again] == expected


def test_video_with_no_extractable_frame_is_an_error(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.media import MediaRejected

    _patch_frames(monkeypatch, produce=False)
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit)
    with pytest.raises(MediaRejected, match="no frames"):
        media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)


def test_scene_detection_failure_falls_back_to_interval_frames(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.media import MediaRejected

    _patch_frames(monkeypatch, scene=MediaRejected("video processing timed out"))
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit, duration="7")
    _, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    assert [r.ts_s for r in refs] == [0.0, 3.0, 6.0]


def test_concurrent_extraction_reuses_the_winners_frames(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another worker cached this video's frames while we were extracting."""
    _patch_frames(monkeypatch)
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit, duration="4")
    winner = [
        MediaFrame(media_id=v.id, ts_s=Decimal(t), storage_key=f"{unit.id}/w{t}.jpg")
        for t in ("0.0", "3.0")
    ]
    for f in winner:
        store.put(f.storage_key, b"\xff\xd8\xffW")
    real_cached = adapter_mod._cached_frames
    first = iter([[]])

    def racing(s: Session, media_id: str) -> list[MediaFrame]:
        found = next(first, None)
        if found is not None:
            s.add_all(winner)  # the other worker commits between our lookup and our insert
            s.flush()
            return found
        return real_cached(s, media_id)

    monkeypatch.setattr(adapter_mod, "_cached_frames", racing)
    parts, refs = media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    assert [r.ts_s for r in refs] == [0.0, 3.0]
    blob = parts[1].inline_data
    assert blob is not None and blob.data == b"\xff\xd8\xffW"
    assert session.scalar(select(func.count()).select_from(MediaFrame)) == 2


def test_frame_extraction_shares_one_budget(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scene pass and grabs share a whole-video deadline inside the stale window (ADV2-L6)."""
    import time

    seen: dict[str, float | None] = {}

    def fake_scene(path: Path, threshold: float, *, deadline: float | None = None) -> list[float]:
        seen["scene"] = deadline
        return []

    def fake_extract(
        path: Path,
        timestamps: list[float],
        out_dir: Path,
        max_px: int,
        *,
        deadline: float | None = None,
    ) -> list[tuple[float, Path]]:
        seen["frames"] = deadline
        p = out_dir / "0.jpg"
        Image.new("RGB", (4, 4)).save(p, format="JPEG")
        return [(0.0, p)]

    monkeypatch.setattr(adapter_mod, "scene_change_times", fake_scene)
    monkeypatch.setattr(adapter_mod, "extract_frames", fake_extract)
    frames = settings.model_copy(update={"video_mode": "frames", "job_stale_after_s": 90})
    v = _fake_video(session, store, unit, duration="10")
    start = time.monotonic()
    media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    end = time.monotonic()
    budget = 30.0  # min(600, 90 / 3)
    assert seen["scene"] is not None and seen["frames"] is not None
    # The scene pass gets at most half, so it can't starve the grabs.
    assert start + budget / 2 <= seen["scene"] <= end + budget / 2
    assert start + budget <= seen["frames"] <= end + budget


def test_model_jpeg_decode_holds_the_process_wide_lock(
    session: Session,
    store: LocalMediaStore,
    sample_photo: Media,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.media import intake

    real = adapter_mod.Image.open
    held: list[bool] = []

    def spy(*args: object, **kwargs: object) -> Image.Image:
        held.append(intake.DECODE_LOCK.locked())
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(adapter_mod.Image, "open", spy)
    media_parts(session, store, [sample_photo], model="gemini-pro-latest", settings=settings)
    assert held == [True]


def test_each_frame_extraction_writes_to_its_own_folder(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rolled-back run's leftover frames are never overwritten by a later run's (sweep safety)."""
    _patch_frames(monkeypatch)
    frames = settings.model_copy(update={"video_mode": "frames"})
    v = _fake_video(session, store, unit, duration="4")
    media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    first = {r.storage_key for r in session.scalars(select(MediaFrame))}
    # The job failed after writing the files: their rows are gone, the files stay.
    session.execute(delete(MediaFrame))
    session.expire_all()
    media_parts(session, store, [v], model="gemini-pro-latest", settings=frames)
    second = {r.storage_key for r in session.scalars(select(MediaFrame))}
    assert first and second and not first & second
    assert all(
        re.fullmatch(rf"{unit.id}/frames/{v.id}/[0-9a-f]{{8}}/\d{{6}}\.jpg", k) for k in second
    )
