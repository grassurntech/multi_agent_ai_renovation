"""Turn stored media into model-ready ``Part``s, each preceded by a text label naming it.

The label (``MEDIA id=… room=… kind=…[ t=…s]``) is how a model's answer points back at
evidence; services then check that every id/timestamp it names really exists.
"""

import io
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from google.genai import types
from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import Media, MediaFrame
from reno_agents.media import MB, MediaRejected
from reno_agents.media.intake import DECODE_LOCK, normalize_room
from reno_agents.media.store import MediaStore
from reno_agents.media.video import (
    extract_frames,
    frame_budget_s,
    frame_timestamps,
    probe,
    scene_change_times,
)

MODEL_JPEG_QUALITY = 85


def is_gemini(model: str) -> bool:
    """A native Gemini model name (not routed through LiteLLM)."""
    return "/" not in model and model.startswith("gemini")


def use_native_video(model: str, media_bytes: int, settings: Settings) -> bool:
    """Send the whole video (True) or extracted frames (False)."""
    if settings.video_mode == "native":
        return True
    if settings.video_mode == "frames":
        return False
    return is_gemini(model) and media_bytes <= settings.native_video_max_mb * MB


@dataclass(frozen=True)
class MediaRef:
    media_id: str
    room: str | None
    ts_s: float | None


def _label(m: Media, ts: float | None = None) -> types.Part:
    text = f"MEDIA id={m.id} room={m.room or 'unknown'} kind={m.kind}"
    if ts is not None:
        text += f" t={ts:.1f}s"
    return types.Part.from_text(text=text)


def _model_jpeg(data: bytes, max_px: int) -> bytes:
    # One decode at a time per process; ``thumbnail`` lets JPEG decode at a reduced scale.
    with DECODE_LOCK, Image.open(io.BytesIO(data)) as img:
        img.thumbnail((max_px, max_px))
        rgb = img.convert("RGB")
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=MODEL_JPEG_QUALITY)
    return buf.getvalue()


def _cached_frames(s: Session, media_id: str) -> list[MediaFrame]:
    rows = s.scalars(select(MediaFrame).where(MediaFrame.media_id == media_id))
    # Sorted in Python: on SQLite ``ts_s`` is stored as text, so SQL ORDER BY sorts "10" < "3".
    return sorted(rows, key=lambda f: f.ts_s)


def _frames(s: Session, store: MediaStore, m: Media, settings: Settings) -> list[MediaFrame]:
    """The video's cached frames, extracting and caching them on first use.

    Extraction has one whole-video budget, ``frame_budget_s`` (at most 600 s and a third of the
    stale window), so one video can't use up a job's claim (ADV2-L6). The scene pass may use half
    of it; the grabs then stop at the end of it with the frames they have. The budget is per
    video: the job heartbeat (Task 5), not this, keeps a job with many videos alive.
    """
    cached = _cached_frames(s, m.id)
    if cached:
        return cached
    path = store.local_path(m.storage_key)
    duration = m.duration_s if m.duration_s is not None else probe(path).duration_s
    budget = frame_budget_s(settings.job_stale_after_s)
    start = time.monotonic()
    try:
        scenes = scene_change_times(path, settings.scene_threshold, deadline=start + budget / 2)
    except MediaRejected:
        scenes = []  # e.g. a long 4K clip timed out: interval frames are still worth having
    times = frame_timestamps(
        float(duration), scenes, settings.frame_interval_s, settings.max_frames_per_video
    )
    rows: list[MediaFrame] = []
    # A fresh folder per extraction: files left by a rolled-back run are never reused, so the
    # orphan sweep can't delete a key a later run has just written.
    nonce = new_id()[:8]
    with tempfile.TemporaryDirectory(prefix="reno-frames-") as tmp:
        grabbed = extract_frames(
            path, times, Path(tmp), settings.model_image_max_px, deadline=start + budget
        )
        for ts, frame_path in grabbed:
            ts_s = Decimal(f"{ts:.1f}")
            key = f"{m.unit_id}/frames/{m.id}/{nonce}/{int(ts_s * 10):06d}.jpg"
            store.put(key, frame_path.read_bytes())
            rows.append(MediaFrame(media_id=m.id, ts_s=ts_s, storage_key=key))
    if not rows:
        raise MediaRejected("no frames could be extracted from video")
    try:
        with s.begin_nested():
            s.add_all(rows)
    except IntegrityError:
        # Another worker cached this video's frames first: use theirs.
        winner = _cached_frames(s, m.id)
        if not winner:
            raise
        return winner
    return rows


