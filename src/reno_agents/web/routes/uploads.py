"""Mobile-first uploads: the page, and ``POST /units/{id}/media`` that streams each file.

Review Focus 1, a phone on a flaky connection sending 40 photos and 3 big videos:

- ``upload.js`` posts each file on its own, so a failed file retries alone and the rest are never
  re-sent. A retry of a file that did arrive is a "duplicate" row, never a second copy.
- The body is read chunk by chunk (``upload_stream.UploadReader``) into files on disk. A file
  over its limit stops the read one chunk past the limit. A video is cleaned from that file and
  stored from it (``ingest_path``): it is never held in memory whole.
- CSRF is checked before this handler runs, from the ``X-CSRF-Token`` header (``upload.js``) or
  the ``?csrf_token=`` query of the no-JS form's action. The body is never parsed for it.

The router's body cap is the video limit plus 1 MB for the form fields. It is read from the
environment when the module is imported; the per-file limits in the app's settings fire first.
"""

import asyncio
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from python_multipart.multipart import parse_options_header
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import Response

from reno_agents.config import Settings, get_settings
from reno_agents.db.base import LAZY, SQLITE_BEGIN
from reno_agents.db.models import Media, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.media import MB, MediaRejected
from reno_agents.media.intake import ROOMS, ingest_path
from reno_agents.media.store import MediaStore
from reno_agents.services.access import is_pm, workable
from reno_agents.services.planning import BUDGET_STAGES_PM
from reno_agents.web.deps import DB, require_roles, require_worker, unit_for
from reno_agents.web.errors import error_response
from reno_agents.web.plan_cards import budget_form
from reno_agents.web.routes.issues import ignore_context
from reno_agents.web.templating import is_htmx, render
from reno_agents.web.upload_stream import Received, StreamStop, UploadReader

log = logging.getLogger(__name__)

UPLOADERS = ("field_inspector", "pm")
BODY_SLACK = MB  # for the form fields and the multipart framing around the one big file
BOUNDARY_MAX = 200
PHASE_LABELS = (
    ("before", "Before work"),
    ("progress", "During work"),
    ("after", "After work"),
)
_PHASE_BY_STAGE = {Stage.IN_PROGRESS.value: "progress"}
# Media is closed once QA has passed. ``qa_review`` stays open on purpose: a "needs evidence" report
# is answered by adding photos and re-running QA, and a failed review sends the unit back to
# ``in_progress`` for rework (new after photos).
CLOSED_STAGES = frozenset({Stage.READY_TO_LEASE.value})
ASSESS_STAGES = frozenset({Stage.DRAFT.value, Stage.ASSESSED.value})  # a run is allowed in these
LIST_LIMIT = 500


def _body_cap() -> int:
    try:
        video_mb = get_settings().max_video_mb
    except Exception:  # bad environment: reno-web fails on its own; keep the module importable
        video_mb = int(Settings.model_fields["max_video_mb"].default)
    return video_mb * MB + BODY_SLACK


BODY_CAP = _body_cap()
router = APIRouter(max_body_size=BODY_CAP)


@dataclass(frozen=True)
class UploadRow:
    """What one file turned into, for the page or the HTMX fragment."""

    name: str
    state: str  # stored | duplicate | rejected
    message: str
    status: int
    room: str | None
    phase: str
    media_id: str | None = None


def _has_before(s: Session, unit_id: str) -> bool:
    """Whether the Assessor has anything to look at."""
    found = s.scalar(
        select(Media.id).where(Media.unit_id == unit_id, Media.phase == "before").limit(1)
    )
    return found is not None


@router.get("/upload")
def upload_page(
    request: Request,
    unit_id: str = "",
    user: User = Depends(require_roles(*UPLOADERS)),
    s: Session = DB,
) -> Response:
    """Step 1: pick the unit. Step 2 (``?unit_id=``): the upload form for that unit."""
    unit = unit_for(unit_id, user, s) if unit_id else None
    if unit is not None:
        require_worker(unit, user)
    return render_upload(request, s, unit, user)


