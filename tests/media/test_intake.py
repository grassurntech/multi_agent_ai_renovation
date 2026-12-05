"""Safe intake: content-sniffed types, size and pixel limits, metadata stripping, dedup."""

import io
import json
import subprocess
import time
from decimal import Decimal
from pathlib import Path

import pytest
from PIL import ExifTags, Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Media, Unit
from reno_agents.media.intake import (
    ALLOWED,
    IngestResult,
    MediaRejected,
    detect_mime,
    ingest_file,
    ingest_many,
    normalize_room,
)
from reno_agents.media.store import LocalMediaStore, MediaStore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "media"
GPS_TAG = 34853


def _fx(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _ingest(
    s: Session,
    store: MediaStore,
    unit: Unit,
    settings: Settings,
    data: bytes,
    filename: str = "f.jpg",
    room: str | None = "Kitchen",
) -> Media:
    return ingest_file(
        s,
        store,
        unit_id=unit.id,
        filename=filename,
        data=data,
        phase="before",
        room=room,
        uploader_id=None,
        settings=settings,
    )


def _count(s: Session) -> int:
    return s.scalar(select(func.count()).select_from(Media)) or 0


# --- detection -------------------------------------------------------------------------------


def test_detect_mime_by_content_only() -> None:
    assert detect_mime(_fx("photo_gps.jpg")) == "image/jpeg"
    assert detect_mime(_fx("png_named.jpg")) == "image/png"
    assert detect_mime(_fx("photo_gps.heic")) == "image/heic"
    assert detect_mime(_fx("text_named.mp4")) is None
    assert detect_mime(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00") == "video/mp4"
    assert detect_mime(b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00") == "video/quicktime"
    assert detect_mime(b"") is None
    for brand in (b"iso3", b"iso8", b"3gp4", b"3g2a", b"MSNV", b"XAVC"):
        assert detect_mime(b"\x00\x00\x00\x18ftyp" + brand) == "video/mp4", brand
    assert detect_mime(b"\x00\x00\x00\x18ftypmif2") == "image/heif"
    assert set(ALLOWED) == {
        "image/jpeg", "image/png", "image/heic", "image/heif", "video/mp4", "video/quicktime",
    }  # fmt: skip


# --- photos ----------------------------------------------------------------------------------


def test_jpeg_gps_is_stripped(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    original = Image.open(io.BytesIO(_fx("photo_gps.jpg")))
    assert GPS_TAG in original.getexif()  # the fixture really carries GPS

    m = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    stored = Image.open(io.BytesIO(store.get(m.storage_key)))
    exif = stored.getexif()
    assert GPS_TAG not in exif
    assert len(exif) == 0
    assert m.mime == "image/jpeg" and m.kind == "photo"
    assert (m.width, m.height) == (64, 48)
    assert m.storage_key == f"{unit.id}/{m.id}.jpg"


def test_heic_becomes_jpeg_without_gps(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    assert GPS_TAG in Image.open(io.BytesIO(_fx("photo_gps.heic"))).getexif()
    m = _ingest(session, store, unit, settings, _fx("photo_gps.heic"), filename="IMG_0001.HEIC")
    assert m.mime == "image/jpeg"
    assert m.storage_key.endswith(".jpg")
    stored = Image.open(io.BytesIO(store.get(m.storage_key)))
    assert stored.format == "JPEG"
    assert len(stored.getexif()) == 0


def test_png_has_no_text_chunks_or_exif(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "secret note")
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "ExampleCam"
    buf = io.BytesIO()
    Image.new("RGBA", (10, 8), (1, 2, 3, 4)).save(buf, format="PNG", pnginfo=info, exif=exif)

    m = _ingest(session, store, unit, settings, buf.getvalue())
    data = store.get(m.storage_key)
    stored = Image.open(io.BytesIO(data))
    assert stored.format == "PNG" and m.mime == "image/png"
    assert b"tEXt" not in data and b"iTXt" not in data and b"zTXt" not in data
    assert b"eXIf" not in data
    assert len(stored.getexif()) == 0


def test_exif_orientation_is_applied(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6  # rotate 90 CW to display
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (10, 20, 30)).save(buf, format="JPEG", exif=exif.tobytes())

    m = _ingest(session, store, unit, settings, buf.getvalue())
    assert (m.width, m.height) == (48, 64)
    stored = Image.open(io.BytesIO(store.get(m.storage_key)))
    assert stored.size == (48, 64)
    assert ExifTags.Base.Orientation not in stored.getexif()


def test_extension_lies_are_judged_by_content(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    m = _ingest(session, store, unit, settings, _fx("png_named.jpg"), filename="photo.jpg")
    assert m.mime == "image/png"
    assert m.storage_key.endswith(".png")

    with pytest.raises(MediaRejected) as err:
        _ingest(session, store, unit, settings, _fx("text_named.mp4"), filename="clip.mp4")
    assert "unsupported" in err.value.reason


def test_truncated_image_rejected(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    with pytest.raises(MediaRejected) as err:
        _ingest(session, store, unit, settings, _fx("truncated.jpg"))
    assert "corrupt" in err.value.reason
    assert _count(session) == 0
    assert not any(settings.media_root.rglob("*.*"))


def test_oversize_rejected_before_decode(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_decode(*args: object, **kwargs: object) -> None:
        raise AssertionError("decoded an oversized file")

    monkeypatch.setattr(Image, "open", no_decode)
    tiny_limit = settings.model_copy(update={"max_photo_mb": 0})
    with pytest.raises(MediaRejected) as err:
        _ingest(session, store, unit, tiny_limit, _fx("photo_gps.jpg"))
    assert "too large" in err.value.reason
    assert _count(session) == 0


def test_oversize_video_rejected_before_processing(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    tiny_limit = settings.model_copy(update={"max_video_mb": 0})
    with pytest.raises(MediaRejected, match="too large"):
        _ingest(session, store, unit, tiny_limit, b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)


def test_decompression_bomb_rejected(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buf = io.BytesIO()
    Image.new("1", (10_000, 10_000)).save(buf, format="PNG")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1_000_000)
    with pytest.raises(MediaRejected) as err:
        _ingest(session, store, unit, settings, buf.getvalue())
    assert "too many pixels" in err.value.reason
    assert _count(session) == 0


def test_bomb_between_one_and_two_times_limit_is_rejected(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pillow only warns between 1x and 2x its limit; intake must still refuse.
    buf = io.BytesIO()
    Image.new("1", (1_200, 1_000)).save(buf, format="PNG")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1_000_000)
    with pytest.raises(MediaRejected, match="too many pixels"):
        _ingest(session, store, unit, settings, buf.getvalue())


def test_intake_sets_80_megapixel_limit() -> None:
    assert Image.MAX_IMAGE_PIXELS == 80_000_000


def test_same_file_twice_is_deduplicated(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    first = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    second = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"), filename="copy.jpg")
    assert second.id == first.id
    assert _count(session) == 1
    assert len(list(settings.media_root.rglob("*.jpg"))) == 1


def test_resending_a_file_with_a_room_fills_only_a_missing_room(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    first = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"), room=None)
    assert first.room is None

    assert _ingest(session, store, unit, settings, _fx("photo_gps.jpg"), room="").room is None
    again = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"), room="Living")
    third = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"), room="Kitchen")

    assert again.id == third.id == first.id
    session.expire_all()
    assert first.room == "Living"  # filled once; a room already given is kept
    assert _count(session) == 1


def test_sha256_is_of_stored_bytes(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    import hashlib

    m = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    stored = store.get(m.storage_key)
    assert m.sha256 == hashlib.sha256(stored).hexdigest()
    assert m.bytes == len(stored)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Kitchen", "Kitchen"),
        ("  bath 1 ", "Bath 1"),
        ("Garage", "Other"),
        ("living room", "Living"),  # TD-017: a trailing "room" is dropped before matching
        (" Kitchen  Room ", "Kitchen"),
        ("Garage room", "Other"),
        ("room", "Other"),
        ("x" * 200, "Other"),
        (None, None),
        ("   ", None),
    ],
)
def test_room_labels_normalized(raw: str | None, expected: str | None) -> None:
    assert normalize_room(raw) == expected


def test_unknown_room_is_stored_as_other(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    m = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"), room="Garage; DROP TABLE")
    assert m.room == "Other"


def test_bad_phase_raises(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    with pytest.raises(ValueError, match="phase"):
        ingest_file(
            session, store, unit_id=unit.id, filename="a.jpg", data=_fx("photo_gps.jpg"),
            phase="during", room=None, uploader_id=None, settings=settings,
        )  # fmt: skip


# --- many files ------------------------------------------------------------------------------


def test_ingest_many_continues_past_bad_file_and_caps_count(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = [
        ("a.jpg", _fx("photo_gps.jpg"), "Kitchen"),
        ("b.jpg", _fx("truncated.jpg"), "Kitchen"),
        ("c.png", _fx("png_named.jpg"), None),
    ]
    result = ingest_many(
        session, store, unit_id=unit.id, files=files, phase="before", uploader_id=None,
        settings=settings,
    )  # fmt: skip
    assert isinstance(result, IngestResult)
    assert len(result.stored) == 2
    assert [name for name, _ in result.rejected] == ["b.jpg"]
    assert "corrupt" in result.rejected[0][1]

    from reno_agents.media import intake

    def must_not_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("read a file of an over-limit upload")

    monkeypatch.setattr(intake, "ingest_file", must_not_read)
    too_many = [(f"{i}.jpg", bytes([i]) * 8, None) for i in range(101)]
    before = _count(session)
    with pytest.raises(MediaRejected, match="at most 100"):
        ingest_many(
            session, store, unit_id=unit.id, files=too_many, phase="before", uploader_id=None,
            settings=settings,
        )  # fmt: skip
    assert _count(session) == before


def test_ingest_many_lists_a_duplicate_once(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    files = [("a.jpg", _fx("photo_gps.jpg"), None), ("b.jpg", _fx("photo_gps.jpg"), None)]
    result = ingest_many(
        session, store, unit_id=unit.id, files=files, phase="before", uploader_id=None,
        settings=settings,
    )  # fmt: skip
    assert len(result.stored) == 1 and result.rejected == []


# --- store -----------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["../x", "a/../../x", "/etc/passwd", "", "."])
def test_store_rejects_path_traversal(tmp_path: Path, key: str) -> None:
    store = LocalMediaStore(tmp_path / "root")
    with pytest.raises(ValueError):
        store.put(key, b"")
    with pytest.raises(ValueError):
        store.local_path(key)


def test_store_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    store = LocalMediaStore(root)
    with pytest.raises(ValueError):
        store.put("link/x.jpg", b"data")
    assert not (outside / "x.jpg").exists()


def test_store_round_trip_and_delete(tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "root")
    store.put("u1/m1.jpg", b"abc")
    assert store.get("u1/m1.jpg") == b"abc"
    assert store.local_path("u1/m1.jpg") == (tmp_path / "root" / "u1" / "m1.jpg").resolve()
    store.delete("u1/m1.jpg")
    assert not store.local_path("u1/m1.jpg").exists()
    store.delete("u1/m1.jpg")  # deleting twice is fine


# --- video -----------------------------------------------------------------------------------


LOCATION_KEYS = ("location", "location-eng", "com.apple.quicktime.location.ISO6709")


def _all_tags(path: Path) -> dict[str, str]:
    """Format tags plus every stream's tags, from ffprobe."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         str(path)],
        check=True, capture_output=True, text=True, timeout=120,
    ).stdout  # fmt: skip
    data = json.loads(out)
    tags: dict[str, str] = dict(data["format"].get("tags", {}))
    for stream in data.get("streams", []):
        tags.update(stream.get("tags", {}))
    return tags


@pytest.mark.requires_ffmpeg
@pytest.mark.parametrize(
    "fixture_name,mime", [("video_fixture", "video/mp4"), ("mov_fixture", "video/quicktime")]
)
def test_video_location_tag_removed(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    fixture_name: str,
    mime: str,
    request: pytest.FixtureRequest,
) -> None:
    video: Path = request.getfixturevalue(fixture_name)
    assert "location" in _all_tags(video)  # the fixture really carries a location
    m = _ingest(session, store, unit, settings, video.read_bytes(), filename=video.name)
    stored_tags = _all_tags(store.local_path(m.storage_key))
    assert not [k for k in stored_tags if k in LOCATION_KEYS or "location" in k.lower()]
    assert m.kind == "video" and m.mime == mime
    assert m.duration_s is not None and Decimal("2.9") <= m.duration_s <= Decimal("3.1")
    assert m.duration_s == m.duration_s.quantize(Decimal("0.000001"))
    assert (m.width, m.height) == (160, 120)


def test_video_path_stores_stripped_bytes(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ffmpeg: the stored bytes are what stripping produced, never the upload."""
    from reno_agents.media import intake
    from reno_agents.media.video import VideoInfo

    seen: dict[str, Path] = {}

    def fake_strip(src: Path, dst: Path) -> None:
        seen["src"], seen["dst"] = src, dst
        dst.write_bytes(b"\x00\x00\x00\x14ftypqt  STRIPPED")

    def fake_probe(path: Path) -> VideoInfo:
        assert path == seen["dst"]
        return VideoInfo(duration_s=Decimal("3.033333"), width=160, height=120)

    monkeypatch.setattr(intake, "strip_video_metadata", fake_strip)
    monkeypatch.setattr(intake, "probe", fake_probe)
    upload = b"\x00\x00\x00\x14ftypqt  ORIGINAL-WITH-GPS"
    m = _ingest(session, store, unit, settings, upload, filename="IMG_0002.MOV")
    assert store.get(m.storage_key) == b"\x00\x00\x00\x14ftypqt  STRIPPED"
    assert m.mime == "video/quicktime" and m.storage_key.endswith(".mov")
    assert m.duration_s == Decimal("3.033333") and (m.width, m.height) == (160, 120)
    assert not seen["src"].exists() and not seen["dst"].exists()  # temp files cleaned up


def test_multi_picture_jpeg_is_accepted(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    """Phone JPEGs often carry an MPF index; Pillow opens those as "MPO". Only frame 1 is kept."""
    buf = io.BytesIO()
    first = Image.new("RGB", (32, 24), (10, 200, 10))
    first.save(buf, format="MPO", save_all=True, append_images=[Image.new("RGB", (8, 6))])
    assert Image.open(io.BytesIO(buf.getvalue())).format == "MPO"

    m = _ingest(session, store, unit, settings, buf.getvalue())
    stored = Image.open(io.BytesIO(store.get(m.storage_key)))
    assert stored.format == "JPEG" and stored.size == (32, 24)
    assert getattr(stored, "n_frames", 1) == 1


def test_duplicate_race_returns_existing_row(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another worker stored the same file between our lookup and our insert."""
    from reno_agents.media import intake

    first = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    real = intake._existing
    misses = iter([None])
    monkeypatch.setattr(
        intake,
        "_existing",
        lambda s, unit_id, sha, phase: next(misses, real(s, unit_id, sha, phase)),
    )

    again = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    assert again.id == first.id
    assert _count(session) == 1
    assert len(list(settings.media_root.rglob("*.jpg"))) == 1  # the loser's file is removed


def test_failed_insert_rolls_back_only_that_file(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    """A DB error is not hidden, but it undoes only its own file: no orphan, earlier rows kept."""
    from sqlalchemy.exc import IntegrityError

    kept = _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    missing_unit = "00000000-0000-4000-8000-000000000000"
    with pytest.raises(IntegrityError):
        ingest_file(
            session, store, unit_id=missing_unit, filename="b.png", data=_fx("png_named.jpg"),
            phase="before", room=None, uploader_id=None, settings=settings,
        )  # fmt: skip
    assert session.get(Media, kept.id) is not None
    assert _count(session) == 1
    assert sorted(p.name for p in settings.media_root.rglob("*.*")) == [f"{kept.id}.jpg"]


def test_stored_files_are_readable_by_other_users(tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "root")
    store.put("u/m.jpg", b"x")
    assert store.local_path("u/m.jpg").stat().st_mode & 0o044 == 0o044


# --- Phase 3: dedupe per phase, ICC profiles, one decode at a time (TD-009, F-4/ADV2-L3) -----


def _ingest_phase(
    s: Session, store: MediaStore, unit: Unit, settings: Settings, data: bytes, phase: str
) -> Media:
    return ingest_file(
        s, store, unit_id=unit.id, filename="f.jpg", data=data, phase=phase, room="Kitchen",
        uploader_id=None, settings=settings,
    )  # fmt: skip


def test_same_bytes_as_before_and_after_gives_two_rows(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    before = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "before")
    after = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "after")
    again = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "after")
    assert (before.phase, after.phase) == ("before", "after")
    assert after.id != before.id and again.id == after.id
    assert after.storage_key == before.storage_key and after.sha256 == before.sha256
    assert _count(session) == 2
    assert len(list(settings.media_root.rglob("*.jpg"))) == 1  # the bytes are stored once


def test_failed_insert_of_a_shared_key_keeps_the_file(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The after row borrows the before row's file: losing its insert must not delete that file."""
    from reno_agents.media import intake

    before = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "before")
    monkeypatch.setattr(intake, "_existing", lambda *a: None)  # never sees the winner

    def boom(obj: object) -> None:
        raise RuntimeError("insert failed")

    monkeypatch.setattr(session, "add", boom)
    with pytest.raises(RuntimeError, match="insert failed"):
        _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "after")
    assert store.local_path(before.storage_key).exists()


def test_after_upload_race_returns_the_winning_after_row(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.media import intake

    before = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "before")
    after = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "after")
    real = intake._existing
    misses = iter([None])
    monkeypatch.setattr(
        intake,
        "_existing",
        lambda s, unit_id, sha, phase: next(misses, real(s, unit_id, sha, phase)),
    )
    again = _ingest_phase(session, store, unit, settings, _fx("photo_gps.jpg"), "after")
    assert again.id == after.id
    assert store.local_path(before.storage_key).exists()  # the shared file survives the race
    assert _count(session) == 2


def _icc(space: str = "sRGB") -> bytes:
    from PIL import ImageCms

    return ImageCms.ImageCmsProfile(ImageCms.createProfile(space)).tobytes()  # type: ignore[arg-type]


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_icc_profile_kept(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings, fmt: str
) -> None:
    """The colour profile is colour, not metadata: dropping it shifts colours (TD-009)."""
    icc = _icc()
    buf = io.BytesIO()
    Image.new("RGB", (16, 12), (200, 30, 40)).save(buf, format=fmt, icc_profile=icc)
    m = _ingest(session, store, unit, settings, buf.getvalue())
    stored = Image.open(io.BytesIO(store.get(m.storage_key)))
    assert stored.info.get("icc_profile") == icc
    assert len(stored.getexif()) == 0


def test_icc_profile_of_another_colour_space_is_dropped(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    """A profile that doesn't describe the stored pixels (here Lab on RGB) would mis-colour them."""
    buf = io.BytesIO()
    Image.new("RGB", (16, 12), (1, 2, 3)).save(buf, format="JPEG", icc_profile=_icc("LAB"))
    m = _ingest(session, store, unit, settings, buf.getvalue())
    assert "icc_profile" not in Image.open(io.BytesIO(store.get(m.storage_key))).info


def test_unparseable_icc_profile_is_dropped(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (16, 12)).save(buf, format="JPEG", icc_profile=b"not a profile " * 20)
    m = _ingest(session, store, unit, settings, buf.getvalue())
    assert "icc_profile" not in Image.open(io.BytesIO(store.get(m.storage_key))).info


def test_oversized_icc_profile_is_dropped(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.media import intake

    monkeypatch.setattr(intake, "ICC_MAX_BYTES", 100)
    buf = io.BytesIO()
    Image.new("RGB", (16, 12)).save(buf, format="JPEG", icc_profile=_icc())
    m = _ingest(session, store, unit, settings, buf.getvalue())
    assert "icc_profile" not in Image.open(io.BytesIO(store.get(m.storage_key))).info


def test_photo_decode_holds_the_process_wide_lock(
    session: Session,
    store: LocalMediaStore,
    unit: Unit,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One full-size decode at a time per process caps peak memory (TD-009)."""
    from reno_agents.media import intake

    real = intake.ImageOps.exif_transpose
    held: list[bool] = []

    def spy(img: Image.Image) -> Image.Image:
        held.append(intake.DECODE_LOCK.locked())
        return real(img)

    monkeypatch.setattr(intake.ImageOps, "exif_transpose", spy)
    _ingest(session, store, unit, settings, _fx("photo_gps.jpg"))
    assert held == [True]
    assert not intake.DECODE_LOCK.locked()


def test_photo_decodes_never_overlap(
    store: LocalMediaStore, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from reno_agents.media import intake

    real = intake.ImageOps.exif_transpose
    active = 0
    peak = 0
    guard = threading.Lock()

    def slow(img: Image.Image) -> Image.Image:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with guard:
            active -= 1
        return real(img)

    monkeypatch.setattr(intake.ImageOps, "exif_transpose", slow)
    data = _fx("photo_gps.jpg")
    threads = [
        threading.Thread(target=intake._clean_photo, args=(data, "image/jpeg")) for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1


@pytest.mark.parametrize(
    ("typed", "room"),
    [
        ("Bathroom", "Bath 1"),
        ("bath", "Bath 1"),
        ("BEDROOM", "Bedroom 1"),
        ("Bath 2", "Bath 2"),
        ("living room", "Living"),
        ("Master bedroom", "Other"),
        ("Hallway", "Other"),
    ],
)
def test_normalize_room_maps_common_names(typed: str, room: str) -> None:
    assert normalize_room(typed) == room
