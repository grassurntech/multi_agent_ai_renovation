"""The vendor list: ``GET /vendors`` and the POSTs that change it.

PMs and admins add and edit vendors; only an admin deactivates one. The rules and the field
limits are ``services.vendors``'s; a value it can't take is a 422 with its reason.
"""

from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.schedule import TRADE_ORDER
from reno_agents.db.models import User, Vendor
from reno_agents.services.vendors import (
    CONTACT_MAX,
    EMAIL_MAX,
    NAME_MAX,
    NOTE_MAX,
    PHONE_MAX,
    VendorInput,
    add_vendor,
    edit_vendor,
    set_vendor_active,
)
from reno_agents.web.deps import DB, has_role, require_roles
from reno_agents.web.templating import render
from reno_agents.web.unit_view import label

router = APIRouter()

EDITORS = ("pm", "admin")
# What the page says after a redirect (``?notice=<key>``); any other value shows nothing.
NOTICES = {
    "added": "Vendor added.",
    "saved": "Vendor saved.",
    "activated": "Vendor activated.",
    "deactivated": "Vendor deactivated. It keeps its history and can't be given new work.",
}
# Generous: the service enforces the real limits, with a message that names the field.
_TYPED_MAX = 2000


@dataclass(frozen=True)
class VendorForm:
    name: str = Form(default="", max_length=_TYPED_MAX)
    contact_name: str = Form(default="", max_length=_TYPED_MAX)
    phone: str = Form(default="", max_length=_TYPED_MAX)
    email: str = Form(default="", max_length=_TYPED_MAX)
    note: str = Form(default="", max_length=_TYPED_MAX)


def _input(form: VendorForm, trades: list[str]) -> VendorInput:
    return VendorInput(
        name=form.name,
        trades=tuple(trades),
        contact_name=form.contact_name,
        phone=form.phone,
        email=form.email,
        note=form.note,
    )


def _done(notice: str) -> Response:
    return RedirectResponse(f"/vendors?notice={notice}", status_code=303)


@router.get("/vendors")
def vendor_list(
    request: Request,
    notice: str = Query(default="", max_length=20),
    user: User = Depends(require_roles(*EDITORS)),
    s: Session = DB,
) -> Response:
    vendors = sorted(s.scalars(select(Vendor)), key=lambda v: (not v.active, v.name_key, v.id))
    return render(
        request,
        "vendors/index.html",
        {
            "vendors": [
                {
                    "id": v.id,
                    "name": v.name,
                    "trades": list(v.trades),
                    "trade_names": ", ".join(label(t) for t in v.trades),
                    "contact_name": v.contact_name,
                    "phone": v.phone,
                    "email": v.email,
                    "note": v.note,
                    "active": v.active,
                }
                for v in vendors
            ],
            "trades": [(t, label(t).capitalize()) for t in TRADE_ORDER],
            "limits": {
                "name": NAME_MAX,
                "contact_name": CONTACT_MAX,
                "phone": PHONE_MAX,
                "email": EMAIL_MAX,
                "note": NOTE_MAX,
            },
            "can_deactivate": has_role(user, "admin"),
            "notice": NOTICES.get(notice, ""),
        },
    )


@router.post("/vendors")
def create_vendor(
    form: VendorForm = Depends(),
    trades: list[str] = Form(default=[]),
    user: User = Depends(require_roles(*EDITORS)),
    s: Session = DB,
) -> Response:
    add_vendor(s, _input(form, trades), actor_id=user.id)
    return _done("added")


@router.post("/vendors/{vendor_id}")
def save_vendor(
    vendor_id: str,
    form: VendorForm = Depends(),
    trades: list[str] = Form(default=[]),
    user: User = Depends(require_roles(*EDITORS)),
    s: Session = DB,
) -> Response:
    edit_vendor(s, vendor_id, _input(form, trades), actor_id=user.id)
    return _done("saved")


@router.post("/vendors/{vendor_id}/active")
def vendor_active(
    vendor_id: str,
    active: str = Form(default="", max_length=5),
    user: User = Depends(require_roles("admin")),
    s: Session = DB,
) -> Response:
    if active not in ("0", "1"):
        raise ValueError("Say whether the vendor should be active")
    set_vendor_active(s, vendor_id, active == "1", actor_id=user.id)
    return _done("activated" if active == "1" else "deactivated")