def render_upload(
    request: Request,
    s: Session,
    unit: Unit | None,
    user: User,
    *,
    refused: tuple[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    """The upload page for ``unit`` (or the unit picker). The unit's PM sets its budget here
    while the scope is theirs; ``refused`` is a budget that was (what was typed, why not)."""
    units = list(
        s.scalars(select(Unit).where(workable(user)).order_by(Unit.code).limit(LIST_LIMIT))
    )
    settings = request.app.state.settings
    return render(
        request,
        "uploads/page.html",
        {
            "unit": unit,
            "closed": unit is not None and unit.stage in CLOSED_STAGES,
            "units": units,
            "rooms": ROOMS,
            "phases": PHASE_LABELS,
            "default_phase": _PHASE_BY_STAGE.get(unit.stage, "before") if unit else "before",
            "max_photo_mb": settings.max_photo_mb,
            "max_video_mb": settings.max_video_mb,
            "max_items": settings.max_items_per_upload,
            "ignore": ignore_context(unit) if unit else None,
            "can_assess": unit is not None and unit.stage in ASSESS_STAGES,
            "has_before": unit is not None and _has_before(s, unit.id),
            "currency": settings.currency,
            "budget_form": (
                budget_form(unit, "upload", refused)
                if unit is not None
                and is_pm(unit, user)
                and (refused is not None or Stage(unit.stage) in BUDGET_STAGES_PM)
                else None
            ),
        },
        status_code=status_code,
    )


VIDEO_SLOTS = 2


def _video_slots(request: Request) -> asyncio.Semaphore:
    """At most ``VIDEO_SLOTS`` videos are cleaned and stored at once in this process."""
    state = request.app.state
    slots: asyncio.Semaphore | None = getattr(state, "video_slots", None)
    if slots is None:
        slots = state.video_slots = asyncio.Semaphore(VIDEO_SLOTS)
    return slots


def _boundary(request: Request) -> bytes:
    kind, options = parse_options_header(request.headers.get("content-type", "").encode("latin-1"))
    boundary = options.get(b"boundary")
    if kind.lower() != b"multipart/form-data" or not boundary or len(boundary) > BOUNDARY_MAX:
        raise HTTPException(status_code=415, detail="Send the files as a multipart form.")
    return boundary


def _ingest(
    s: Session,
    store: MediaStore,
    settings: Settings,
    unit_id: str,
    user_id: str,
    received: Received,
) -> UploadRow:
    """Store one spooled file (runs in a worker thread) and commit it, so later failures in this
    request never undo it.

    The transaction starts lazily on SQLite: storing a video (an ffmpeg run, a bucket upload) must
    not hold the write lock; it is taken when the media row is written.
    """
    if not s.in_transaction():  # (a rejected file leaves its transaction open, already lazy)
        s.connection(execution_options={SQLITE_BEGIN: LAZY})
    if received.reject is not None:
        status, reason = received.reject
        return UploadRow(
            state="rejected",
            message=reason,
            status=status,
            name=received.name,
            room=received.room,
            phase=received.phase,
        )
    try:
        result = ingest_path(
            s,
            store,
            unit_id=unit_id,
            filename=received.name,
            path=received.path,
            phase=received.phase,
            room=received.room,
            uploader_id=user_id,
            settings=settings,
        )
    except MediaRejected as exc:
        s.rollback()
        status = 413 if exc.reason.startswith("file too large") else 422
        return UploadRow(
            state="rejected",
            message=exc.reason,
            status=status,
            name=received.name,
            room=received.room,
            phase=received.phase,
        )
    media_id = result.media.id
    already = "Already uploaded (not stored again)"
    if result.room_filled:
        already = "Already uploaded; its room is now set"
    s.commit()
    if result.created:
        return UploadRow(
            state="stored",
            message="Stored",
            status=200,
            media_id=media_id,
            name=received.name,
            room=received.room,
            phase=received.phase,
        )
    return UploadRow(
        state="duplicate",
        message=already,
        status=200,
        media_id=media_id,
        name=received.name,
        room=received.room,
        phase=received.phase,
    )


def _overall_status(rows: list[UploadRow]) -> int:
    """200 if anything arrived; else the refusal that fits (413 if a file was too large)."""
    if not rows or any(r.state != "rejected" for r in rows):
        return 200
    return 413 if any(r.status == 413 for r in rows) else 422


@router.post("/units/{unit_id}/media")
async def upload_media(
    request: Request,
    user: User = Depends(require_roles(*UPLOADERS)),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    """Store the files of one multipart request. The answer is a row for each file."""
    require_worker(unit, user)  # before the body is read
    if unit.stage in CLOSED_STAGES:
        # QA passed: the record is closed, and /leasing shows its media at once. Nothing is read.
        return error_response(
            request,
            409,
            "QA has already passed for this unit, so no more photos or videos can be added.",
        )
    settings: Settings = request.app.state.settings
    store: MediaStore = request.app.state.store
    boundary = _boundary(request)
    unit_id, user_id = unit.id, user.id  # plain values: the session is committed per file
    # The body can take minutes on a phone. Give the pooled connection back now (nothing has
    # been written): a few slow uploads must not use up the pool and freeze every other request.
    s.rollback()

    with tempfile.TemporaryDirectory(prefix="reno-upload-") as work:
        reader = UploadReader(boundary, Path(work), settings)
        stopped: StreamStop | None = None
        try:
            async for chunk in request.stream():
                await run_in_threadpool(reader.feed, chunk)
            await run_in_threadpool(reader.finish)
        except StreamStop as stop:
            stopped = stop
        except ClientDisconnect:
            reader.close()
            log.info("upload dropped by the client after %d file(s)", len(reader.files))
            return Response(status_code=400)
        finally:
            reader.close()

        if stopped is not None and stopped.status != 413:
            # Refused before any file was read in full (too many files, no phase, bad field):
            # nothing is stored.
            return error_response(request, stopped.status, stopped.message)
        if not reader.files:
            return error_response(request, 422, "No file was sent.")

        rows: list[UploadRow] = []
        slots = _video_slots(request)
        for received in reader.files:
            if received.mime is not None and received.mime.startswith("video/"):
                async with slots:  # a few at a time: each one costs disk and an ffmpeg run
                    row = await run_in_threadpool(
                        _ingest, s, store, settings, unit_id, user_id, received
                    )
            else:
                row = await run_in_threadpool(
                    _ingest, s, store, settings, unit_id, user_id, received
                )
            rows.append(row)

    context = {
        "rows": rows,
        "unit_id": unit_id,
        "cut_short": stopped is not None,  # a file was over its limit: the rest were not read
    }
    name = "uploads/_rows.html" if is_htmx(request) else "uploads/result.html"
    context["unit"] = unit
    if not is_htmx(request):  # the no-JS result page offers the next step
        context["can_assess"] = unit.stage in ASSESS_STAGES
        context["has_before"] = await run_in_threadpool(_has_before, s, unit_id)
    return render(request, name, context, status_code=_overall_status(rows))
