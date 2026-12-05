"""Safe intake of uploaded photos and videos.

The type comes from the file's bytes, never its name. Every stored file is re-encoded (photos)
or re-muxed (videos) with all metadata dropped, so no EXIF/GPS or container location survives.
A photo keeps only its ICC colour profile, when it describes the stored pixels.

Memory: a photo is decoded under ``DECODE_LOCK``, one at a time per process. While it's cleaned,
at most two full-size copies are alive (the decoded image, then the bare copy that is encoded),
so the peak is about twice the decoded size: ~480 MB for an 80 MP RGB photo (~640 MB with
alpha), plus the encoded output. Uploads beyond the first wait instead of stacking up (TD-009).
"""

import hashlib
import io
import os
import shutil
import tempfile
import threading
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Final, NamedTuple

import pillow_heif
from PIL import Image, ImageCms, ImageOps
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import Media, Unit
from reno_agents.domain.enums import Stage
from reno_agents.media import MB, MediaRejected
from reno_agents.media.store import MediaStore
from reno_agents.media.video import probe, strip_video_metadata

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = 80_000_000

__all__ = [
    "ALLOWED",
    "DECODE_LOCK",
    "ROOMS",
    "ROOM_ALIASES",
    "IngestResult",
    "Ingested",
    "MediaRejected",
    "detect_mime",
    "ingest_file",
    "ingest_many",
    "ingest_path",
    "normalize_room",
]

ALLOWED: Final = frozenset(
    {"image/jpeg", "image/png", "image/heic", "image/heif", "video/mp4", "video/quicktime"}
)
ROOMS: Final = (
    "Kitchen", "Bath 1", "Bath 2", "Bedroom 1", "Bedroom 2", "Bedroom 3",
    "Living", "Entry", "Exterior", "Other",
)  # fmt: skip
# Common words people (and the model) use for a room, matched only when no listed room is.
ROOM_ALIASES: Final[Mapping[str, str]] = {
    "bath": "Bath 1",
    "bathroom": "Bath 1",
    "bedroom": "Bedroom 1",
}
PHASES: Final = frozenset({"before", "progress", "after"})
ROOM_MAX_CHARS: Final = 40
JPEG_QUALITY: Final = 92
ICC_MAX_BYTES = 256 * 1024  # real profiles are KBs; anything bigger is dropped, not stored
# One full-size image decode at a time per process (intake here, model resizing in ``adapter``).
DECODE_LOCK: Final = threading.Lock()
# The ICC colour space a profile must declare to describe pixels of each output mode.
_ICC_SPACE = {"RGB": "RGB ", "RGBA": "RGB ", "L": "GRAY", "LA": "GRAY"}

_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis"}
_HEIF_BRANDS = {b"mif1", b"mif2", b"msf1", b"heif"}
_QT_BRANDS = {b"qt  "}
_MP4_BRANDS = {
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"iso7", b"iso8", b"iso9",
    b"mp41", b"mp42", b"avc1", b"M4V ", b"dash", b"MSNV", b"XAVC",
    b"3gp4", b"3gp5", b"3gp6", b"3g2a",
}  # fmt: skip
# Pillow's format name(s) each sniffed type may open as. "MPO" is a JPEG with an MPF index
# (common on phones); only its first picture is kept.
_PIL_FORMATS = {
    "image/jpeg": {"JPEG", "MPO"},
    "image/png": {"PNG"},
    "image/heic": {"HEIF"},
    "image/heif": {"HEIF"},
}
_EXT = {"image/jpeg": "jpg", "image/png": "png", "video/mp4": "mp4", "video/quicktime": "mov"}


