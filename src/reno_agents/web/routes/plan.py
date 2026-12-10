"""The plan page: the Planner's tiers side by side, the PM's selection and its submission.

``GET /units/{id}/plan`` shows the proposed lines in High / Medium / Low columns. The unit's PM
can include or drop each line, swap its item for a fallback and type an estimate for lines that
need procurement. ``POST …/_total`` recomputes the total in code (HTMX) and saves those choices
on the proposed lines (``save_scope_draft``), and ``POST …/submit`` calls ``submit_scope``.

Two people on one unit (Review Focus 2): the form carries ``stage_seen`` and ``lines_seen`` (a
digest of the proposed line ids). If either differs when it comes back (the scope was already
submitted, the Planner ran again), the answer is a 409 "this unit changed, reload" and nothing is
written. The service stays authoritative for the rules: only the unit's PM submits, every price is
computed there, and an invalid selection is refused before any write.
"""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import anyio.from_thread
from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.costing import MissingEstimate, MissingLaborRate, MissingPrice, line_cost
from reno_agents.calc.money import to_money
from reno_agents.config import Settings
from reno_agents.db.models import Approval, PurchaseOrder, ScopeLine, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.inventory.schema import InventoryItem
from reno_agents.reference import Reference
from reno_agents.services.access import is_pm
from reno_agents.services.planning import (
    ScopeSelection,
    clean_text,
    lock_unit,
    save_scope_draft,
    submit_scope,
)
from reno_agents.services.reference_admin import active_reference
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, require_roles, unit_for
from reno_agents.web.errors import error_response
from reno_agents.web.forms import parse_money
from reno_agents.web.templating import render

router = APIRouter()

STALE_MESSAGE = "This unit changed since you opened this page. Reload to see the latest plan."
TIERS = (("high", "High"), ("medium", "Medium"), ("low", "Low"))
FLAG_LABELS = {
    "unit_mismatch": "Unit differs from the item or labor rate",
    "labor_rate_missing": "No labor rate",
    "fallback_shortfall": "Fewer than two fallbacks",
    "not_planned_by_agent": "The Planner left this issue out",
    "qty_differs_from_issue": "Quantity differs from the issue",
    "lines_capped": "Extra lines for this issue were dropped",
    "estimate_changed": "Linked item costs more or less than the estimate",
    "item_not_in_inventory": "Item is no longer in the inventory",
    "issue_removed": "Its issue was removed",
}
_ZERO = Decimal("0")


# --- helpers shared with the other task-10 modules ---------------------------------------------


def lines_digest(line_ids: Iterable[str], latest_approval: str = "") -> str:
    """A short fingerprint of the proposed line ids and the newest scope approval's id.

    It changes when the Planner runs again, and when a scope is submitted (and so rejected and
    reopened) since the page was loaded, even though the stage is ``planned`` both times.
    """
    joined = "\n".join([*sorted(line_ids), "|", latest_approval])
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def choices_digest(lines: Iterable[ScopeLine]) -> str:
    """A short fingerprint of the choices stored on the proposed lines.

    It changes when another tab, or another PM, saves a draft, so a page that is behind can't
    write its older choices over theirs.
    """
    rows = sorted(
        "|".join(
            (
                line.id,
                "in" if line.included else "out",
                line.primary_sku or "",
                "" if line.pm_estimate is None else str(to_money(line.pm_estimate)),
            )
        )
        for line in lines
    )
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]


def _already_stored(lines: Iterable[ScopeLine], selection: ScopeSelection) -> bool:
    """Whether the proposed lines already hold exactly what ``selection`` chooses.

    ``selection`` is read against ``lines`` (``selection_from_form``), so it only names a swap
    for a line whose stored item differs.
    """
    for line in lines:
        if line.included != (line.id in selection.included_line_ids) or line.id in selection.swaps:
            return False
        estimate = selection.estimates.get(line.id)
        if line.procurement_needed and line.pm_estimate != (
            None if estimate is None else to_money(estimate)
        ):
            return False
    return True


def form_data(request: Request) -> FormData:
    """The parsed request form (cached by Starlette when the CSRF check already read it)."""

    async def read() -> FormData:
        return await request.form()

    return anyio.from_thread.run(read)


def require_unit_pm(unit: Unit, user: User) -> None:
    """``PermissionError`` unless ``user`` is the unit's PM."""
    if not is_pm(unit, user):
        raise PermissionError("only the unit's PM can do this")


def _text(form: FormData, key: str) -> str:
    value = form.get(key)
    return value if isinstance(value, str) else ""


# --- reading the unit's lines ------------------------------------------------------------------


