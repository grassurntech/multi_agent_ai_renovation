"""The unit page: `GET /units/{unit_id}` and its section partials `GET /units/{unit_id}/_{name}`.

Read-only. Each section is built by ``unit_view`` and rendered from ``units/_<name>.html``, both
inline on the page and alone as an HTMX partial, so another screen can refresh one section after
an action (``hx-get="/units/<id>/_budget" hx-target="#sec-budget" hx-swap="outerHTML"``).

Routes of this module start with ``/units/{unit_id}``; ``GET /units/new`` belongs to another
module, which is included first (module names are included in order).
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from reno_agents.db.models import Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import is_pm, is_worker
from reno_agents.web.deps import DB, has_role, require_roles, unit_for
from reno_agents.web.templating import render
from reno_agents.web.unit_view import (
    SECTION_BY_NAME,
    SECTIONS,
    build_sections,
    people_context,
    unit_header,
)

router = APIRouter()

# What the page says after saving a date (``?notice=<key>``); any other value shows nothing.
NOTICES = {"ready_by": "Ready-to-lease date saved.", "move_in": "Move-in date saved."}

# The unit page is for the people who work on units. Leasing sees the leasing view instead.
UNIT_ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "admin")


@router.get("/units/{unit_id}")
def unit_page(
    request: Request,
    notice: str = "",
    user: User = Depends(require_roles(*UNIT_ROLES)),  # before the unit: a 403 never says "exists"
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    settings = request.app.state.settings
    context = build_sections(s, unit, settings, show_errors=has_role(user, "admin"), viewer=user)
    context.update({"unit": unit_header(s, unit), "sections": SECTIONS})
    context["notice"] = NOTICES.get(notice, "")
    context["people"] = people_context(s, unit, user)
    context["plan_is_mine"] = unit.stage == Stage.PLANNED and is_pm(unit, user)
    context["can_work"] = is_worker(unit, user)  # Issues and Upload photos
    return render(request, "units/page.html", context)


@router.get("/units/{unit_id}/_{section}")
def unit_section(
    request: Request,
    section: str,
    user: User = Depends(require_roles(*UNIT_ROLES)),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    spec = SECTION_BY_NAME.get(section)
    if spec is None:
        raise HTTPException(status_code=404, detail="Not found")
    settings = request.app.state.settings
    context = build_sections(
        s, unit, settings, [spec.name], show_errors=has_role(user, "admin"), viewer=user
    )
    context["unit"] = unit_header(s, unit)
    return render(request, spec.partial or f"units/_{spec.name}.html", context)