def media_parts(
    s: Session,
    store: MediaStore,
    media: Sequence[Media],
    *,
    model: str,
    settings: Settings,
) -> tuple[list[types.Part], list[MediaRef]]:
    """Labelled parts for ``media``, plus a ref for each label in the same order.

    Photos are resized to ``model_image_max_px``. A video is one native part, or one labelled
    JPEG per extracted frame (frames are cached in ``media_frames`` and reused).
    """
    parts: list[types.Part] = []
    refs: list[MediaRef] = []
    for m in media:
        if m.kind == "photo":
            parts.append(_label(m))
            data = _model_jpeg(store.get(m.storage_key), settings.model_image_max_px)
            parts.append(types.Part.from_bytes(data=data, mime_type="image/jpeg"))
            refs.append(MediaRef(media_id=m.id, room=m.room, ts_s=None))
        elif use_native_video(model, m.bytes, settings):
            parts.append(_label(m))
            parts.append(types.Part.from_bytes(data=store.get(m.storage_key), mime_type=m.mime))
            refs.append(MediaRef(media_id=m.id, room=m.room, ts_s=None))
        else:
            for frame in _frames(s, store, m, settings):
                ts = float(frame.ts_s)
                parts.append(_label(m, ts))
                parts.append(
                    types.Part.from_bytes(data=store.get(frame.storage_key), mime_type="image/jpeg")
                )
                refs.append(MediaRef(media_id=m.id, room=m.room, ts_s=ts))
    return parts, refs


def batches(media: Sequence[Media], *, max_items: int, max_bytes: int) -> list[list[Media]]:
    """Split ``media`` into per-room batches of at most ``max_items`` items and ``max_bytes``.

    Rooms keep their first-seen order, with unknown room last. An item is never split, so a
    video (and therefore all its frames) stays in one batch; an item bigger than ``max_bytes``
    gets a batch of its own.
    """
    by_room: dict[str | None, list[Media]] = {}
    for m in media:
        by_room.setdefault(m.room, []).append(m)
    rooms = [r for r in by_room if r is not None] + ([None] if None in by_room else [])
    out: list[list[Media]] = []
    for room in rooms:
        current: list[Media] = []
        size = 0
        for m in by_room[room]:
            if current and (len(current) >= max_items or size + m.bytes > max_bytes):
                out.append(current)
                current, size = [], 0
            current.append(m)
            size += m.bytes
        if current:
            out.append(current)
    return out


def room_chunks(
    media: Sequence[Media], fits: Callable[[Sequence[Media]], bool]
) -> list[list[Media]]:
    """A room's media in as few parts as fit, each part keeping a share of the ``before`` and of
    the ``after`` media so it can still compare them. One item over the limits gets its own part.
    """
    if not media:
        return []
    if fits(media):
        return [list(media)]
    before = [m for m in media if m.phase == "before"]
    after = [m for m in media if m.phase != "before"]
    for n in range(2, max(len(before), len(after)) + 1):
        parts = [_share(before, n, i) + _share(after, n, i) for i in range(n)]
        if all(fits(p) or len(p) == 1 for p in parts):
            return parts
    out: list[list[Media]] = []  # the limits are tiny: fill parts in order instead
    for m in media:
        if out and fits([*out[-1], m]):
            out[-1].append(m)
        else:
            out.append([m])
    return out


def _share(items: Sequence[Media], n: int, i: int) -> list[Media]:
    """Part ``i`` of ``n`` of ``items``. With fewer items than parts, every part still gets one
    (so a part never lacks all its before, or all its after, media)."""
    if len(items) < n:
        return [items[i * len(items) // n]] if items else []
    return list(items[len(items) * i // n : len(items) * (i + 1) // n])


def batch_estimate(media: Sequence[Media], settings: Settings) -> int:
    """An upper bound on the model batches one run needs for these media (by stored size).

    The assessor reads the ``before`` media, in batches by room (``batches``). QA reads ``before``
    and ``after`` together, room by room, and splits a room that does not fit (``room_chunks``),
    without merging small rooms: the sum over rooms is never below what QA plans. The upload gate
    and QA's pre-check both use this, so a unit that passed the first is never refused by the
    second.
    """
    max_items, max_bytes = settings.batch_max_items, settings.batch_max_mb * MB

    def fits(items: Sequence[Media]) -> bool:
        return len(items) <= max_items and sum(m.bytes for m in items) <= max_bytes

    sent = [m for m in media if m.phase in ("before", "after")]
    assess = len(
        batches([m for m in sent if m.phase == "before"], max_items=max_items, max_bytes=max_bytes)
    )
    rooms: dict[str, list[Media]] = {}
    for m in sent:
        rooms.setdefault(normalize_room(m.room) or "", []).append(m)
    qa = sum(len(room_chunks(group, fits)) for group in rooms.values())
    return max(assess, qa)
