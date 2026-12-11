"""The vendor list: ``GET /vendors`` and the POSTs that change it.

PMs and admins add and edit vendors; only an admin deactivates one. The rules and the field
limits are ``services.vendors``'s; a value it can't take is a 422 with its reason. Admins also
get what each vendor has open, late and invoiced across units (``/vendors/summary``) and one
vendor's work unit by unit (``/vendors/{id}/summary``).
"""

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Form, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.schedule import TRADE_ORDER
from reno_agents.db.models import Task, Unit, User, Vendor
from reno_agents.services.commissions import invoiced, over_quote, tasks_of
from reno_agents.services.vendor_summary import vendor_commissions, vendor_summary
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
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, require_roles
from reno_agents.web.templating import render
from reno_agents.web.unit_view import date_text, label, money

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


# --- across units (admin) ------------------------------------------------------------------------


@router.get("/vendors/summary")
def summary(
    request: Request,
    user: User = Depends(require_roles("admin")),
    s: Session = DB,
) -> Response:
    today = local_today(request.app.state.settings)
    rows = [
        {
            "id": r.vendor_id,
            "name": r.name,
            "units_open": r.units_open,
            "open_tasks": r.open_tasks,
            "late_tasks": r.late_tasks,
            "blocked_tasks": r.blocked_tasks,
            "committed": money(r.committed),
            "invoiced": money(r.invoiced),
            "over_quote": money(r.over_quote),
            "has_over": r.over_quote > 0,
        }
        for r in vendor_summary(s, today=today)
    ]
    return render(request, "vendors/summary.html", {"rows": rows, "today": today.isoformat()})


@router.get("/vendors/{vendor_id}/summary")
def vendor_page(
    request: Request,
    vendor_id: str,
    user: User = Depends(require_roles("admin")),
    s: Session = DB,
) -> Response:
    vendor = s.get(Vendor, vendor_id)
    if vendor is None:
        raise LookupError("no such vendor")
    today = local_today(request.app.state.settings)
    units: dict[str, dict[str, Any]] = {}
    for commission in vendor_commissions(s, vendor.id):
        unit = s.get_one(Unit, commission.unit_id)
        group = units.setdefault(
            unit.id, {"id": unit.id, "code": unit.code, "label": unit.label, "commissions": []}
        )
        spent, over = invoiced(s, commission.id), over_quote(s, commission)
        group["commissions"].append(
            {
                "status": commission.status,
                "quote": money(commission.quote),
                "plan": money(commission.plan_cost),
                "invoiced": money(spent) if spent else None,
                "over": money(over) if over is not None else None,
                "tasks": [_task_row(s, task, today) for task in tasks_of(s, commission.id)],
            }
        )
    context = {
        "vendor": {
            "name": vendor.name,
            "active": vendor.active,
            "trades": ", ".join(label(t) for t in vendor.trades),
            "contact_name": vendor.contact_name,
            "phone": vendor.phone,
            "email": vendor.email,
            "note": vendor.note,
        },
        "units": list(units.values()),
    }
    return render(request, "vendors/vendor.html", context)


def _task_row(s: Session, task: Task, today: Any) -> dict[str, Any]:
    from reno_agents.db.models import ScopeLine

    line = s.get(ScopeLine, task.scope_line_id)
    done = task.status == "done"
    return {
        "description": (line.description if line else "(line removed)")
        + (" (rework)" if task.rework else ""),
        "status": label(task.status),
        "planned_finish": date_text(task.planned_finish),
        "late": not done and task.planned_finish < today,
        "blocked": task.status == "blocked",
    }
