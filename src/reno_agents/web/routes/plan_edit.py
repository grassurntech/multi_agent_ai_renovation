"""Editing the plan one line at a time: the routes behind the plan page's edit panels.

``POST …/plan/lines`` adds a line, ``POST …/plan/lines/{id}`` saves one and
``POST …/plan/lines/{id}/delete`` removes a hand-added one. The unit's PM may while the plan is
theirs to change, and an asset manager while it waits for their decision; the service
(``services.scope_edit``) decides, checks every value and records old and new values.

A save carries ``line_seen``, the version of the line the person was looking at: if the line
changed since, the answer is a 409 "reload" and nothing is written. An in-place (htmx) save
also carries ``choices_seen``, the page's fingerprint of every line. Only a page that was
current gets a new one with its updated card; a page that was behind elsewhere is reloaded, so
its old checkboxes and panels can't be saved over newer values.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from reno_agents.config import Settings
from reno_agents.db.models import ScopeLine, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import is_pm
from reno_agents.services.planning import lock_unit
from reno_agents.services.reference_admin import active_reference
from reno_agents.services.scope_edit import (
    LineEditError,
    StaleLine,
    add_line,
    delete_line,
    edit_line,
)
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, require_roles, unit_for
from reno_agents.web.errors import error_response
from reno_agents.web.plan_cards import PANEL_FIELDS, FailedEdit, edit_from_form
from reno_agents.web.routes.plan import (
    STALE_MESSAGE,
    choices_digest,
    form_data,
    plan_context,
    proposed,
    render_plan,
    scope_lines,
)
from reno_agents.web.templating import is_htmx, render

router = APIRouter()

_editor = require_roles("pm", "asset_manager")
_FIELD_MAX = 1000  # longer than any field's own limit, so it is still refused, not echoed whole


def _posted(form: FormData) -> dict[str, str]:
    """The panel's fields that were sent, as text (an uploaded file counts as not sent)."""
    posted = {}
    for name in (*PANEL_FIELDS, "line_seen"):
        value = form.get(name)
        if isinstance(value, str):
            posted[name] = value[:_FIELD_MAX]
    return posted


def _line_of(s: Session, unit: Unit, line_id: str) -> ScopeLine:
    """The line, if it is this unit's; another unit's answers like one that doesn't exist."""
    line = s.get(ScopeLine, line_id)
    if line is None or line.unit_id != unit.id:
        raise LookupError("no such line on this unit")
    return line


def _refused(request: Request, s: Session, unit: Unit, user: User, failed: FailedEdit) -> Response:
    """422 with the panel reopened: just the line's card for htmx, else the whole page."""
    if is_htmx(request) and failed.line_id:
        context = plan_context(request, s, unit, user, failed=failed)
        context |= {
            "line": context["line_views"][failed.line_id],
            "panel": context["panels"][failed.line_id],
        }
        return render(request, "plan/_line.html", context, status_code=422)
    return render_plan(request, s, unit, user, failed=failed, status_code=422)


@router.post("/units/{unit_id}/plan/lines")
def plan_add_line(
    request: Request,
    unit_id: str,
    user: User = Depends(_editor),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    posted = _posted(form_data(request))
    settings: Settings = request.app.state.settings
    try:
        line = add_line(
            s,
            unit.id,
            edit_from_form(posted, None),
            actor_id=user.id,
            ref=active_reference(s, settings),
            today=local_today(settings),
        )
    except LineEditError as exc:
        return _refused(request, s, unit, user, FailedEdit("", posted, exc.errors))
    return RedirectResponse(f"/units/{unit.id}/plan#line-{line.id}", status_code=303)


@router.post("/units/{unit_id}/plan/lines/{line_id}")
def plan_edit_line(
    request: Request,
    unit_id: str,
    line_id: str,
    user: User = Depends(_editor),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    _line_of(s, unit, line_id)
    unit = lock_unit(s, unit.id)  # nothing may change between this check and the save
    current = _line_of(s, unit, line_id)
    tier_before = current.tier
    form = form_data(request)
    posted = _posted(form)
    page_was_current = form.get("choices_seen") == choices_digest(proposed(scope_lines(s, unit.id)))
    settings: Settings = request.app.state.settings
    try:
        line = edit_line(
            s,
            line_id,
            edit_from_form(posted, current),
            actor_id=user.id,
            expected=posted.get("line_seen", ""),
            ref=active_reference(s, settings),
            today=local_today(settings),
            unit_id=unit.id,
        )
    except StaleLine:
        return error_response(request, 409, STALE_MESSAGE)
    except LineEditError as exc:
        return _refused(request, s, unit, user, FailedEdit(line_id, posted, exc.errors))
    if not is_htmx(request):
        return RedirectResponse(f"/units/{unit.id}/plan#line-{line.id}", status_code=303)
    redraw = unit.stage != Stage.PLANNED.value or not is_pm(unit, user)
    if redraw or line.tier != tier_before or not page_was_current:
        # The card moves column, the waiting approval's total changed, or the rest of the page
        # is out of date: redraw it all.
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    context = plan_context(request, s, unit, user)
    context |= {"line": context["line_views"][line.id], "panel": context["panels"][line.id]}
    return render(request, "plan/_saved_line.html", context)


@router.post("/units/{unit_id}/plan/lines/{line_id}/delete")
def plan_delete_line(
    request: Request,
    unit_id: str,
    line_id: str,
    user: User = Depends(_editor),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    _line_of(s, unit, line_id)
    posted = _posted(form_data(request))
    try:
        delete_line(
            s,
            line_id,
            actor_id=user.id,
            expected=posted.get("line_seen", ""),
            unit_id=unit.id,
        )
    except StaleLine:
        return error_response(request, 409, STALE_MESSAGE)
    except LineEditError as exc:
        return _refused(request, s, unit, user, FailedEdit(line_id, {}, exc.errors))
    return RedirectResponse(f"/units/{unit.id}/plan", status_code=303)
