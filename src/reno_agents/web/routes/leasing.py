"""The leasing view: ``GET /leasing``. Units that are ready to lease, in two tabs: ``ready``
(the default) and ``leased``.

Leasing users and admins see every ready unit, and can mark one leased or set its move-in date
(the POSTs are in ``unit_dates``); others see the ready units they may open, read-only.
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
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, require_roles
from reno_agents.web.paging import MAX_PAGE, make_pager, page_slice
from reno_agents.web.templating import render
from reno_agents.web.unit_view import date_text, number, room_rank

router = APIRouter()

PHOTOS_PER_UNIT = 4
TABS = ("ready", "leased")
# What the page says after a redirect (``?notice=<key>``); any other value shows nothing.
NOTICES = {
    "leased": "Marked leased.",
    "undone": "No longer marked leased.",
    "move_in": "Move-in date saved.",
}


@dataclass(frozen=True)
class ReadyUnit:
    id: str
    code: str
    label: str
    bedrooms: str | None
    bathrooms: str | None
    sq_ft: str | None
    completed_on: str
    leased_on: str | None
    move_in_on: str | None
    photos: list[tuple[str, str]]  # (media id, alt text)


@router.get("/leasing")
def leasing(
    request: Request,
    page: int = Query(default=1, ge=1, le=MAX_PAGE),
    tab: str = Query(default="ready", max_length=20),
    notice: str = Query(default="", max_length=20),
    user: User = Depends(require_roles("leasing", "pm", "asset_manager", "admin")),
    s: Session = DB,
) -> Response:
    if tab not in TABS:
        raise ValueError("Unknown leasing tab")
    leased = Unit.leased_on.is_not(None) if tab == "leased" else Unit.leased_on.is_(None)
    query = select(Unit).where(Unit.stage == Stage.READY_TO_LEASE.value, leased)
    can_lease = holds(user, "leasing") or holds(user, "admin")
    if not can_lease:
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
            leased_on=u.leased_on.isoformat() if u.leased_on else None,
            move_in_on=u.move_in_on.isoformat() if u.move_in_on else None,
            photos=[
                (m.id, f"{m.room or 'Unit'}, finished") for m in photos[u.id][:PHOTOS_PER_UNIT]
            ],
        )
        for u in chunk
    ]
    filters = {"tab": tab} if tab != "ready" else {}
    return render(
        request,
        "leasing/index.html",
        {
            "units": units,
            "pager": make_pager("/leasing", filters, page, len(ready)),
            "tab": tab,
            "can_lease": can_lease,
            "today": local_today(request.app.state.settings).isoformat(),
            "notice": NOTICES.get(notice, ""),
        },
    )
