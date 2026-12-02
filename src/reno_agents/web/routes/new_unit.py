"""Create a unit: ``GET /units/new`` and ``POST /units`` (PM or admin).

This lives in its own module, named to sort before ``units``: ``include_routes`` includes
modules in name order, and ``units`` serves ``GET /units/{unit_id}``, which would otherwise match
``/units/new`` first.
"""

import re

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.db.models import Unit, User
from reno_agents.services.activity import log_activity
from reno_agents.services.units import create_unit
from reno_agents.web.deps import DB, has_role, require_roles
from reno_agents.web.templating import render

router = APIRouter()

CREATORS = ("pm", "admin")
CODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._#/-]{0,39}")
LABEL_MAX = 120
PM_CHOICES_MAX = 200


def _pm_choices(s: Session) -> list[User]:
    users = s.scalars(select(User).where(User.active.is_(True)).order_by(User.display_name))
    return [u for u in users if has_role(u, "pm")][:PM_CHOICES_MAX]


def _form(
    request: Request, s: Session, user: User, values: dict[str, str], error: str | None, status: int
) -> Response:
    return render(
        request,
        "new_unit/new.html",
        {
            "values": values,
            "error": error,
            "pm_choices": _pm_choices(s) if has_role(user, "admin") else [],
            "code_max": 40,
            "label_max": LABEL_MAX,
        },
        status_code=status,
    )


@router.get("/units/new")
def new_unit_form(
    request: Request, user: User = Depends(require_roles(*CREATORS)), s: Session = DB
) -> Response:
    return _form(request, s, user, {"code": "", "label": "", "pm_user_id": ""}, None, 200)


def _clean(code: str, label: str) -> tuple[str, str]:
    code = code.strip()
    label = label.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in label):
        raise ValueError("The label must be on one line of plain text.")
    label = " ".join(label.split())
    if not CODE_RE.fullmatch(code):
        raise ValueError(
            "The unit code must be 1 to 40 letters, digits, spaces or . _ # / -, starting with a "
            "letter or digit."
        )
    if not label:
        raise ValueError("Give the unit a label, such as its address or floor.")
    if len(label) > LABEL_MAX or not label.isprintable():
        raise ValueError(f"The label must be plain text of at most {LABEL_MAX} characters.")
    return code, label


@router.post("/units")
def create(
    request: Request,
    code: str = Form(default="", max_length=200),
    label: str = Form(default="", max_length=1000),
    pm_user_id: str = Form(default="", max_length=64),
    user: User = Depends(require_roles(*CREATORS)),
    s: Session = DB,
) -> Response:
    values = {"code": code.strip()[:200], "label": label.strip()[:1000], "pm_user_id": pm_user_id}
    try:
        code, label = _clean(code, label)
        pm_id: str | None = None
        if pm_user_id and has_role(user, "admin"):
            chosen = s.get(User, pm_user_id)
            if chosen is None or not chosen.active or not has_role(chosen, "pm"):
                raise ValueError("The project manager must be an active user with the PM role.")
            pm_id = chosen.id
        elif has_role(user, "pm"):
            pm_id = user.id
        if s.scalar(select(Unit.id).where(Unit.code == code)) is not None:
            raise ValueError(f"A unit with the code {code!r} already exists.")
    except ValueError as exc:
        return _form(request, s, user, values, str(exc), 422)
    unit = create_unit(s, code=code, label=label, pm_user_id=pm_id)
    log_activity(
        s, unit.id, actor_id=user.id, action="unit_created", detail={"code": code, "label": label}
    )
    return RedirectResponse(f"/units/{unit.id}", status_code=303)
