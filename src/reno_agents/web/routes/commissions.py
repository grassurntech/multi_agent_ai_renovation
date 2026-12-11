"""Giving tasks to vendors, from the tracking page: ``POST /units/{id}/commissions`` and the
change, cancel and invoice POSTs under it.

Only the unit's PM. The rules are ``services.commissions``'s and ``record_commission_invoice``'s;
the route checks the role and that the ids belong to the unit, and reads what was typed. A task
someone else has just given away answers 409.
"""

from decimal import Decimal

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from reno_agents.db.models import Commission, Task, Unit, User
from reno_agents.services.commissions import (
    TaskTaken,
    cancel_commission,
    commission_tasks,
    revise_commission,
)
from reno_agents.services.coordination import record_commission_invoice
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, owned, require_roles, unit_for
from reno_agents.web.forms import AMOUNT_HELP, parse_amount
from reno_agents.web.routes.plan import require_unit_pm
from reno_agents.web.routes.tracking import done, problem

router = APIRouter()

_TYPED_MAX = 40
_ANCHOR = "h-vendors"


def _amount(typed: str, field: str) -> Decimal:
    """An amount as people type it (``$2,400``); ``ValueError`` naming ``field``."""
    try:
        amount = parse_amount(typed)
    except ValueError:
        raise ValueError(f"{field}: {AMOUNT_HELP}") from None
    if amount is None:
        raise ValueError(f"{field}: {AMOUNT_HELP}")
    return amount


def _positive(typed: str, field: str) -> Decimal:
    amount = _amount(typed, field)
    if amount <= 0:
        raise ValueError(f"{field}: Enter an amount above 0.")
    return amount


def _unit_of_pm(unit_id: str, user: User, s: Session) -> Unit:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    return unit


def _require_tasks(s: Session, unit: Unit, task_ids: list[str]) -> None:
    for task_id in task_ids:
        owned(s, Task, task_id, unit.id)


def _given(unit_id: str, commission: Commission) -> Response:
    notice = "quote_pending" if commission.status == "pending" else "commissioned"
    return done(unit_id, notice, _ANCHOR)


@router.post("/units/{unit_id}/commissions")
def create(
    request: Request,
    unit_id: str,
    vendor_id: str = Form(default="", max_length=64),
    quote: str = Form(default="", max_length=_TYPED_MAX),
    task_id: list[str] = Form(default=[]),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = _unit_of_pm(unit_id, user, s)
    _require_tasks(s, unit, task_id)
    amount = _amount(quote, "Quote")
    if not vendor_id:
        raise ValueError("Choose a vendor")
    try:
        commission = commission_tasks(
            s,
            unit.id,
            vendor_id=vendor_id,
            task_ids=task_id,
            quote=amount,
            actor_id=user.id,
            today=local_today(request.app.state.settings),
        )
    except TaskTaken as exc:
        s.rollback()
        return problem(request, 409, str(exc), unit=unit)
    return _given(unit.id, commission)


@router.post("/units/{unit_id}/commissions/{commission_id}/revise")
def revise(
    request: Request,
    unit_id: str,
    commission_id: str,
    quote: str = Form(default="", max_length=_TYPED_MAX),
    task_id: list[str] = Form(default=[]),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = _unit_of_pm(unit_id, user, s)
    commission = owned(s, Commission, commission_id, unit.id)
    _require_tasks(s, unit, task_id)
    amount = _amount(quote, "Quote")
    try:
        new = revise_commission(
            s,
            commission.id,
            task_ids=task_id,
            quote=amount,
            actor_id=user.id,
            today=local_today(request.app.state.settings),
        )
    except TaskTaken as exc:
        s.rollback()
        return problem(request, 409, str(exc), unit=unit)
    return _given(unit.id, new)


@router.post("/units/{unit_id}/commissions/{commission_id}/cancel")
def cancel(
    unit_id: str,
    commission_id: str,
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = _unit_of_pm(unit_id, user, s)
    commission = owned(s, Commission, commission_id, unit.id)
    cancel_commission(s, commission.id, actor_id=user.id)
    return done(unit.id, "commission_cancelled", _ANCHOR)


@router.post("/units/{unit_id}/commissions/{commission_id}/invoices")
def invoice(
    unit_id: str,
    commission_id: str,
    invoice_ref: str = Form(default="", max_length=64),
    total: str = Form(default="", max_length=_TYPED_MAX),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = _unit_of_pm(unit_id, user, s)
    commission = owned(s, Commission, commission_id, unit.id)
    record_commission_invoice(
        s,
        commission.id,
        invoice_ref=invoice_ref,
        total=_positive(total, "Invoice total"),
        actor_id=user.id,
    )
    return done(unit.id, "vendor_invoice", _ANCHOR)
