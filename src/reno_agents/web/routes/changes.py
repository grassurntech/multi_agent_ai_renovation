"""Change requests: the unit's PM asks for more scope while the unit is in progress.

``GET /units/{id}/changes/new`` is the form and ``POST /units/{id}/changes`` calls
``submit_change_request``. The form has the plan's pickers (substitution group, labor task) plus a
room and an optional issue. A small change is applied at once; a large one waits in the asset
manager's inbox (Task 10), which is where it is decided: there is no decision route here.

The route checks every field and shows the form again with the problems next to the fields
(422). A change with no issue needs a room, so ``mark_work_complete`` later asks for after photos
there. The service stays authoritative for pricing, the threshold and the schedule.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from reno_agents.calc.costing import MissingEstimate, MissingLaborRate, MissingPrice
from reno_agents.config import Settings
from reno_agents.db.models import Issue, Unit, User
from reno_agents.domain.enums import Stage, Tier
from reno_agents.media.intake import ROOMS
from reno_agents.reference import Reference
from reno_agents.services.coordination import ChangeLine, submit_change_request
from reno_agents.services.planning import norm_unit
from reno_agents.services.reference_admin import active_reference
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, require_roles, unit_for
from reno_agents.web.forms import parse_amount, parse_money
from reno_agents.web.routes.plan import require_unit_pm
from reno_agents.web.routes.tracking import done, lock_unit, problem
from reno_agents.web.templating import render
from reno_agents.web.unit_view import label

router = APIRouter()

DESCRIPTION_MAX = 300
CLIP = 400  # how much of an over-long description is shown back
NOT_IN_PROGRESS = (
    "Change requests are only for a unit in progress, and this one isn't. Reload to see where "
    "it stands."
)


@dataclass
class Values:
    """What was typed, to show again with the errors."""

    issue_id: str = ""
    room: str = ""
    description: str = ""
    group: str = ""
    task_code: str = ""
    qty: str = ""
    qty_unit: str = ""
    tier: str = "medium"
    estimate: str = ""
    supply: str = "install"
    si_price: str = ""
    labor_rate: str = ""
    errors: dict[str, str] = field(default_factory=dict)
    general: str = ""


def _units_of_measure(ref: Reference) -> list[str]:
    units = {norm_unit(i.coverage_unit) for i in ref.catalog.active(date.min)}
    units |= {norm_unit(rate.unit) for rate in ref.labor.values()}
    units |= {"each", "sq_ft", "linear_ft", "hours"}
    return sorted(u for u in units if u)


def _form_context(s: Session, unit: Unit, settings: Settings, values: Values) -> dict[str, Any]:
    ref = active_reference(s, settings)
    today = local_today(settings)
    issues = s.scalars(
        select(Issue).where(Issue.unit_id == unit.id, Issue.removed.is_(False))
    ).all()
    issues_sorted = sorted(issues, key=lambda i: (i.room, i.created_at, i.id))
    return {
        "unit": {"id": unit.id, "code": unit.code, "label": unit.label},
        "values": values,
        "issues": [(i.id, f"{i.room}: {i.description[:100]}") for i in issues_sorted],
        "rooms": ROOMS,
        "groups": sorted(ref.catalog.groups(today)),
        "tasks": sorted(
            ((code, f"{code} · {rate.task_name}") for code, rate in ref.labor.items()),
        ),
        "units_of_measure": _units_of_measure(ref),
        "tiers": [(t.value, t.value.capitalize()) for t in (Tier.HIGH, Tier.MEDIUM, Tier.LOW)],
        "currency": settings.currency,
        "label": label,
    }


def _check(
    values: Values,
    ref: Reference,
    issue_ids: set[str],
    today_groups: dict[str, str],
    full_description: str,
) -> ChangeLine | None:
    """The line the form describes, or ``None`` with ``values.errors`` filled in."""
    errors = values.errors
    issue_id = values.issue_id.strip()
    if issue_id and issue_id not in issue_ids:
        errors["issue_id"] = "Choose an issue from the list, or none."
    room = values.room.strip()
    if not issue_id and room not in ROOMS:
        errors["room"] = "Choose a room. It is required when no issue is selected."
    description = " ".join(full_description.split())
    if not description:
        errors["description"] = "Describe the extra work."
    elif len(description) > DESCRIPTION_MAX:
        errors["description"] = f"Keep it to {DESCRIPTION_MAX} characters or fewer."
    if values.supply not in ("install", "supply_install"):
        errors["supply"] = "Choose how it's bought."
    supply_install = values.supply == "supply_install"
    group = "" if supply_install else values.group.strip()
    canonical_group = today_groups.get(group.casefold()) if group else None
    if group and canonical_group is None:
        errors["group"] = "Choose a group from the list, or none."
    task_code = values.task_code.strip()
    if task_code and task_code not in ref.labor:
        errors["task_code"] = "Choose a labor task from the list, or none."
    qty: Decimal | None = None
    try:
        qty = parse_money(values.qty, field="quantity")
        if qty <= 0:
            raise ValueError("quantity must be more than 0")
    except ValueError as exc:
        errors["qty"] = str(exc)
    qty_unit = norm_unit(values.qty_unit)
    if qty_unit not in _units_of_measure(ref):
        errors["qty_unit"] = "Choose a unit from the list."
    if values.tier not in {t.value for t in Tier}:
        errors["tier"] = "Choose High, Medium or Low."
    si_price: Decimal | None = None
    labor_rate: Decimal | None = None
    if supply_install:
        try:
            si_price = parse_amount(values.si_price)
            if si_price is None:
                errors["si_price"] = "Enter the supply and install price."
        except ValueError as exc:
            errors["si_price"] = str(exc)
    else:
        try:
            labor_rate = parse_amount(values.labor_rate, places=6)
            if labor_rate is None and not task_code:
                errors["labor_rate"] = "Enter a labor rate (0 is fine) or choose a labor task."
        except ValueError as exc:
            errors["labor_rate"] = str(exc)
    estimate: Decimal | None = None
    if supply_install:
        pass  # one price covers the materials
    elif values.estimate.strip():
        try:
            estimate = parse_money(values.estimate, field="estimate")
        except ValueError as exc:
            errors["estimate"] = str(exc)
        else:
            if canonical_group is not None:
                errors["estimate"] = "Leave the estimate blank: the price comes from the item."
    elif canonical_group is None and "group" not in errors:
        errors["estimate"] = "With no approved item, give a materials estimate."
    if errors or qty is None:
        return None
    return ChangeLine(
        issue_id=issue_id or None,
        description=description,
        substitution_group=canonical_group,
        task_code=task_code or None,
        measured_qty=qty,
        qty_unit=qty_unit,
        tier=Tier(values.tier),
        estimate=estimate,
        room=room if not issue_id else None,
        supply_install=supply_install,
        si_price=si_price,
        labor_rate=labor_rate,
    )


def _guard(request: Request, unit: Unit) -> Response | None:
    if unit.stage != Stage.IN_PROGRESS.value:
        return problem(request, 409, NOT_IN_PROGRESS, unit=unit)
    return None


@router.get("/units/{unit_id}/changes/new")
def new_change(
    request: Request,
    unit_id: str,
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    if (stale := _guard(request, unit)) is not None:
        return stale
    settings: Settings = request.app.state.settings
    return render(request, "changes/new.html", _form_context(s, unit, settings, Values()))


@router.post("/units/{unit_id}/changes")
def create_change(
    request: Request,
    unit_id: str,
    issue_id: str = Form(default="", max_length=64),
    room: str = Form(default="", max_length=60),
    description: str = Form(default=""),
    group: str = Form(default="", max_length=80),
    task_code: str = Form(default="", max_length=80),
    qty: str = Form(default="", max_length=30),
    qty_unit: str = Form(default="", max_length=30),
    tier: str = Form(default="", max_length=10),
    estimate: str = Form(default="", max_length=30),
    supply: str = Form(default="install", max_length=20),
    si_price: str = Form(default="", max_length=30),
    labor_rate: str = Form(default="", max_length=30),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    if (stale := _guard(request, unit)) is not None:
        return stale
    settings: Settings = request.app.state.settings
    ref = active_reference(s, settings)
    today = local_today(settings)
    values = Values(
        issue_id, room, description, group, task_code, qty, qty_unit, tier, estimate,
        supply, si_price, labor_rate,
    )  # fmt: skip
    issue_ids = set(
        s.scalars(select(Issue.id).where(Issue.unit_id == unit.id, Issue.removed.is_(False)))
    )
    groups = {name.casefold(): name for name in ref.catalog.groups(today)}
    full_description = description
    values.description = description[:CLIP]  # shown back if the form has errors; checked in full
    lock_unit(s, unit)  # two tabs submitting at once: one waits, then sees the pending request
    line = _check(values, ref, issue_ids, groups, full_description)
    if line is not None:
        try:
            approval = submit_change_request(
                s, unit.id, [line], actor_id=user.id, settings=settings, ref=ref, today=today
            )
        except (ValueError, MissingEstimate, MissingPrice, MissingLaborRate) as exc:
            if isinstance(exc, UnicodeError):
                raise
            s.rollback()
            values.general = str(exc)
        else:
            notice = "change_pending" if approval.decision == "pending" else "change_auto"
            return done(unit.id, notice)
    context = _form_context(s, unit, settings, values)
    return render(request, "changes/new.html", context, status_code=422)
