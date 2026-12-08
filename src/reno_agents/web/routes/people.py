"""Saving the People box of a unit: ``POST /units/{unit_id}/people``.

The box posts each list the user was offered as ``<slot>``, with what it showed when the page was
opened as ``was_<slot>``; an empty value means nobody. ``services.assignment`` decides who may
change which slot and writes the audit log.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from reno_agents.db.models import User
from reno_agents.services.assignment import SLOTS, set_people
from reno_agents.web.deps import DB, require_roles, unit_for
from reno_agents.web.routes.plan import form_data

router = APIRouter()


def _chosen(form: FormData, key: str) -> str | None:
    """A field's user id, or None for "nobody". A field that is missing or is not text is
    refused: read as "nobody", it would empty the slot."""
    value = form.get(key)
    if not isinstance(value, str):
        raise ValueError("The People form was incomplete. Reload the page and try again.")
    return value or None


@router.post("/units/{unit_id}/people")
def save_people(
    request: Request,
    unit_id: str,
    user: User = Depends(require_roles("admin", "pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    form = form_data(request)
    # Read from the form itself: FastAPI treats an empty value as an absent field, and here empty
    # means "nobody". A slot was offered when its ``was_`` field came back.
    changes = {
        slot: (_chosen(form, f"was_{slot}"), _chosen(form, slot))
        for slot in SLOTS
        if f"was_{slot}" in form
    }
    set_people(s, unit.id, actor_id=user.id, changes=changes)
    return RedirectResponse(f"/units/{unit.id}", status_code=303)