def scope_lines(s: Session, unit_id: str) -> list[ScopeLine]:
    """The unit's own scope lines (not change requests), oldest first."""
    rows = s.scalars(
        select(ScopeLine).where(
            ScopeLine.unit_id == unit_id, ScopeLine.is_change_request.is_(False)
        )
    )
    return sorted(rows, key=lambda line: (line.created_at, line.id))


def proposed(lines: Iterable[ScopeLine]) -> list[ScopeLine]:
    return [line for line in lines if line.status == "proposed"]


def selection_from_form(form: FormData, lines: Sequence[ScopeLine]) -> ScopeSelection:
    """The PM's choice from the posted form: ``include``, ``swap_<id>`` and ``estimate_<id>``.

    Ids in ``include`` that aren't this unit's lines are passed on and refused by the service.
    Raises ``ValueError`` (lines as 422) for an estimate that isn't a plain amount.
    """
    include = frozenset(v for v in form.getlist("include") if isinstance(v, str))
    swaps: dict[str, str] = {}
    estimates: dict[str, Decimal] = {}
    for line in lines:
        sku = _text(form, f"swap_{line.id}").strip()
        if sku and sku != line.primary_sku:
            swaps[line.id] = sku
        raw = _text(form, f"estimate_{line.id}")
        if line.procurement_needed and raw.strip():
            estimates[line.id] = parse_money(raw, field=f"estimate for {_short(line)}")
    return ScopeSelection(include, swaps, estimates)


def selection_from_rows(lines: Sequence[ScopeLine]) -> ScopeSelection:
    """The selection the stored lines already express (the page's first total)."""
    return ScopeSelection(
        frozenset(line.id for line in lines if line.included),
        {},
        {
            line.id: line.pm_estimate
            for line in lines
            if line.procurement_needed and line.pm_estimate is not None
        },
    )


def _short(line: ScopeLine) -> str:
    return clean_text(f"{line.room or 'Other'}: {line.description}")[:50]


# --- the live total ----------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanTotal:
    total: Decimal
    by_tier: dict[str, Decimal]
    included: int
    missing: int  # included procurement lines with no estimate yet
    needs_asset_manager: bool
    threshold: Decimal
    currency: str
    error: str | None = None
    missing_lines: tuple[tuple[str, str], ...] = ()  # (line id, name) of each, in page order


def price_selection(
    lines: Sequence[ScopeLine],
    selection: ScopeSelection,
    ref: Reference,
    *,
    today: date,
    settings: Settings,
) -> PlanTotal:
    """What ``submit_scope`` would total for ``selection``, using the same ``line_cost``.

    Nothing is stored. Ids that aren't in ``lines`` are ignored. A swap that isn't one of the
    line's options, or an item no longer approved, raises ``ValueError``.
    """
    items: Mapping[str, InventoryItem] = {i.sku: i for i in ref.catalog.active(today)}
    by_tier = {key: _ZERO for key, _ in TIERS}
    total = _ZERO
    included = 0
    unpriced: list[ScopeLine] = []
    for line in lines:
        labor = ref.labor.get(line.task_code) if line.task_code else None
        sku = selection.swaps.get(line.id)
        if sku is not None:  # checked for every line, as submit_scope does, included or not
            options = [line.primary_sku, *line.fallback_skus] if line.primary_sku else []
            if sku not in options or sku not in items:
                raise ValueError(
                    f"{clean_text(sku)[:40]} is not an available item for {_short(line)}"
                )
        if line.id not in selection.included_line_ids:
            continue
        included += 1
        amount = line.total
        if sku is not None:
            amount = line_cost(line.measured_qty, items[sku], labor).total
        elif line.id in selection.estimates:
            amount = line_cost(
                line.measured_qty, None, labor, estimate=selection.estimates[line.id]
            ).total
        elif line.procurement_needed:
            unpriced.append(line)
            amount = line.labor  # a blanked estimate no longer counts, even if one is stored
        total += amount
        if line.tier in by_tier:
            by_tier[line.tier] += amount
    total = to_money(total)
    column = {key: i for i, (key, _) in enumerate(TIERS)}
    unpriced.sort(key=lambda line: column.get(line.tier, len(column)))  # stable: oldest first
    missing = len(unpriced)
    return PlanTotal(
        total=total,
        by_tier={k: to_money(v) for k, v in by_tier.items()},
        included=included,
        missing=missing,
        needs_asset_manager=total > settings.approval_threshold,
        threshold=settings.approval_threshold,
        currency=settings.currency,
        missing_lines=tuple((line.id, _short(line)) for line in unpriced),
        error=(
            "Include at least one line."
            if included == 0
            else "The scope total must be greater than 0."
            if total <= 0 and not missing
            else None
        ),
    )


def _total_error(message: str, settings: Settings) -> PlanTotal:
    return PlanTotal(_ZERO, {k: _ZERO for k, _ in TIERS}, 0, 0, False,
                     settings.approval_threshold, settings.currency, message)  # fmt: skip


