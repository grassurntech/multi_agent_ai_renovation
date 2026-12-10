"""The plan page: the Planner's tiers side by side, the PM's selection and its submission.

``GET /units/{id}/plan`` shows the proposed lines in High / Medium / Low columns. The unit's PM
includes or drops each line; every other field is edited in the line's panel (``plan_edit``).
``POST …/_total`` recomputes the total in code (HTMX) and saves the checkboxes on the proposed
lines (``save_scope_draft``), and ``POST …/submit`` calls ``submit_scope``.

Two people on one unit (Review Focus 2): the form carries ``stage_seen``, ``lines_seen`` (a
digest of the proposed line ids) and ``choices_seen`` (a digest of what is stored on them). If
the plan or the stored lines differ when it comes back (the scope was already submitted, the
Planner ran again, someone edited a line), the answer is a 409 "this unit changed, reload" and
nothing is written. The service stays authoritative for the rules: only the unit's PM submits,
every price is computed there, and an invalid selection is refused before any write.
"""

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import anyio.from_thread
from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.costing import (
    MissingEstimate,
    MissingLaborRate,
    MissingPrice,
    approval_limit,
    line_cost_at_rate,
    over_budget,
)
from reno_agents.calc.money import to_money
from reno_agents.config import Settings
from reno_agents.db.models import Approval, PurchaseOrder, ScopeLine, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.reference import Reference
from reno_agents.services.access import is_pm
from reno_agents.services.planning import (
    ScopeSelection,
    clean_text,
    effective_labor_rate,
    lock_unit,
    missing_pricing,
    save_scope_draft,
    snapshot,
    stored_cost,
    submit_scope,
)
from reno_agents.services.reference_admin import active_reference
from reno_agents.services.scope_edit import editing_as, line_version
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, require_roles, unit_for
from reno_agents.web.errors import error_response
from reno_agents.web.plan_cards import (
    TIERS,
    FailedEdit,
    budget_form,
    items_today,
    line_view,
    money,
    panel_choices,
    panel_view,
    short_name,
)
from reno_agents.web.plan_view import (
    COOKIE,
    COOKIE_MAX_AGE,
    BudgetBar,
    LineGroup,
    ViewChoice,
    budget_bar,
    column_groups,
    cookie_value,
    group_lines,
    group_sums,
    parse_view,
)
from reno_agents.web.templating import render

router = APIRouter()

STALE_MESSAGE = "This unit changed since you opened this page. Reload to see the latest plan."
_ZERO = Decimal("0")
_NEEDS = {
    "si_price": "supply and install price",
    "estimate": "materials estimate",
    "labor_rate": "labor rate",
}


# --- helpers shared with the other task-10 modules ---------------------------------------------


def lines_digest(line_ids: Iterable[str], latest_approval: str = "") -> str:
    """A short fingerprint of the proposed line ids and the newest scope approval's id.

    It changes when the Planner runs again, and when a scope is submitted (and so rejected and
    reopened) since the page was loaded, even though the stage is ``planned`` both times.
    """
    joined = "\n".join([*sorted(line_ids), "|", latest_approval])
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def choices_digest(lines: Iterable[ScopeLine]) -> str:
    """A fingerprint of what is stored on the proposed lines, as ``<terms>.<choices>``.

    ``terms`` is everything about the lines but whether they're included (a panel edit changes
    it); ``choices`` is which are included (the page's own checkboxes). Either changes when
    another tab, or another person, saves, so a page that is behind can't write over theirs.
    """
    rows = sorted(lines, key=lambda line: line.id)
    choices = "\n".join(f"{line.id}|{'in' if line.included else 'out'}" for line in rows)
    return f"{_terms_digest(rows)}.{_digest(choices)}"


