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
import tempfile
import threading
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Final

import pillow_heif
from PIL import Image, ImageCms, ImageOps
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import Media
from reno_agents.media import MB, MediaRejected
from reno_agents.media.store import MediaStore
from reno_agents.media.video import probe, strip_video_metadata

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = 80_000_000

__all__ = [
    "ALLOWED",
    "DECODE_LOCK",
    "ROOMS",
    "IngestResult",
    "MediaRejected",
    "detect_mime",
    "ingest_file",
    "ingest_many",
    "normalize_room",
]

ALLOWED: Final = frozenset(
    {"image/jpeg", "image/png", "image/heic", "image/heif", "video/mp4", "video/quicktime"}
)
ROOMS: Final = (
    "Kitchen", "Bath 1", "Bath 2", "Bedroom 1", "Bedroom 2", "Bedroom 3",
    "Living", "Entry", "Exterior", "Other",
)  # fmt: skip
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
    ``living room`` is ``Living`` (TD-017). Migration 0003 holds a frozen copy of this rule.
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
    return "Other"


@dataclass
class _Clean:
    data: bytes
    mime: str
    kind: str
    width: int | None
    height: int | None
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
    return _Clean(
        data=buf.getvalue(),
        mime="image/png" if out_png else "image/jpeg",
        kind="photo",
        width=clean.width,
        height=clean.height,
    )


def _clean_video(data: bytes, mime: str) -> _Clean:
    ext = _EXT[mime]
    with tempfile.TemporaryDirectory(prefix="reno-intake-") as tmp:
        src = Path(tmp) / f"in.{ext}"
        dst = Path(tmp) / f"out.{ext}"
        src.write_bytes(data)
        strip_video_metadata(src, dst)
        info = probe(dst)
        stripped = dst.read_bytes()
    return _Clean(
        data=stripped,
        mime=mime,
        kind="video",
        width=info.width,
        height=info.height,
        duration_s=info.duration_s,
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
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {sorted(PHASES)}, got {phase!r}")
    mime = detect_mime(data)
    if mime is None:
        raise MediaRejected("unsupported file type (allowed: JPEG, PNG, HEIC, MP4, MOV)")
    is_video = mime.startswith("video/")
    limit_mb = settings.max_video_mb if is_video else settings.max_photo_mb
    if len(data) > limit_mb * MB:
        raise MediaRejected(f"file too large (limit {limit_mb} MB)")

    clean = _clean_video(data, mime) if is_video else _clean_photo(data, mime)
    sha = hashlib.sha256(clean.data).hexdigest()
    existing = _existing(s, unit_id, sha, phase)
    if existing is not None:
        return existing

    media_id = new_id()
    shared_key = _stored_key(s, unit_id, sha)
    key = shared_key or f"{unit_id}/{media_id}.{_EXT[clean.mime]}"
    if shared_key is None:
        store.put(key, clean.data)

    def discard() -> None:
        # Only a file this call wrote: a shared one belongs to the other phase's row too.
        if shared_key is None:
            store.delete(key)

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
            bytes=len(clean.data),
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
        return winner
    except BaseException:
        discard()
        raise
    return media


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
