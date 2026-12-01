"""Serve a unit's photos, videos, thumbnails and video frames.

Every id is looked up through the unit in the path (``owned``): another unit's media, or a frame
of another media, is a plain 404. Bytes come from the media store and are sent by Starlette's
``FileResponse``, which handles ``Range`` (videos seek) without reading the file into memory.

What is sent is decided here, not by the file or its name: the type comes from the stored mime and
must be one the intake accepts, the name in ``Content-Disposition`` is always ``<id>.<ext>`` (the
uploader's file name is never stored or used), and ``nosniff`` comes with every response from the
app's headers middleware.
"""

import io
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import FileResponse, Response

from reno_agents.db.models import Media, MediaFrame, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.media.intake import DECODE_LOCK
from reno_agents.media.store import MediaStore
from reno_agents.web.deps import DB, has_role, owned, require_roles, unit_for

log = logging.getLogger(__name__)

router = APIRouter()

UNIT_ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "admin")
THUMB_PX = 480
THUMB_QUALITY = 80
# Stored types the app will send, with the extension used in the download name.
SERVED: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
}
CACHE_CONTROL = "private, max-age=3600"  # behind sign-in: never shared, and an id never changes


def not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found")


def media_unit(
    user: User = Depends(require_roles(*UNIT_ROLES, "leasing")),
    unit: Unit = Depends(unit_for),
) -> Unit:
    """The unit in the path, if this user may see its media.

    The roles that work on units may see any unit's media. A leasing user may see it only once
    the unit is ready to lease (the leasing view shows its photos): another stage is a 403.
    """
    if not any(has_role(user, role) for role in UNIT_ROLES) and unit.stage != Stage.READY_TO_LEASE:
        raise HTTPException(status_code=403, detail="Your role can't do this")
    return unit


def _store(request: Request) -> MediaStore:
    store: MediaStore = request.app.state.store
    return store


def _path(store: MediaStore, key: str) -> Path:
    """The local file for ``key``; 404 when it isn't there (or the stored key is unusable)."""
    try:
        path = store.local_path(key)
    except (FileNotFoundError, ValueError):
        raise not_found() from None
    if not path.is_file():
        log.warning("media file missing from the store")
        raise not_found()
    return path


def _send(path: Path, mime: str, name: str) -> FileResponse:
    return FileResponse(
        path,
        media_type=mime,
        filename=name,
        content_disposition_type="inline",
        headers={"Cache-Control": CACHE_CONTROL},
    )


def _served(media: Media) -> str:
    """The extension for this media's stored type; 404 for a type the app never sends."""
    ext = SERVED.get(media.mime)
    if ext is None:
        log.warning("media %s has a stored type the app won't serve", media.id)
        raise not_found()
    return ext


@router.get("/units/{unit_id}/media/{media_id}")
def media_file(
    request: Request,
    media_id: str,
    unit: Unit = Depends(media_unit),
    s: Session = DB,
) -> Response:
    media = owned(s, Media, media_id, unit.id)
    ext = _served(media)
    path = _path(_store(request), media.storage_key)
    return _send(path, media.mime, f"{media.id}.{ext}")


@router.get("/units/{unit_id}/media/{media_id}/thumb")
def media_thumb(
    request: Request,
    media_id: str,
    unit: Unit = Depends(media_unit),
    s: Session = DB,
) -> Response:
    """A photo's 480 px JPEG (made once, then kept in the store), or a video's first frame."""
    media = owned(s, Media, media_id, unit.id)
    _served(media)
    store = _store(request)
    name = f"{media.id}-thumb.jpg"
    if media.kind != "photo":
        frames = list(s.scalars(select(MediaFrame).where(MediaFrame.media_id == media.id)))
        if not frames:
            raise not_found()
        first = min(frames, key=lambda f: (f.ts_s, f.id))
        return _send(_path(store, first.storage_key), "image/jpeg", name)
    # Not under ``<unit>/<uuid>.jpg``: the orphan sweep deletes unreferenced files of that shape.
    key = f"{unit.id}/thumbs/{media.id}-{THUMB_PX}.jpg"
    try:
        path = _path(store, key)
    except HTTPException:
        source = _path(store, media.storage_key)
        store.put(key, _thumbnail(source))
        path = _path(store, key)
    return _send(path, "image/jpeg", name)


@router.get("/units/{unit_id}/media/{media_id}/frames/{frame_id}")
def media_frame(
    request: Request,
    media_id: str,
    frame_id: str,
    unit: Unit = Depends(media_unit),
    s: Session = DB,
) -> Response:
    media = owned(s, Media, media_id, unit.id)
    frame = owned(s, MediaFrame, frame_id, unit.id)
    if frame.media_id != media.id:
        raise not_found()
    return _send(_path(_store(request), frame.storage_key), "image/jpeg", f"{frame.id}.jpg")


def _thumbnail(source: Path) -> bytes:
    """JPEG bytes of ``source`` scaled to fit ``THUMB_PX`` (never enlarged). 404 if unreadable."""
    try:
        # One full-size decode at a time per process, shared with uploads (memory).
        with DECODE_LOCK, Image.open(source, formats=("JPEG", "PNG")) as img:
            img.draft("RGB", (THUMB_PX * 2, THUMB_PX * 2))  # JPEG: decode at a smaller scale
            img.thumbnail((THUMB_PX, THUMB_PX))
            if img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.getchannel("A"))
                out = flat
            else:
                out = img.convert("RGB")
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=THUMB_QUALITY, optimize=True)
            return buf.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError) as exc:
        log.warning("thumbnail failed: %s", type(exc).__name__)
        raise not_found() from None
