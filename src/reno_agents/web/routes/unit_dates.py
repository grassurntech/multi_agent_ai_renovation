"""The unit's dates: ready to lease, move-in, and leasing's leased mark.

``POST /units/{id}/ready-by`` and ``/move-in`` from the unit page (move-in also from the leasing
page); ``POST /leasing/{id}/leased`` and ``/leased/undo`` from the leasing page. Who may do what,
and which dates are allowed, is ``services.unit_dates``'s rule. An empty field means no date.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.db.models import Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.unit_dates import mark_leased, set_move_in, set_ready_by, undo_leased
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, require_roles, unit_for
from reno_agents.web.forms import parse_date

router = APIRouter()

_DATE_MAX = 20
LEASING_ROLES = ("leasing", "admin")


def _optional_date(raw: str, field: str) -> date | None:
    return parse_date(raw, field=field) if raw.strip() else None


def _leasing_unit(unit_id: str, user: User, s: Session) -> Unit:
    """The unit for someone acting from the leasing page: leasing reaches any ready unit; for
    everything else the usual rule applies (404 for a unit the user can't open)."""
    unit = s.get(Unit, unit_id)
    ready = unit is not None and unit.stage == Stage.READY_TO_LEASE.value
    if unit is not None and ready and any(has_role(user, role) for role in LEASING_ROLES):
        return unit
    return unit_for(unit_id, user, s)


def _see_unit(unit_id: str, notice: str) -> Response:
    return RedirectResponse(f"/units/{unit_id}?notice={notice}#sec-overview", status_code=303)


@router.post("/units/{unit_id}/ready-by")
def save_ready_by(
    request: Request,
    unit_id: str,
    ready_by: str = Form(default="", max_length=_DATE_MAX),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    when = _optional_date(ready_by, "Ready-to-lease date")
    today = local_today(request.app.state.settings)
    set_ready_by(s, unit.id, when, actor_id=user.id, today=today)
    return _see_unit(unit.id, "ready_by")


@router.post("/units/{unit_id}/move-in")
def save_move_in(
    request: Request,
    unit_id: str,
    move_in_on: str = Form(default="", max_length=_DATE_MAX),
    back: str = Form(default="unit", max_length=20),
    user: User = Depends(require_roles("pm", *LEASING_ROLES)),
    s: Session = DB,
) -> Response:
    unit = _leasing_unit(unit_id, user, s)
    when = _optional_date(move_in_on, "Move-in date")
    today = local_today(request.app.state.settings)
    set_move_in(s, unit.id, when, actor_id=user.id, today=today)
    if back == "leasing":
        tab = "tab=leased&" if unit.leased_on else ""
        return RedirectResponse(f"/leasing?{tab}notice=move_in", status_code=303)
    return _see_unit(unit.id, "move_in")


@router.post("/leasing/{unit_id}/leased")
def lease(
    request: Request,
    unit_id: str,
    leased_on: str = Form(default="", max_length=_DATE_MAX),
    move_in_on: str = Form(default="", max_length=_DATE_MAX),
    user: User = Depends(require_roles(*LEASING_ROLES)),
    s: Session = DB,
) -> Response:
    unit = _leasing_unit(unit_id, user, s)
    today = local_today(request.app.state.settings)
    mark_leased(
        s,
        unit.id,
        actor_id=user.id,
        leased_on=_optional_date(leased_on, "Leased date") or today,
        move_in_on=_optional_date(move_in_on, "Move-in date"),
        today=today,
    )
    return RedirectResponse("/leasing?notice=leased", status_code=303)


@router.post("/leasing/{unit_id}/leased/undo")
def undo_lease(
    unit_id: str,
    user: User = Depends(require_roles(*LEASING_ROLES)),
    s: Session = DB,
) -> Response:
    unit = _leasing_unit(unit_id, user, s)
    undo_leased(s, unit.id, actor_id=user.id)
    return RedirectResponse("/leasing?tab=leased&notice=undone", status_code=303)
