"""The approvals inbox and the asset manager's decisions.

``GET /approvals`` shows each signed-in user only what they can act on:
- an asset manager sees pending scope approvals, change requests and vendor quotes over plan
  (their own requests are listed, without a decide form: no self-approval);
- a PM sees the draft POs they can sign: their own units', while the unit is approved or in
  progress.

``POST /approvals/{id}/decide`` calls ``decide_am_approval``, ``decide_change_request`` or
``decide_commission``. The service rules stay authoritative (an active asset manager who didn't
make the request). A request that was already decided is a 409, so two asset managers acting
together get one effect.
"""

from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.costing import over_budget
from reno_agents.config import Settings
from reno_agents.db.models import Approval, Commission, PurchaseOrder, Unit, User, Vendor
from reno_agents.services.commissions import QuoteChanged, budget_change, decide_commission
from reno_agents.services.coordination import decide_change_request
from reno_agents.services.planning import NOTE_MAX, clean_text, decide_am_approval
from reno_agents.services.reference_admin import active_reference
from reno_agents.services.scope_edit import approval_version, edited_since_requested
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, require_roles
from reno_agents.web.errors import error_response
from reno_agents.web.templating import render

router = APIRouter()

KIND_LABELS = {"scope": "Plan", "change_request": "Change request", "commission": "Vendor quote"}
DECISIONS = {"approve": True, "reject": False}
ALREADY_DECIDED = "This request was already decided, or changed. Reload to see the latest."
CHANGED_SINCE_SEEN = (
    "This scope was edited after your page showed it. Reload and check it before deciding."
)


def _money(amount: Any) -> str:
    return f"{amount:,.2f}"


def _seen_amount(seen: str) -> Decimal | None:
    """The budget change the page showed, or None for a request that didn't send one."""
    try:
        return Decimal(seen) if seen else None
    except ArithmeticError:
        raise ValueError("Reload the page and try again.") from None


def _budget_effect(change: Decimal, currency: str) -> str:
    """What approving a vendor quote will do to the approved budget, in words."""
    if change > 0:
        return f"Approving adds {currency} {_money(change)} to the approved budget."
    if change < 0:
        return f"Approving takes {currency} {_money(-change)} off the approved budget."
    return "Approving leaves the approved budget as it is."


@router.get("/approvals")
def inbox(
    request: Request,
    user: User = Depends(require_roles("pm", "asset_manager")),
    s: Session = DB,
) -> Response:
    settings: Settings = request.app.state.settings
    show_approvals = has_role(user, "asset_manager")
    show_pos = has_role(user, "pm")
    approvals: list[dict[str, Any]] = []
    if show_approvals:
        rows = s.execute(
            select(Approval, Unit)
            .join(Unit, Unit.id == Approval.unit_id)
            .where(Approval.decision == "pending")
            .order_by(Approval.created_at, Approval.id)
        ).all()
        names = {
            u.id: u.display_name
            for u in s.scalars(
                select(User).where(User.id.in_({a.requested_by for a, _ in rows if a.requested_by}))
            )
        }
        quotes = {
            commission.approval_id: (commission, vendor)
            for commission, vendor in s.execute(
                select(Commission, Vendor)
                .join(Vendor, Vendor.id == Commission.vendor_id)
                .where(Commission.approval_id.in_([a.id for a, _ in rows]))
            ).all()
        }
        for approval, unit in rows:
            change = quote_over = quote_effect = vendor_name = seen_effect = ""
            quoted = approval.kind == "commission"
            if quoted and approval.id in quotes:
                commission, vendor = quotes[approval.id]
                vendor_name = vendor.name + ("" if vendor.active else " (deactivated)")
                # The original total is what the plan had left for these tasks.
                plan = approval.original_total or Decimal("0")
                quote_over = _money(approval.total - plan)
                change = f"plan {_money(plan)}"
                old = s.get(Commission, commission.replaces_id) if commission.replaces_id else None
                if old is not None and old.status == "committed":
                    change += f" · committed now at {_money(old.quote)}"
                effect = budget_change(s, commission)
                quote_effect = _budget_effect(effect, settings.currency)
                seen_effect = str(effect)
            elif approval.original_total is not None:
                change = f"first approved at {_money(approval.original_total)}"
            over = None if quoted else over_budget(approval.total, approval.budget)
            approvals.append(
                {
                    "id": approval.id,
                    "kind_label": KIND_LABELS.get(approval.kind, "Approval"),
                    "unit_id": unit.id,
                    "unit_code": unit.code,
                    "unit_label": unit.label,
                    "href": f"/units/{unit.id}/{'tracking' if quoted else 'plan'}",
                    "vendor": vendor_name,
                    "quote_over": quote_over,
                    "quote_effect": quote_effect,
                    "total": _money(approval.total),
                    "currency": settings.currency,
                    "requested_by": names.get(approval.requested_by or "", "someone"),
                    "requested_on": approval.created_at.date().isoformat(),
                    "change": change,
                    "over": _money(over) if over is not None else "",
                    "seen": approval_version(s, approval)
                    if approval.kind == "scope"
                    else seen_effect,
                    "can_decide": approval.requested_by != user.id,
                }
            )
    pos: list[dict[str, Any]] = []
    if show_pos:
        for po, unit in s.execute(
            select(PurchaseOrder, Unit)
            .join(Unit, Unit.id == PurchaseOrder.unit_id)
            .where(
                PurchaseOrder.status == "draft",
                Unit.pm_user_id == user.id,  # only the unit's PM can sign
                Unit.stage.in_(["approved", "in_progress"]),
            )
            .order_by(Unit.code, PurchaseOrder.supplier, PurchaseOrder.id)
        ).all():
            pos.append(
                {
                    "id": po.id,
                    "unit_id": unit.id,
                    "unit_code": unit.code,
                    "unit_label": unit.label,
                    "supplier": po.supplier,
                    "total": _money(po.total),
                    "currency": settings.currency,
                }
            )
    return render(
        request,
        "approvals/inbox.html",
        {
            "show_approvals": show_approvals,
            "approvals": approvals,
            "show_pos": show_pos,
            "pos": pos,
        },
    )