def detect_mime(data: bytes) -> str | None:
    """The media type from magic bytes alone; ``None`` if it isn't one we accept."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in _HEIC_BRANDS:
            return "image/heic"
        if brand in _HEIF_BRANDS:
            return "image/heif"
        if brand in _QT_BRANDS:
            return "video/quicktime"
        if brand in _MP4_BRANDS:
            return "video/mp4"
    return None


def normalize_room(room: str | None) -> str | None:
    """Trim to 40 characters and map onto the fixed room list; anything unknown is ``Other``.

    Matching ignores case and repeated spaces, and drops a trailing word "room", so a typed
    ``living room`` is ``Living`` (TD-017); ``bathroom`` and ``bedroom`` mean the first of each
    (``ROOM_ALIASES``). Migration 0003 holds a frozen copy of the rule without the aliases.
    """
    if room is None:
        return None
    label = " ".join(room.strip()[:ROOM_MAX_CHARS].split())
    if not label:
        return None
    key = label.casefold()
    candidates = [key]
    if key.endswith(" room"):
        candidates.append(key.removesuffix(" room"))
    for candidate in candidates:
        for known in ROOMS:
            if candidate == known.casefold():
                return known
    for candidate in candidates:
        if candidate in ROOM_ALIASES:
            return ROOM_ALIASES[candidate]
    return "Other"


class Ingested(NamedTuple):
    """A stored file's row, and whether this call created it (False: the same file was there).

    ``room_filled``: the file was there without a room, and this call gave it one.
    """

    media: Media
    created: bool
    room_filled: bool = False


@dataclass
class _Clean:
    """A cleaned file: a photo holds its bytes, a video lives in a work file (never in memory)."""

    mime: str
    kind: str
    width: int | None
    height: int | None
    sha256: str
    size: int
    data: bytes | None = None  # photos
    path: Path | None = None  # videos: valid only while the caller's work folder exists
    duration_s: Decimal | None = None


def _check_pixels(img: Image.Image) -> None:
    limit = Image.MAX_IMAGE_PIXELS
    if limit is not None and img.width * img.height > limit:
        raise MediaRejected(f"image has too many pixels (limit {limit:,})")


def _icc_profile(icc: object, mode: str) -> bytes | None:
    """``icc`` if it is a sane, parseable profile for pixels of ``mode``; otherwise ``None``.

    A profile for another colour space (CMYK converted to RGB, Lab, …) would mis-colour the
    stored pixels, and an unparseable one is junk bytes: both are dropped.
    """
    want = _ICC_SPACE.get(mode)
    if want is None or not isinstance(icc, bytes) or not icc or len(icc) > ICC_MAX_BYTES:
        return None
    try:
        space = ImageCms.ImageCmsProfile(io.BytesIO(icc)).profile.xcolor_space
    except Exception:  # littlecms raises OSError/PyCMSError/… for bad bytes
        return None
    return icc if space == want else None


def _clean_photo(data: bytes, mime: str) -> _Clean:
    with DECODE_LOCK:
        return _clean_photo_locked(data, mime)


def _clean_photo_locked(data: bytes, mime: str) -> _Clean:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            opened = Image.open(io.BytesIO(data))
            _check_pixels(opened)
            if opened.format not in _PIL_FORMATS[mime]:
                raise MediaRejected("corrupt or unreadable image")
            opened.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise MediaRejected("image has too many pixels") from exc
    except MediaRejected:
        raise
    except Exception as exc:  # Pillow raises many types for bad data (OSError, SyntaxError, …)
        raise MediaRejected("corrupt or unreadable image") from exc

    raw_icc = opened.info.get("icc_profile")
    img: Image.Image = ImageOps.exif_transpose(opened)
    if img is not opened:
        opened.close()  # free the decoded original before the next copy (peak memory)
    out_png = mime == "image/png"
    if img.mode == "P":
        img = img.convert("RGBA")
    if not out_png and img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    icc = _icc_profile(raw_icc, img.mode)
    # Copy only the pixels into a fresh image: nothing from ``info`` (EXIF, XMP, text) rides
    # along, whatever the encoder would otherwise carry over. The checked ICC profile is the one
    # thing passed back explicitly.
    clean = Image.new(img.mode, img.size)
    clean.paste(img)
    img.close()
    extra = {"icc_profile": icc} if icc is not None else {}
    buf = io.BytesIO()
    if out_png:
        clean.save(buf, format="PNG", **extra)
    else:
        clean.save(buf, format="JPEG", quality=JPEG_QUALITY, **extra)
    out = buf.getvalue()
    return _Clean(
        data=out,
        mime="image/png" if out_png else "image/jpeg",
        kind="photo",
        width=clean.width,
        height=clean.height,
        sha256=hashlib.sha256(out).hexdigest(),
        size=len(out),
    )


def _sha256_file(path: Path) -> tuple[str, int]:
    """SHA-256 and size of a file, read 1 MB at a time."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(MB):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _clean_video_file(src: Path, mime: str, work: Path) -> _Clean:
    """Strip ``src`` (named ``in.<ext>`` in ``work``) into ``work/out.<ext>``; nothing in memory."""
    dst = work / f"out.{_EXT[mime]}"
    strip_video_metadata(src, dst)
    info = probe(dst)
    sha, size = _sha256_file(dst)
    return _Clean(
        path=dst,
        mime=mime,
        kind="video",
        width=info.width,
        height=info.height,
        duration_s=info.duration_s,
        sha256=sha,
        size=size,
    )