# --- the page ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionView:
    sku: str
    label: str
    selected: bool
    disabled: bool


@dataclass(frozen=True)
class LineView:
    id: str
    room: str
    description: str
    tier: str
    quantity: str
    included: bool
    procurement_needed: bool
    procurement_note: str
    estimate: str
    options: list[OptionView]
    item: str  # the primary item, for the read-only view
    materials: str
    labor: str
    total: str
    flags: list[str] = field(default_factory=list)


def _money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _qty(line: ScopeLine) -> str:
    qty = format(line.measured_qty.normalize(), "f")
    return f"{qty} {line.qty_unit}".replace("_", " ")


def _item_label(sku: str, items: Mapping[str, InventoryItem]) -> str:
    item = items.get(sku)
    if item is None:
        return f"{sku} (no longer approved)"
    days = f"{item.lead_time_days} day" + ("" if item.lead_time_days == 1 else "s")
    return (
        f"{sku} · {item.grade.value} · {days} lead · "
        f"{_money(item.unit_cost)} per {item.unit} · {item.item_name}"
    )


def line_view(line: ScopeLine, items: Mapping[str, InventoryItem], *, editable: bool) -> LineView:
    skus = [line.primary_sku, *line.fallback_skus] if line.primary_sku else []
    options = [
        OptionView(sku, _item_label(sku, items), sku == line.primary_sku, sku not in items)
        for sku in skus
    ]
    return LineView(
        id=line.id,
        room=line.room or "Other",
        description=line.description,
        tier=line.tier,
        quantity=_qty(line),
        included=line.included,
        procurement_needed=line.procurement_needed,
        procurement_note=line.procurement_note or "",
        estimate=_money(line.pm_estimate).replace(",", "") if line.pm_estimate is not None else "",
        options=options if editable else [],
        item=_item_label(line.primary_sku, items) if line.primary_sku else "",
        materials=_money(line.materials),
        labor=_money(line.labor),
        total=_money(line.total),
        flags=[FLAG_LABELS.get(f, clean_text(str(f))) for f in line.flags],
    )


def _approval_note(s: Session, unit_id: str) -> Approval | None:
    rows = s.scalars(select(Approval).where(Approval.unit_id == unit_id, Approval.kind == "scope"))
    return max(rows, key=lambda a: (a.created_at, a.id), default=None)


@router.get("/units/{unit_id}/plan")
def plan_page(
    request: Request,
    unit_id: str,
    user: User = Depends(require_roles("pm", "asset_manager", "admin")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    settings: Settings = request.app.state.settings
    ref = active_reference(s, settings)
    today = local_today(settings)
    items = {i.sku: i for i in ref.catalog.active(today)}
    lines = scope_lines(s, unit.id)
    stage = Stage(unit.stage)
    editable = stage is Stage.PLANNED and is_pm(unit, user)
    editable_lines = proposed(lines)

    total = price_selection(lines, selection_from_rows(lines), ref, today=today, settings=settings)
    columns = []
    for key, label in TIERS:
        in_tier = [line_view(ln, items, editable=editable) for ln in lines if ln.tier == key]
        columns.append(
            {
                "key": key,
                "label": label,
                "lines": in_tier,
                "included": sum(1 for v in in_tier if v.included),
                "subtotal": _money(total.by_tier[key]),
            }
        )
    approval = _approval_note(s, unit.id)
    pos = (
        s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)).all()
        if stage in (Stage.APPROVED, Stage.IN_PROGRESS, Stage.COMPLETE, Stage.QA_REVIEW)
        else []
    )
    context: dict[str, Any] = {
        "unit": {"id": unit.id, "code": unit.code, "label": unit.label, "stage": unit.stage},
        "stage": stage.value,
        "has_lines": bool(lines),
        "columns": columns,
        "editable": editable,
        "stage_seen": unit.stage,
        "lines_seen": lines_digest(
            (line.id for line in editable_lines), approval.id if approval else ""
        ),
        "choices_seen": choices_digest(editable_lines),
        "total": total,
        "total_text": _money(total.total),
        "saved": False,
        "approval": _approval_view(approval),
        "pos": [
            {"id": po.id, "supplier": po.supplier, "status": po.status, "total": _money(po.total)}
            for po in sorted(pos, key=lambda p: (p.supplier, p.id))
        ],
        "is_asset_manager": has_role(user, "asset_manager"),
        "tier_labels": dict(TIERS),
        "tier_totals": {k: _money(v) for k, v in total.by_tier.items()},
    }
    return render(request, "plan/plan.html", context)


