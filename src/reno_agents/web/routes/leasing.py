"""The leasing view: ``GET /leasing``. Units that are ready to lease, read-only.

Leasing users and admins see every ready unit; others see the ready units they may open.
Leasing users see this page instead of the dashboard. It shows the facts a leasing agent needs and
the finished-work photos (``phase = after``); the media routes let a leasing user fetch those
photos only while the unit is ready to lease.
"""

from collections import defaultdict
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from reno_agents.db.models import Media, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import holds, visible
from reno_agents.web.deps import DB, require_roles
from reno_agents.web.paging import MAX_PAGE, make_pager, page_slice
from reno_agents.web.templating import render
from reno_agents.web.unit_view import date_text, number, room_rank

router = APIRouter()

PHOTOS_PER_UNIT = 4


@dataclass(frozen=True)
class ReadyUnit:
    id: str
    code: str
    label: str
    bedrooms: str | None
    bathrooms: str | None
    sq_ft: str | None
    completed_on: str
    photos: list[tuple[str, str]]  # (media id, alt text)


@router.get("/leasing")
def leasing(
    request: Request,
    page: int = Query(default=1, ge=1, le=MAX_PAGE),
    user: User = Depends(require_roles("leasing", "pm", "asset_manager", "admin")),
    s: Session = DB,
) -> Response:
    query = select(Unit).where(Unit.stage == Stage.READY_TO_LEASE.value)
    if not (holds(user, "leasing") or holds(user, "admin")):
        query = query.where(visible(user))  # others see only their own ready units
    ready = sorted(s.scalars(query), key=lambda u: (u.code, u.id))
    chunk = page_slice(ready, page)
    photos: dict[str, list[Media]] = defaultdict(list)
    if chunk:
        rows = s.scalars(
            select(Media).where(
                Media.unit_id.in_([u.id for u in chunk]),
                Media.phase == "after",
                Media.kind == "photo",
            )
        )
        for m in sorted(rows, key=lambda m: (room_rank(m.room), m.created_at, m.id)):
            photos[m.unit_id].append(m)
    units = [
        ReadyUnit(
            id=u.id,
            code=u.code,
            label=u.label,
            bedrooms=str(u.bedrooms) if u.bedrooms is not None else None,
            bathrooms=number(u.bathrooms) if u.bathrooms is not None else None,
            sq_ft=f"{u.sq_ft:,}" if u.sq_ft is not None else None,
            completed_on=date_text(u.completed_on),
            photos=[
                (m.id, f"{m.room or 'Unit'}, finished") for m in photos[u.id][:PHOTOS_PER_UNIT]
            ],
        )
        for u in chunk
    ]
    pager = make_pager("/leasing", {}, page, len(ready))
    return render(request, "leasing/index.html", {"units": units, "pager": pager})