def ingest_file(
    s: Session,
    store: MediaStore,
    *,
    unit_id: str,
    filename: str,
    data: bytes,
    phase: str,
    room: str | None,
    uploader_id: str | None,
    settings: Settings,
) -> Media:
    """Validate, strip and store one file. Raises ``MediaRejected`` with a plain reason.

    ``filename`` is only for messages: it never decides the type or the storage path. A file
    already stored for this unit and phase (same stripped bytes) returns the existing row. The
    same bytes in another phase get a row of their own that shares the stored file, so a before
    photo re-sent as after evidence is recorded as after and the before row stays (F-4/ADV2-L3).
    """
    return _ingest_bytes(
        s, store, unit_id=unit_id, data=data, phase=phase, room=room, uploader_id=uploader_id,
        settings=settings,
    ).media  # fmt: skip


def _ingest_bytes(
    s: Session,
    store: MediaStore,
    *,
    unit_id: str,
    data: bytes,
    phase: str,
    room: str | None,
    uploader_id: str | None,
    settings: Settings,
) -> Ingested:
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {sorted(PHASES)}, got {phase!r}")
    _refuse_if_closed(s, unit_id)  # before any decoding
    mime = detect_mime(data)
    if mime is None:
        raise MediaRejected("unsupported file type (allowed: JPEG, PNG, HEIC, MP4, MOV)")
    is_video = mime.startswith("video/")
    limit_mb = settings.max_video_mb if is_video else settings.max_photo_mb
    if len(data) > limit_mb * MB:
        raise MediaRejected(f"file too large (limit {limit_mb} MB)")

    if is_video:
        with tempfile.TemporaryDirectory(prefix="reno-intake-") as tmp:
            src = Path(tmp) / f"in.{_EXT[mime]}"
            src.write_bytes(data)
            clean = _clean_video_file(src, mime, Path(tmp))
            return _persist(
                s, store, clean, unit_id=unit_id, phase=phase, room=room, uploader_id=uploader_id,
                settings=settings,
            )  # fmt: skip
    return _persist(
        s, store, _clean_photo(data, mime),
        unit_id=unit_id, phase=phase, room=room, uploader_id=uploader_id, settings=settings,
    )  # fmt: skip


