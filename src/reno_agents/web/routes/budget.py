"""The unit's budget: ``POST /units/{id}/budget``, from the upload page or the plan page.

Who may set it, when, and in which direction is ``set_budget``'s rule. A value it can't take
comes back on the page it was typed on, with the reason.
"""

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.db.models import User
from reno_agents.services.access import is_worker
from reno_agents.services.planning import set_budget
from reno_agents.web.deps import DB, require_roles, unit_for
from reno_agents.web.forms import AMOUNT_HELP, parse_amount
from reno_agents.web.routes.plan import form_data, render_plan
from reno_agents.web.routes.uploads import render_upload

router = APIRouter()

_TYPED_MAX = 200


@router.post("/units/{unit_id}/budget")
def unit_budget(
    request: Request,
    unit_id: str,
    back: str = Form(default="plan", max_length=20),
    user: User = Depends(require_roles("pm", "asset_manager")),
    s: Session = DB,
) -> Response:
    """Set the budget, or clear it with a blank ``budget`` field. A request without the field
    changes nothing. ``back`` is ``upload`` or ``plan``."""
    unit = unit_for(unit_id, user, s)
    from_upload = back == "upload" and is_worker(unit, user)
    # Read from the form itself: as a parameter, a blank field and a missing one look alike.
    typed = form_data(request).get("budget")
    budget = typed[:_TYPED_MAX] if isinstance(typed, str) else ""
    try:
        if not isinstance(typed, str):
            raise ValueError("Send the budget field. Leave it empty to remove the budget.")
        if len(typed) > _TYPED_MAX:  # not cut short: the cut value is not what was typed
            raise ValueError(AMOUNT_HELP)
        set_budget(s, unit.id, parse_amount(budget), actor_id=user.id)
    except ValueError as exc:
        if isinstance(exc, UnicodeError):
            raise
        message = str(exc)[:1].upper() + str(exc)[1:]
        if from_upload:
            return render_upload(request, s, unit, user, refused=(budget, message), status_code=422)
        return render_plan(request, s, unit, user, refused=(budget, message), status_code=422)
    target = f"/upload?unit_id={unit.id}" if from_upload else f"/units/{unit.id}/plan"
    return RedirectResponse(target, status_code=303)