def _terms_digest(lines: Sequence[ScopeLine]) -> str:
    terms = []
    for line in sorted(lines, key=lambda line: line.id):
        fields = snapshot(line)
        del fields["included"]
        terms.append(f"{line.id}|{json.dumps(fields, sort_keys=True)}")
    return _digest("\n".join(terms))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _already_stored(
    lines: Sequence[ScopeLine], selection: ScopeSelection, choices_seen: str
) -> bool:
    """Whether the page that is behind is behind only on its own checkboxes: it saw the lines
    as they are, and what it submits is what is stored (its own save may not have answered)."""
    if choices_seen.split(".")[0] != _terms_digest(lines):
        return False
    return all(line.included == (line.id in selection.included_line_ids) for line in lines)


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
    """The PM's choice from the posted form: which lines are included (``include``).

    Everything else about a line is edited in its panel, so the estimates are the stored ones.
    Ids in ``include`` that aren't this unit's lines are passed on and refused by the service.
    """
    include = frozenset(v for v in form.getlist("include") if isinstance(v, str))
    return ScopeSelection(include, {}, selection_from_rows(lines).estimates)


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


# --- the live total ----------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanTotal:
    total: Decimal
    by_tier: dict[str, Decimal]
    included: int
    missing: int  # included lines that still need a price, estimate or labor rate
    needs_asset_manager: bool
    threshold: Decimal
    currency: str
    error: str | None = None
    # (line id, name, what it needs) of each, in page order
    missing_lines: tuple[tuple[str, str, str], ...] = ()