def ingest_path(
    s: Session,
    store: MediaStore,
    *,
    unit_id: str,
    filename: str,
    path: Path,
    phase: str,
    room: str | None,
    uploader_id: str | None,
    settings: Settings,
) -> Ingested:
    """``ingest_file`` for a file on disk, so a big video is never held in memory whole.

    The type comes from the first bytes and the size from the file system, so an over-limit file
    is refused before it is opened any further. A photo (at most ``max_photo_mb``) is read and
    cleaned as in ``ingest_file``. A video is linked into a private work folder, cleaned by
    ffmpeg into a second file, hashed in 1 MB chunks and stored with ``store.put_file``.
    ``path`` is left as it was; the caller removes it. ``created`` is False when the same file
    (same cleaned bytes, same phase) was already stored: that row is returned.
    """
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {sorted(PHASES)}, got {phase!r}")
    _refuse_if_closed(s, unit_id)  # before any decoding
    with Path(path).open("rb") as fh:
        head = fh.read(16)
    mime = detect_mime(head)
    if mime is None:
        raise MediaRejected("unsupported file type (allowed: JPEG, PNG, HEIC, MP4, MOV)")
    is_video = mime.startswith("video/")
    limit_mb = settings.max_video_mb if is_video else settings.max_photo_mb
    if Path(path).stat().st_size > limit_mb * MB:
        raise MediaRejected(f"file too large (limit {limit_mb} MB)")
    if not is_video:
        return _ingest_bytes(
            s, store, unit_id=unit_id, data=Path(path).read_bytes(), phase=phase, room=room,
            uploader_id=uploader_id, settings=settings,
        )  # fmt: skip
    with tempfile.TemporaryDirectory(prefix="reno-intake-") as tmp:
        src = Path(tmp) / f"in.{_EXT[mime]}"
        try:
            os.link(path, src)  # same file system: no copy
        except OSError:
            shutil.copyfile(path, src)
        clean = _clean_video_file(src, mime, Path(tmp))
        return _persist(
            s, store, clean, unit_id=unit_id, phase=phase, room=room, uploader_id=uploader_id,
            settings=settings,
        )  # fmt: skip


def _persist(
    s: Session,
    store: MediaStore,
    clean: _Clean,
    *,
    unit_id: str,
    phase: str,
    room: str | None,
    uploader_id: str | None,
    settings: Settings,
) -> Ingested:
    """Store the cleaned file and add its row (or return the row of the same bytes and phase).

    A new file is refused once the unit holds ``max_media_per_unit_phase`` files in this phase (a
    cost limit: every model run reads all of a phase's media). A re-sent file is not new, so it
    is never refused. The limit is checked before the file is stored (no lock, to save the work)
    and again under the unit's write lock just before the row is added.
    """
    sha = clean.sha256
    existing = _existing(s, unit_id, sha, phase)
    if existing is not None:
        return _already_there(s, existing, room)
    try:
        _check_can_add(s, unit_id, phase, settings, lock=False)
    except MediaRejected:
        # With no lock yet, a twin of this upload may have taken the last slot since the read above.
        twin = _existing(s, unit_id, sha, phase)
        if twin is None:
            raise
        return _already_there(s, twin, room)

    media_id = new_id()
    shared_key = _stored_key(s, unit_id, sha)
    key = shared_key or f"{unit_id}/{media_id}.{_EXT[clean.mime]}"
    if shared_key is None:
        if clean.path is not None:
            store.put_file(key, clean.path)
        else:
            assert clean.data is not None
            store.put(key, clean.data)

    def discard() -> None:
        # Only a file this call wrote: a shared one belongs to the other phase's row too.
        if shared_key is None:
            store.delete(key)

    # The first check ran without a lock, before the slow store write. Take the lock and look
    # again: the same file may have arrived meanwhile (a duplicate, never a refusal), concurrent
    # uploads must not pass the limit together, and a QA pass that landed meanwhile must be seen.
    try:
        s.execute(select(Unit.id).where(Unit.id == unit_id).with_for_update())
        winner = _existing(s, unit_id, sha, phase)
        if winner is not None:
            discard()
            return _already_there(s, winner, room)
        _check_can_add(s, unit_id, phase, settings, lock=True)
    except BaseException:  # a refusal, or the lock never came: leave no stray file
        discard()
        raise

    # A savepoint per file: a failed insert undoes only this file, never earlier ones.
    try:
        media = Media(
            id=media_id,
            unit_id=unit_id,
            phase=phase,
            room=normalize_room(room),
            kind=clean.kind,
            mime=clean.mime,
            storage_key=key,
            sha256=sha,
            bytes=clean.size,
            width=clean.width,
            height=clean.height,
            duration_s=clean.duration_s,
            uploaded_by=uploader_id,
        )
        with s.begin_nested():
            s.add(media)
    except IntegrityError:
        discard()
        # Lost a race with another upload of the same file and phase: return the row that won.
        winner = _existing(s, unit_id, sha, phase)
        if winner is None:
            raise
        return _already_there(s, winner, room)
    except BaseException:
        discard()
        raise
    return Ingested(media, True)