@router.post("/approvals/{approval_id}/decide")
def decide(
    request: Request,
    approval_id: str,
    decision: str = Form(max_length=20),
    note: str = Form(default="", max_length=NOTE_MAX),
    seen: str = Form(default="", max_length=64),
    user: User = Depends(require_roles("asset_manager")),
    s: Session = DB,
) -> Response:
    """Approve or send back. ``seen`` is the fingerprint of the scope the page showed: a scope
    that has been edited since, by anyone, is a 409, so nobody signs off figures they never saw.
    """
    if decision not in DECISIONS:
        raise ValueError("decision must be approve or reject")
    approve = DECISIONS[decision]
    approval = s.get(Approval, approval_id)
    if approval is None or approval.kind not in KIND_LABELS:
        raise LookupError("approval not found")
    # Serialise deciders per unit: lock the unit row, then re-read the approval, so a second
    # asset manager (or a double click) waits and then sees "already decided". The scope path
    # also locks it in apply_event; decide_change_request does not.
    s.get(Unit, approval.unit_id, with_for_update=True, populate_existing=True)
    s.refresh(approval)
    if approval.decision != "pending":
        return error_response(request, 409, ALREADY_DECIDED)
    text = clean_text(note) or None
    settings: Settings = request.app.state.settings
    today: date = local_today(settings)
    ref = active_reference(s, settings)
    if approval.kind == "scope":
        # The service decides the unit's newest pending scope approval; make sure that is this one.
        pending = s.scalars(
            select(Approval).where(
                Approval.unit_id == approval.unit_id,
                Approval.kind == "scope",
                Approval.decision == "pending",
            )
        ).all()
        if max(pending, key=lambda a: (a.created_at, a.id)).id != approval.id:
            return error_response(request, 409, ALREADY_DECIDED)
        stale = (
            seen != approval_version(s, approval) if seen else edited_since_requested(s, approval)
        )
        if stale:
            return error_response(request, 409, CHANGED_SINCE_SEEN)
        decide_am_approval(
            s,
            approval.unit_id,
            approver_id=user.id,
            approve=approve,
            note=text,
            today=today,
            settings=settings,
            ref=ref,
        )
    elif approval.kind == "commission":
        try:
            decide_commission(
                s,
                approval.id,
                approver_id=user.id,
                approve=approve,
                note=text,
                today=today,
                seen=_seen_amount(seen),
            )
        except QuoteChanged as exc:
            s.rollback()
            return error_response(request, 409, str(exc))
    else:
        decide_change_request(
            s,
            approval.id,
            approver_id=user.id,
            approve=approve,
            note=text,
            today=today,
            settings=settings,
            ref=ref,
        )
    return RedirectResponse("/approvals", status_code=303)