def _approval_view(approval: Approval | None) -> dict[str, Any] | None:
    if approval is None:
        return None
    return {
        "decision": approval.decision,
        "note": approval.note or "",
        "total": _money(approval.total),
        "decided": approval.decided_at.date().isoformat() if approval.decided_at else "",
    }


# --- the live total and the submission ---------------------------------------------------------


@router.post("/units/{unit_id}/plan/_total")
def plan_total(
    request: Request,
    unit_id: str,
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    """The total of the form as it stands now, priced in code (an HTMX fragment).

    A form that carries ``stage_seen``, ``lines_seen`` and ``choices_seen`` (the plan page's
    does) also saves the PM's choices, so they survive leaving the page. Nothing is saved when
    the plan or the saved choices changed since the page last saw them (409), or when the form
    doesn't validate (the fragment says why). A save hands the page the next ``choices_seen``.
    Without those three fields this only prices.
    """
    unit = unit_for(unit_id, user, s)
    form = form_data(request)
    saving = all(name in form for name in ("stage_seen", "lines_seen", "choices_seen"))
    if saving:
        require_unit_pm(unit, user)
        unit = lock_unit(s, unit.id)  # nothing may change between the check and the write
    lines = proposed(scope_lines(s, unit.id))
    if saving and (
        _changed_since(s, unit, lines, _text(form, "stage_seen"), _text(form, "lines_seen"))
        or _text(form, "choices_seen") != choices_digest(lines)
    ):
        return error_response(request, 409, STALE_MESSAGE)
    settings: Settings = request.app.state.settings
    ref = active_reference(s, settings)
    today = local_today(settings)
    saved = False
    try:
        selection = selection_from_form(form, lines)
        if saving:
            _refuse_unknown_lines(selection, lines)
        total = price_selection(lines, selection, ref, today=today, settings=settings)
        if saving:
            save_scope_draft(s, unit.id, selection, actor_id=user.id, ref=ref, today=today)
            saved = True
    except (ValueError, MissingEstimate, MissingPrice, MissingLaborRate) as exc:
        total = _total_error(str(exc), settings)
    return render(
        request,
        "plan/_total.html",
        {"total": total, "total_text": _money(total.total), "tier_labels": dict(TIERS),
         "tier_totals": {k: _money(v) for k, v in total.by_tier.items()}, "saved": saved,
         "choices_seen": choices_digest(lines) if saved else ""},
    )  # fmt: skip


def _changed_since(
    s: Session, unit: Unit, lines: Sequence[ScopeLine], stage_seen: str, lines_seen: str
) -> bool:
    """The unit moved stage, or its plan was replaced or sent back, since the form was loaded."""
    latest = _approval_note(s, unit.id)
    digest = lines_digest((line.id for line in lines), latest.id if latest else "")
    return stage_seen != unit.stage or lines_seen != digest


def _refuse_unknown_lines(selection: ScopeSelection, lines: Sequence[ScopeLine]) -> None:
    unknown = selection.included_line_ids - {line.id for line in lines}
    if unknown:  # not this unit's proposed lines; don't echo what was typed
        raise ValueError(f"{len(unknown)} selected line(s) are not part of this plan")


@router.post("/units/{unit_id}/plan/submit")
def plan_submit(
    request: Request,
    unit_id: str,
    stage_seen: str = Form(max_length=40),
    lines_seen: str = Form(max_length=64),
    choices_seen: str = Form(max_length=64),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    """Submit the form's selection as the unit's scope.

    409, with nothing written, when the plan changed since the page was loaded, or when the
    saved choices did and the form doesn't match them: a page that is behind can't submit over
    newer choices. A form that matches them goes through (its own save may not have answered).
    """
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    unit = lock_unit(s, unit.id)  # nothing may change between the checks and the write
    lines = proposed(scope_lines(s, unit.id))
    if _changed_since(s, unit, lines, stage_seen, lines_seen):
        return error_response(request, 409, STALE_MESSAGE)
    settings: Settings = request.app.state.settings
    selection = selection_from_form(form_data(request), lines)
    _refuse_unknown_lines(selection, lines)
    if choices_seen != choices_digest(lines) and not _already_stored(lines, selection):
        return error_response(request, 409, STALE_MESSAGE)
    missing = [
        line
        for line in lines
        if line.id in selection.included_line_ids
        and line.procurement_needed
        and line.id not in selection.estimates
    ]
    if missing:  # the service refuses this too, but by line id; say which line, plainly
        more = f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""
        raise MissingEstimate(f"Add a materials estimate for {_short(missing[0])}{more}")
    submit_scope(
        s,
        unit.id,
        selection,
        actor_id=user.id,
        settings=settings,
        ref=active_reference(s, settings),
        today=local_today(settings),
    )
    return RedirectResponse(f"/units/{unit.id}/plan", status_code=303)
