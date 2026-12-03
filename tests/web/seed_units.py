"""Seed helpers for the dashboard, unit page, media and leasing tests (Phase 3 Task 8).

Everything is written straight to the database and the media store, so a screen test sets up
exactly the rows it shows. Nothing here goes through a service: the services are tested elsewhere.
"""

import io
import re
from datetime import date
from decimal import Decimal
from uuid import uuid4

from PIL import Image
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import (
    Approval,
    Baseline,
    Issue,
    IssueEvidence,
    Media,
    MediaFrame,
    ScopeLine,
    Task,
    Unit,
)
from reno_agents.media.store import MediaStore

D = Decimal
# A video is never decoded by the web app, so any bytes will do for the serving tests.
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 8
FAKE_MP4_SIZE = len(FAKE_MP4)


def jpeg_bytes(
    size: tuple[int, int] = (1600, 1200), colour: tuple[int, int, int] = (200, 30, 30)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, format="JPEG")
    return buf.getvalue()


def add_unit(
    factory: sessionmaker[Session],
    code: str,
    *,
    stage: str = "draft",
    label: str | None = None,
    pm_user_id: str | None = None,
    **fields: object,
) -> str:
    with factory() as s:
        unit = Unit(code=code, label=label or f"Label {code}", stage=stage, pm_user_id=pm_user_id)
        for name, value in fields.items():
            setattr(unit, name, value)
        s.add(unit)
        s.commit()
        return unit.id


def add_media(
    factory: sessionmaker[Session],
    store: MediaStore,
    unit_id: str,
    *,
    phase: str = "before",
    room: str | None = "Kitchen",
    kind: str = "photo",
    data: bytes | None = None,
    mime: str | None = None,
    put: bool = True,
) -> str:
    """A media row (and its bytes in the store). Returns the media id."""
    is_video = kind == "video"
    payload = data if data is not None else (FAKE_MP4 if is_video else jpeg_bytes())
    mime = mime if mime is not None else ("video/mp4" if is_video else "image/jpeg")
    with factory() as s:
        media = Media(
            unit_id=unit_id,
            phase=phase,
            room=room,
            kind=kind,
            mime=mime,
            storage_key="pending",
            sha256="0" * 64,
            bytes=len(payload),
            width=None if is_video else 1600,
            height=None if is_video else 1200,
        )
        s.add(media)
        s.flush()
        ext = "mp4" if is_video else "jpg"
        media.storage_key = f"{unit_id}/{media.id}.{ext}"
        media.sha256 = uuid4().hex * 2  # unique per row; the bytes are never re-hashed here
        s.commit()
        key = media.storage_key
        media_id = media.id
    if put:
        store.put(key, payload)
    return media_id


def add_frame(
    factory: sessionmaker[Session],
    store: MediaStore,
    media_id: str,
    unit_id: str,
    ts_s: str = "2.5",
    *,
    put: bool = True,
) -> str:
    with factory() as s:
        frame = MediaFrame(media_id=media_id, ts_s=D(ts_s), storage_key="pending")
        s.add(frame)
        s.flush()
        frame.storage_key = f"{unit_id}/frames/{media_id}/abcdef01/{int(D(ts_s) * 100):06d}.jpg"
        s.commit()
        key, frame_id = frame.storage_key, frame.id
    if put:
        store.put(key, jpeg_bytes((320, 240), (10, 120, 10)))
    return frame_id


def add_issue(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    room: str = "Kitchen",
    description: str = "Cracked tile",
    category: str = "flooring",
    severity: str = "moderate",
    needs_review: bool = False,
    removed: bool = False,
    evidence: tuple[str, str | None] | None = None,
) -> str:
    with factory() as s:
        issue = Issue(
            unit_id=unit_id,
            room=room,
            category=category,
            description=description,
            severity=severity,
            confidence=0.4 if needs_review else 0.9,
            needs_review=needs_review,
            removed=removed,
            source="assessor",
        )
        s.add(issue)
        s.flush()
        if evidence is not None:
            media_id, ts = evidence
            s.add(IssueEvidence(issue_id=issue.id, media_id=media_id, ts_s=D(ts) if ts else None))
        s.commit()
        return issue.id


def add_line(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    description: str = "Replace floor tile",
    tier: str = "high",
    total: str = "1000.00",
    status: str = "approved",
    included: bool = True,
    approval_id: str | None = None,
) -> str:
    with factory() as s:
        line = ScopeLine(
            unit_id=unit_id,
            approval_id=approval_id,
            tier=tier,
            description=description,
            measured_qty=D("10"),
            qty_unit="sqft",
            materials=D(total) / 2,
            labor=D(total) / 2,
            total=D(total),
            procurement_needed=False,
            included=included,
            status=status,
            room="Kitchen",
        )
        s.add(line)
        s.commit()
        return line.id


def add_task(
    factory: sessionmaker[Session],
    unit_id: str,
    line_id: str,
    *,
    trade: str = "flooring",
    hours: str = "16",
    remaining: str | None = None,
    status: str = "not_started",
    start: date = date(2026, 12, 1),
    finish: date = date(2026, 12, 3),
    done_on: date | None = None,
) -> str:
    with factory() as s:
        task = Task(
            unit_id=unit_id,
            scope_line_id=line_id,
            trade=trade,
            hours=D(hours),
            remaining_hours=D(remaining if remaining is not None else hours),
            status=status,
            planned_start=start,
            planned_finish=finish,
            done_on=done_on,
        )
        s.add(task)
        s.commit()
        return task.id


def add_baseline(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    budget: str = "1000.00",
    start: date = date(2026, 12, 1),
    finish: date = date(2026, 12, 10),
    version: int = 1,
) -> None:
    with factory() as s:
        s.add(
            Baseline(
                unit_id=unit_id,
                version=version,
                start_on=start,
                planned_finish=finish,
                approved_budget=D(budget),
            )
        )
        s.commit()


def add_approval(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    kind: str = "scope",
    total: str = "1000.00",
    decision: str = "pending",
    note: str | None = None,
) -> str:
    with factory() as s:
        approval = Approval(
            unit_id=unit_id, kind=kind, total=D(total), decision=decision, note=note
        )
        s.add(approval)
        s.commit()
        return approval.id


def media_ids_in(html: str, unit_id: str) -> list[str]:
    """Media ids that the page links to (``/units/<unit>/media/<id>``), in order of appearance."""
    pattern = re.compile(rf"/units/{re.escape(unit_id)}/media/([0-9a-f-]{{36}})(?=[/\"#?])")
    return list(dict.fromkeys(pattern.findall(html)))
