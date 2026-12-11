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
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import FileResponse, Response

from reno_agents.db.models import Issue, IssueEvidence, Media, MediaFrame, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.media.boxes import Box, check_fractions, svg_rect
from reno_agents.media.intake import DECODE_LOCK
from reno_agents.media.store import MediaStore
from reno_agents.services.access import can_see
from reno_agents.web.deps import DB, has_role, owned, require_roles
from reno_agents.web.templating import ALL_BOXES, evidence_url, render
from reno_agents.web.unit_view import stamp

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
# Where the evidence page's Back button may go. A fixed list: the ``back`` query value only picks
# one of these, so it can't send anyone elsewhere.
BACK_TARGETS: Final[Mapping[str, tuple[str, str]]] = {
    "issues": ("/units/{id}/issues", "Back to issues"),
    "unit": ("/units/{id}", "Back to the unit"),
    "qa": ("/units/{id}/qa", "Back to QA review"),
    "leasing": ("/leasing", "Back to leasing"),
}
MAX_SECONDS = 86_400


def not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found")


@dataclass(frozen=True)
class MediaAccess:
    unit: Unit
    leasing_only: bool  # a leasing user: only finished-work photos of a ready unit


def media_access(
    unit_id: str,
    user: User = Depends(require_roles(*UNIT_ROLES, "leasing")),
    s: Session = DB,
) -> MediaAccess:
    """The unit in the path, if this user may see its media.

    Someone who may open the unit may see any of its media. Otherwise a leasing user may see only
    the finished-work photos (``after``) of a unit that is ready to lease, which is what the
    leasing view shows. Everything else is the same 404 as a missing id.
    """
    unit = s.get(Unit, unit_id)
    if unit is None:
        raise not_found()
    if can_see(s, user, unit.id):
        return MediaAccess(unit, leasing_only=False)
    if has_role(user, "leasing") and unit.stage == Stage.READY_TO_LEASE:
        return MediaAccess(unit, leasing_only=True)
    raise not_found()


def _may_see(access: MediaAccess, media: Media) -> None:
    if access.leasing_only and not (media.phase == "after" and media.kind == "photo"):
        raise not_found()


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
    access: MediaAccess = Depends(media_access),
    s: Session = DB,
) -> Response:
    media = owned(s, Media, media_id, access.unit.id)
    _may_see(access, media)
    ext = _served(media)
    path = _path(_store(request), media.storage_key)
    return _send(path, media.mime, f"{media.id}.{ext}")


@router.get("/units/{unit_id}/media/{media_id}/thumb")
def media_thumb(
    request: Request,
    media_id: str,
    access: MediaAccess = Depends(media_access),
    s: Session = DB,
) -> Response:
    """A photo's 480 px JPEG (made once, then kept in the store), or a video's first frame."""
    unit_id = access.unit.id
    media = owned(s, Media, media_id, unit_id)
    _may_see(access, media)
    _served(media)
    store = _store(request)
    name = f"{media.id}-thumb.jpg"
    if media.kind != "photo":
        frames = list(s.scalars(select(MediaFrame).where(MediaFrame.media_id == media.id)))
        if not frames:
            raise not_found()
        first = min(frames, key=lambda f: (f.ts_s, f.id))
        return _send(_path(store, first.storage_key), "image/jpeg", name)
    storage_key, media_pk = media.storage_key, media.id
    # Not under ``<unit>/<uuid>.jpg``: the orphan sweep deletes unreferenced files of that shape.
    key = f"{unit_id}/thumbs/{media_pk}-{THUMB_PX}.jpg"
    try:
        path = _path(store, key)
    except HTTPException:
        # Reading is done: give the pooled connection back before the slow part (waiting for the
        # decode lock, downloading the original, decoding), so a page of new thumbnails can't
        # starve the pool.
        s.commit()
        store.put(key, _thumbnail(_path(store, storage_key)))
        path = _path(store, key)
    return _send(path, "image/jpeg", name)


@router.get("/units/{unit_id}/media/{media_id}/frames/{frame_id}")
def media_frame(
    request: Request,
    media_id: str,
    frame_id: str,
    access: MediaAccess = Depends(media_access),
    s: Session = DB,
) -> Response:
    unit_id = access.unit.id
    if access.leasing_only:
        raise not_found()  # frames come from videos, which leasing never sees
    media = owned(s, Media, media_id, unit_id)
    frame = owned(s, MediaFrame, frame_id, unit_id)
    if frame.media_id != media.id:
        raise not_found()
    return _send(_path(_store(request), frame.storage_key), "image/jpeg", f"{frame.id}.jpg")


def _seconds(t: float) -> str:
    """``12.5`` → ``12.5``, ``4.0`` → ``4``: a time as a media fragment takes it."""
    return f"{t:.3f}".rstrip("0").rstrip(".")


def stored_box(ev: IssueEvidence) -> Box | None:
    """The box on an evidence row, if it has a usable one."""
    if ev.box_x1 is None or ev.box_y1 is None or ev.box_x2 is None or ev.box_y2 is None:
        return None
    return check_fractions((ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2))


