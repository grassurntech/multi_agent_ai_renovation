"""Purchase orders: read one, sign it, record its delivery date, get it as a PDF.

Only the unit's PM signs or sets the delivery date. The route checks that, and so does the service
(``sign_po``); ``set_expected_delivery`` has no actor check of its own, so the route's check is
the only one there. A PO id is always looked up through the unit in the path (404 otherwise).
The PDF is built inside the handler, while the session is open.
"""

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.config import Settings
from reno_agents.db.models import PoLine, PurchaseOrder, ScopeLine, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.activity import log_activity
from reno_agents.services.coordination import set_expected_delivery, sign_po
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, owned, require_roles, unit_for
from reno_agents.web.errors import error_response
from reno_agents.web.forms import parse_date
from reno_agents.web.pdf import PoPdfLine, po_number, po_pdf
from reno_agents.web.routes.plan import require_unit_pm
from reno_agents.web.templating import render

router = APIRouter()

VIEWERS = ("pm", "asset_manager", "admin")
# A delivery date is a plan, not a record: far-off dates would push every task of the PO out of
# the schedule (or past the calendar), so only a window around today is accepted.
DELIVERY_DAYS_BACK = 30
DELIVERY_DAYS_AHEAD = 730
SIGNED_ALREADY = "This PO was already signed. Reload to see the latest."
STAGE_CHANGED = "This unit changed: it is no longer approved or in progress. Reload the page."
LIVE_STAGES = (Stage.APPROVED, Stage.IN_PROGRESS)


def delivery_date(raw: str, *, today: date, optional: bool) -> date | None:
    """The delivery date typed in the form. Blank is ``None`` when ``optional``, else an error."""
    if optional and not raw.strip():
        return None
    when = parse_date(raw, field="expected delivery")
    earliest = today - timedelta(days=DELIVERY_DAYS_BACK)
    latest = today + timedelta(days=DELIVERY_DAYS_AHEAD)
    if not earliest <= when <= latest:
        raise ValueError(
            f"expected delivery must be between {earliest.isoformat()} and {latest.isoformat()}"
        )
    return when


def po_lines(s: Session, po: PurchaseOrder) -> list[PoPdfLine]:
    """The PO's lines with the description of the scope line each one buys for."""
    rows = s.execute(
        select(PoLine, ScopeLine)
        .join(ScopeLine, ScopeLine.id == PoLine.scope_line_id)
        .where(PoLine.po_id == po.id)
        .order_by(ScopeLine.created_at, PoLine.sku, PoLine.id)
    ).all()
    return [
        PoPdfLine(
            sku=line.sku,
            description=f"{scope.room or 'Other'}: {scope.description}",
            qty=line.qty,
            unit_cost=line.unit_cost,
            amount=line.amount,
        )
        for line, scope in rows
    ]


def _po_of(s: Session, user: User, unit_id: str, po_id: str) -> tuple[Unit, PurchaseOrder]:
    unit = unit_for(unit_id, user, s)
    return unit, owned(s, PurchaseOrder, po_id, unit.id)


def _money(amount: Any) -> str:
    return f"{amount:,.2f}"


@router.get("/units/{unit_id}/pos/{po_id}")
def po_page(
    request: Request,
    unit_id: str,
    po_id: str,
    user: User = Depends(require_roles(*VIEWERS)),
    s: Session = DB,
) -> Response:
    unit, po = _po_of(s, user, unit_id, po_id)
    settings: Settings = request.app.state.settings
    is_pm = has_role(user, "pm") and (unit.pm_user_id is None or unit.pm_user_id == user.id)
    live = Stage(unit.stage) in LIVE_STAGES
    context = {
        "unit": {"id": unit.id, "code": unit.code, "label": unit.label},
        "po": {
            "id": po.id,
            "number": po_number(po),
            "supplier": po.supplier,
            "status": po.status,
            "total": _money(po.total),
            "created": po.created_at.date().isoformat(),
            "expected_delivery": po.expected_delivery.isoformat() if po.expected_delivery else "",
            "signed": po.signed_at.date().isoformat() if po.signed_at else "",
        },
        "lines": [
            {
                "sku": ln.sku,
                "description": ln.description,
                "qty": ln.qty,
                "unit_cost": _money(ln.unit_cost),
                "amount": _money(ln.amount),
            }
            for ln in po_lines(s, po)
        ],
        "currency": settings.currency,
        "can_sign": is_pm and live and po.status == "draft",
        "can_set_delivery": is_pm and live and po.status == "issued",
    }
    return render(request, "pos/po.html", context)


@router.get("/units/{unit_id}/pos/{po_id}/pdf")
def po_pdf_file(
    request: Request,
    unit_id: str,
    po_id: str,
    user: User = Depends(require_roles(*VIEWERS)),
    s: Session = DB,
) -> Response:
    unit, po = _po_of(s, user, unit_id, po_id)
    settings: Settings = request.app.state.settings
    data = po_pdf(po, po_lines(s, po), unit, settings)
    name = po_number(po).replace(" ", "-").lower()
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{name}.pdf"'},
    )


@router.post("/units/{unit_id}/pos/{po_id}/sign")
def sign(
    request: Request,
    unit_id: str,
    po_id: str,
    expected_delivery: str = Form(default="", max_length=20),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit, po = _po_of(s, user, unit_id, po_id)
    require_unit_pm(unit, user)
    if po.status != "draft":
        return error_response(request, 409, SIGNED_ALREADY)
    today = local_today(request.app.state.settings)
    when = delivery_date(expected_delivery, today=today, optional=True)
    sign_po(s, po.id, pm_id=user.id, expected_delivery=when)
    return RedirectResponse(f"/units/{unit.id}/pos/{po.id}", status_code=303)


@router.post("/units/{unit_id}/pos/{po_id}/delivery")
def delivery(
    request: Request,
    unit_id: str,
    po_id: str,
    expected_delivery: str = Form(default="", max_length=20),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit, po = _po_of(s, user, unit_id, po_id)
    require_unit_pm(unit, user)
    if Stage(unit.stage) not in LIVE_STAGES:  # set_expected_delivery checks neither stage nor actor
        return error_response(request, 409, STAGE_CHANGED)
    today = local_today(request.app.state.settings)
    when = delivery_date(expected_delivery, today=today, optional=False)
    assert when is not None
    set_expected_delivery(s, po.id, when)
    log_activity(
        s,
        unit.id,
        actor_id=user.id,
        action="po_delivery_set",
        detail={"po_id": po.id, "supplier": po.supplier, "expected_delivery": when},
    )
    return RedirectResponse(f"/units/{unit.id}/pos/{po.id}", status_code=303)