def _already_there(s: Session, media: Media, room: str | None) -> Ingested:
    """The row of a file sent again. A room given now fills in a missing one: nothing else sets
    it, and after photos without a room never count towards marking the work complete. A room
    already on the row is kept.
    """
    named = normalize_room(room)
    if media.room is not None or named is None:
        return Ingested(media, False)
    media.room = named
    s.flush()
    return Ingested(media, False, room_filled=True)


def _refuse_if_closed(s: Session, unit_id: str) -> None:
    if s.scalar(select(Unit.stage).where(Unit.id == unit_id)) == Stage.READY_TO_LEASE.value:
        raise MediaRejected("QA has already passed for this unit, so no more media can be added")


def _check_can_add(s: Session, unit_id: str, phase: str, settings: Settings, *, lock: bool) -> None:
    """Refuse a new file the unit may not take: it passed QA (media closed), or its phase already
    holds ``max_media_per_unit_phase`` files. That count is the only upload limit: it also bounds
    what any model run can cost, so a unit that gets in here is never refused by a run at the
    default limits.

    ``lock=True`` reads the stage with ``FOR UPDATE`` (SQLite: takes the write lock), so the
    answer is current and stays so until the row is added.
    """
    stage_query = select(Unit.stage).where(Unit.id == unit_id)
    if lock:
        stage_query = stage_query.with_for_update()
    if s.scalar(stage_query) == Stage.READY_TO_LEASE.value:
        # QA has passed: the record is closed (and /leasing shows its media at once).
        raise MediaRejected("QA has already passed for this unit, so no more media can be added")
    held = s.scalar(
        select(func.count())
        .select_from(Media)
        .where(Media.unit_id == unit_id, Media.phase == phase)
    )
    if (held or 0) >= settings.max_media_per_unit_phase:
        raise MediaRejected(
            f"this unit already has {held} {phase} files, the most it can hold; ask an admin "
            "if more are needed"
        )


def _existing(s: Session, unit_id: str, sha: str, phase: str) -> Media | None:
    return s.scalar(
        select(Media).where(Media.unit_id == unit_id, Media.sha256 == sha, Media.phase == phase)
    )


def _stored_key(s: Session, unit_id: str, sha: str) -> str | None:
    """The storage key of these bytes if any phase of this unit already stored them."""
    return s.scalar(
        select(Media.storage_key)
        .where(Media.unit_id == unit_id, Media.sha256 == sha)
        .order_by(Media.created_at, Media.id)
        .limit(1)
    )


@dataclass
class IngestResult:
    stored: list[Media] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)  # (filename, reason)


def ingest_many(
    s: Session,
    store: MediaStore,
    *,
    unit_id: str,
    files: Sequence[tuple[str, bytes, str | None]],
    phase: str,
    uploader_id: str | None,
    settings: Settings,
) -> IngestResult:
    """Ingest ``(filename, data, room)`` files one by one; a bad file never stops the rest.

    More than ``max_items_per_upload`` files rejects the whole upload before any is read.
    """
    if len(files) > settings.max_items_per_upload:
        raise MediaRejected(
            f"too many files: at most {settings.max_items_per_upload} per upload, got {len(files)}"
        )
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {sorted(PHASES)}, got {phase!r}")
    result = IngestResult()
    seen: set[str] = set()
    for filename, data, room in files:
        try:
            media = ingest_file(
                s,
                store,
                unit_id=unit_id,
                filename=filename,
                data=data,
                phase=phase,
                room=room,
                uploader_id=uploader_id,
                settings=settings,
            )
        except MediaRejected as exc:
            result.rejected.append((filename, exc.reason))
            continue
        if media.id not in seen:
            seen.add(media.id)
            result.stored.append(media)
    return result