def frames_by_time(s: Session, media_ids: Iterable[str]) -> dict[tuple[str, Decimal], str]:
    """Cached frame ids of these videos, keyed by media and second."""
    rows = s.scalars(select(MediaFrame).where(MediaFrame.media_id.in_(list(media_ids))))
    # Matched in Python: on SQLite ``ts_s`` is stored as text.
    return {(f.media_id, f.ts_s): f.id for f in rows}


def picture_url(
    unit_id: str, media: Media, ts_s: Decimal | None, frames: Mapping[tuple[str, Decimal], str]
) -> str | None:
    """The still image a box on this media sits on: the photo, or the video frame at ``ts_s``."""
    raw = f"/units/{unit_id}/media/{media.id}"
    if media.kind == "photo":
        return raw
    frame_id = None if ts_s is None else frames.get((media.id, ts_s))
    return None if frame_id is None else f"{raw}/frames/{frame_id}"


def _photo_boxes(s: Session, unit_id: str, media_id: str) -> list[Box]:
    """Every box on this photo from the unit's issues that haven't been removed."""
    rows = s.scalars(
        select(IssueEvidence)
        .join(Issue, Issue.id == IssueEvidence.issue_id)
        .where(
            IssueEvidence.media_id == media_id,
            Issue.unit_id == unit_id,
            Issue.removed.is_(False),
        )
        .order_by(IssueEvidence.id)
    )
    return [box for row in rows if (box := stored_box(row)) is not None]


def _evidence_box(
    s: Session, unit_id: str, media: Media, evidence_id: str
) -> tuple[IssueEvidence, Box] | None:
    """The box of ``evidence_id``, if it is on this media and its issue is live in this unit."""
    row = s.scalar(
        select(IssueEvidence)
        .join(Issue, Issue.id == IssueEvidence.issue_id)
        .where(
            IssueEvidence.id == evidence_id,
            IssueEvidence.media_id == media.id,
            Issue.unit_id == unit_id,
            Issue.removed.is_(False),
        )
    )
    box = None if row is None else stored_box(row)
    return None if row is None or box is None else (row, box)


@router.get("/units/{unit_id}/media/{media_id}/view")
def media_view(
    request: Request,
    media_id: str,
    back: str = Query(default="unit"),
    t: float | None = Query(default=None, ge=0, le=MAX_SECONDS, allow_inf_nan=False),
    ev: str = Query(default="", max_length=64),
    access: MediaAccess = Depends(media_access),
    s: Session = DB,
) -> Response:
    """One photo or video on a page of the app, with a way back to where the user came from.

    ``ev`` names an issue's evidence: its box is drawn on the photo, or on the video frame it was
    seen in. An ``ev`` that doesn't belong to this unit and media is ignored. ``ev=all`` draws
    every live issue's box on a photo.
    """
    media = owned(s, Media, media_id, access.unit.id)
    _may_see(access, media)
    _served(media)
    if access.leasing_only:
        back = "leasing"  # the only one of these pages a leasing user can open
    if back not in BACK_TARGETS:
        back = "unit"
    href, text = BACK_TARGETS[back]
    raw = f"/units/{access.unit.id}/media/{media.id}"
    src = raw
    if media.kind == "video" and t is not None:
        src = f"{raw}#t={_seconds(t)}"
    rects: list[dict[str, int]] = []
    picture, at, play_url = None, None, None
    marked = ev if not access.leasing_only else ""  # leasing never sees what was wrong
    if marked == ALL_BOXES and media.kind == "photo":
        rects = [svg_rect(box) for box in _photo_boxes(s, access.unit.id, media.id)]
        picture = raw
    elif marked and (found := _evidence_box(s, access.unit.id, media, marked)) is not None:
        row, box = found
        frames = frames_by_time(s, [media.id]) if media.kind == "video" else {}
        picture = picture_url(access.unit.id, media, row.ts_s, frames)
        if picture is not None:
            rects = [svg_rect(box)]
            if media.kind == "video" and row.ts_s is not None:
                at = _seconds(float(row.ts_s))
                play_url = evidence_url(access.unit.id, media.id, back, f"#t={at}")
    return render(
        request,
        "media/view.html",
        {
            "unit_code": access.unit.code,
            "room": media.room or "No room",
            "phase": media.phase.capitalize(),
            "taken": stamp(media.created_at, request.app.state.settings),
            "is_video": media.kind == "video",
            "src": src,
            "raw_url": raw,
            "back_href": href.format(id=access.unit.id),
            "back_text": text,
            "rects": rects,
            "picture": picture,
            "at": at,
            "play_url": play_url,
        },
    )


def _thumbnail(source: Path) -> bytes:
    """JPEG bytes of ``source`` scaled to fit ``THUMB_PX`` (never enlarged). 404 if unreadable."""
    try:
        # One full-size decode at a time per process, shared with uploads (memory).
        with DECODE_LOCK, Image.open(source, formats=("JPEG", "PNG")) as img:
            # Pillow only warns between the limit and twice the limit; refuse both here.
            limit = Image.MAX_IMAGE_PIXELS
            if limit is not None and img.width * img.height > limit:
                raise Image.DecompressionBombError("image too large to thumbnail")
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