def price_selection(
    lines: Sequence[ScopeLine],
    selection: ScopeSelection,
    ref: Reference,
    *,
    today: date,
    settings: Settings,
    budget: Decimal | None = None,
    draft: bool = True,
) -> PlanTotal:
    """What ``submit_scope`` would total for ``selection``, priced the same way.

    Once the scope has been submitted (``draft`` False) the stored figures are shown as they
    are: they are what is waiting for, or got, approval.

    The asset manager is needed over the company limit, or the unit's ``budget`` if lower.

    Nothing is stored. Ids that aren't in ``lines`` are ignored. A swap that isn't one of the
    line's options, or an item no longer approved, raises ``ValueError``.
    """
    items = items_today(ref, today)
    by_tier = {key: _ZERO for key, _ in TIERS}
    total = _ZERO
    included = 0
    unpriced: list[tuple[ScopeLine, list[str]]] = []
    for line in lines:
        sku = selection.swaps.get(line.id)
        if sku is not None:  # checked for every line, as submit_scope does, included or not
            options = [line.primary_sku, *line.fallback_skus] if line.primary_sku else []
            if sku not in options or sku not in items:
                raise ValueError(
                    f"{clean_text(sku)[:40]} is not an available item for {short_name(line)}"
                )
        if line.id not in selection.included_line_ids:
            continue
        included += 1
        stored = stored_cost(line, ref) if draft else line
        amount = stored.total
        needs = missing_pricing(line, ref)
        rate = effective_labor_rate(line, ref)
        if sku is not None:
            amount = line_cost_at_rate(line.measured_qty, items[sku], rate).total
        elif line.procurement_needed and line.id in selection.estimates:
            estimate = selection.estimates[line.id]
            amount = line_cost_at_rate(line.measured_qty, None, rate, estimate=estimate).total
            needs = [name for name in needs if name != "estimate"]
        elif line.procurement_needed and not line.supply_install:
            if "estimate" not in needs:
                needs = ["estimate", *needs]
            amount = stored.labor  # a blanked estimate no longer counts, even if one is stored
        if needs and line.status == "proposed":  # an approved scope is not re-judged
            unpriced.append((line, needs))
        total += amount
        if line.tier in by_tier:
            by_tier[line.tier] += amount
    total = to_money(total)
    column = {key: i for i, (key, _) in enumerate(TIERS)}
    unpriced.sort(key=lambda found: column.get(found[0].tier, len(column)))  # stable
    missing = len(unpriced)
    limit = approval_limit(settings.approval_threshold, budget)
    return PlanTotal(
        total=total,
        by_tier={k: to_money(v) for k, v in by_tier.items()},
        included=included,
        missing=missing,
        needs_asset_manager=total > limit,
        threshold=limit,
        currency=settings.currency,
        missing_lines=tuple(
            (line.id, short_name(line), ", ".join(_NEEDS[name] for name in needs))
            for line, needs in unpriced
        ),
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
    response = render_plan(request, s, unit_for(unit_id, user, s), user)
    if any(name in request.query_params for name in ("view", "group", "sort")):
        response.set_cookie(
            COOKIE,
            cookie_value(_layout(request)),
            max_age=COOKIE_MAX_AGE,
            path="/units",
            samesite="lax",
            httponly=True,
        )
    return response


def _layout(request: Request) -> ViewChoice:
    """How to show the plan: as the address says, else as this browser last chose."""
    return parse_view(request.query_params, request.cookies.get(COOKIE))


def render_plan(
    request: Request,
    s: Session,
    unit: Unit,
    user: User,
    *,
    failed: FailedEdit | None = None,
    refused: tuple[str, str] | None = None,
    status_code: int = 200,
) -> Response:
    """The whole plan page. ``failed`` reopens the panel whose save was refused; ``refused``
    is a budget that was (what was typed, why not)."""
    context = plan_context(request, s, unit, user, failed=failed)
    if refused is not None or context["panels"] or context["add_panel"] is not None:
        context["budget_form"] = budget_form(unit, "plan", refused)
    return render(request, "plan/plan.html", context, status_code=status_code)


def plan_context(
    request: Request, s: Session, unit: Unit, user: User, *, failed: FailedEdit | None = None
) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    ref = active_reference(s, settings)
    today = local_today(settings)
    items = items_today(ref, today)
    lines = scope_lines(s, unit.id)
    stage = Stage(unit.stage)
    editable = stage is Stage.PLANNED and is_pm(unit, user)
    editable_lines = proposed(lines)
    # As whom this person may edit lines now; the routes and the service check it again.
    role = editing_as(s, unit, user.id)

    total = price_selection(
        lines,
        selection_from_rows(lines),
        ref,
        today=today,
        settings=settings,
        budget=unit.budget,
        draft=stage is Stage.PLANNED,
    )
    columns = []
    layout = _layout(request)
    views = {line.id: line_view(line, items, ref, draft=stage is Stage.PLANNED) for line in lines}
    for key, label in TIERS:
        in_tier = [views[ln.id] for ln in lines if ln.tier == key]
        summary = _column_summary(key, total, [v.included for v in in_tier])
        columns.append({**summary, "label": label, "groups": column_groups(in_tier, layout)})
    panels = {}
    add_panel = choices = None
    if role is not None:
        for line in editable_lines:
            panels[line.id] = panel_view(
                s, line, items=items, ref=ref, settings=settings, role=role, failed=failed
            )
        add_panel = panel_view(
            s, None, items=items, ref=ref, settings=settings, role=role, failed=failed
        )
        choices = panel_choices(s, unit.id, items, ref)
    approval = _approval_note(s, unit.id)
    pos = (
        s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit.id)).all()
        if stage in (Stage.APPROVED, Stage.IN_PROGRESS, Stage.COMPLETE, Stage.QA_REVIEW)
        else []
    )
    return {
        "unit": {"id": unit.id, "code": unit.code, "label": unit.label, "stage": unit.stage},
        "stage": stage.value,
        "has_lines": bool(lines),
        "columns": columns,
        "layout": layout,
        "groups": group_lines(list(views.values()), layout) if layout.view == "list" else [],
        "group_sums": [],
        "in_place": layout.view == "tiers" and layout.group == "tier",
        "line_views": views,
        "editable": editable,
        "panels": panels,
        "add_panel": add_panel,
        "choices": choices,
        "currency": settings.currency,
        "budget_form": None,  # render_plan sets it for whoever may change the budget
        "stage_seen": unit.stage,
        "lines_seen": lines_digest(
            (line.id for line in editable_lines), approval.id if approval else ""
        ),
        "choices_seen": choices_digest(editable_lines),
        "total": total,
        "total_text": money(total.total),
        "saved": False,
        "approval": _approval_view(approval),
        "pos": [
            {"id": po.id, "supplier": po.supplier, "status": po.status, "total": money(po.total)}
            for po in sorted(pos, key=lambda p: (p.supplier, p.id))
        ],
        "is_asset_manager": has_role(user, "asset_manager"),
        "tier_labels": dict(TIERS),
        "tier_totals": {k: money(v) for k, v in total.by_tier.items()},
        "bar": _bar(total, unit, settings),
    }


def _bar(total: PlanTotal, unit: Unit, settings: Settings) -> BudgetBar:
    return budget_bar(total.by_tier, unit.budget, settings.approval_threshold, settings.currency)


def _column_summary(key: str, total: PlanTotal, included: Sequence[bool]) -> dict[str, Any]:
    """What a tier column says under its title: how many of its lines are in, and their cost."""
    return {
        "key": key,
        "included": sum(included),
        "count": len(included),
        "subtotal": money(total.by_tier[key]),
    }


def _approval_view(approval: Approval | None) -> dict[str, Any] | None:
    if approval is None:
        return None
    over = over_budget(approval.total, approval.budget)
    return {
        "decision": approval.decision,
        "note": approval.note or "",
        "total": money(approval.total),
        "over": money(over) if over is not None else "",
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
    the plan or the stored lines changed since the page last saw them (409), or when the form
    doesn't validate (the fragment says why). A save hands the page the next ``choices_seen``,
    and the next ``line_seen`` for the panel of each line it changed. Without those three fields
    this only prices.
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
    versions: list[tuple[str, str, bool]] = []  # (line id, its new version, deletable)
    columns: list[dict[str, Any]] = []  # the tier columns' summaries, once saved
    sums: list[tuple[str, LineGroup]] = []  # the group headings' summaries, once saved
    shown = parse_view({"view": _text(form, "view"), "group": _text(form, "group")}, None)
    try:
        selection = selection_from_form(form, lines)
        if saving:
            _refuse_unknown_lines(selection, lines)
        total = price_selection(
            lines, selection, ref, today=today, settings=settings, budget=unit.budget
        )
        if saving:
            before = {line.id: line_version(line) for line in lines}
            save_scope_draft(s, unit.id, selection, actor_id=user.id, ref=ref, today=today)
            saved = True
            versions = [
                (line.id, line_version(line), line.source == "manual")
                for line in lines
                if line_version(line) != before[line.id]
            ]
            if shown.view == "tiers":
                columns = [
                    _column_summary(key, total, [ln.included for ln in lines if ln.tier == key])
                    for key, _ in TIERS
                ]
            items = items_today(ref, today)
            sums = group_sums([line_view(ln, items, ref, draft=True) for ln in lines], shown)
    except (ValueError, MissingEstimate, MissingPrice, MissingLaborRate) as exc:
        total = _total_error(str(exc), settings)
    return render(
        request,
        "plan/_total.html",
        {"total": total, "total_text": money(total.total), "tier_labels": dict(TIERS),
         "tier_totals": {k: money(v) for k, v in total.by_tier.items()}, "saved": saved,
         "choices_seen": choices_digest(lines) if saved else "", "versions": versions,
         "columns": columns, "group_sums": sums,
         "bar": _bar(total, unit, settings) if saved else None},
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

    409, with nothing written, when the plan or a line changed since the page was loaded: a page
    that is behind can't submit over newer values. A page that is behind only on its own
    checkboxes, and matches what is stored, goes through (its save may not have answered).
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
    if choices_seen != choices_digest(lines) and not _already_stored(
        lines, selection, choices_seen
    ):
        return error_response(request, 409, STALE_MESSAGE)
    ref = active_reference(s, settings)
    _require_priced(lines, selection, ref)
    submit_scope(
        s,
        unit.id,
        selection,
        actor_id=user.id,
        settings=settings,
        ref=ref,
        today=local_today(settings),
    )
    return RedirectResponse(f"/units/{unit.id}/plan", status_code=303)


def _require_priced(lines: Sequence[ScopeLine], selection: ScopeSelection, ref: Reference) -> None:
    """The service refuses an unpriced line too; this says which one, plainly, and how many."""
    for name, error, text in (
        ("estimate", MissingEstimate, "Add a materials estimate for"),
        ("si_price", MissingPrice, "Add the supply and install price for"),
        ("labor_rate", MissingLaborRate, "Add a labor rate (0 is fine) for"),
    ):
        missing = [
            line
            for line in lines
            if line.id in selection.included_line_ids and name in missing_pricing(line, ref)
        ]
        if missing:
            more = f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""
            raise error(f"{text} {short_name(missing[0])}{more}")
