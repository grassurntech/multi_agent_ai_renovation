"""Issue review: edit, remove and add issues, and ask for an assessor or planner run.

The assessor and planner call a model, so a request never runs them: ``assess`` and ``plan`` only
enqueue a job (``assess_unit`` / ``plan_unit``) for ``reno-worker``, and the page polls its status.
The Phase 2 services own the rules (editable stages, validation, who edited); a refusal is raised
by them and mapped by ``web/errors.py`` (an edit outside ``assessed``/``planned`` is 409).
"""

import hashlib
import re
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.db.base import utcnow
from reno_agents.db.models import Issue, IssueEvidence, Job, Media, Unit, User
from reno_agents.domain.enums import Event, RemovalReason, Severity, Stage
from reno_agents.domain.lifecycle import GuardFailed, transition
from reno_agents.jobs.queue import UNFINISHED, enqueue
from reno_agents.media.intake import ROOMS
from reno_agents.services.activity import log_activity
from reno_agents.services.assessment import (
    CATEGORIES,
    EDITABLE_STAGES,
    QUANTITY_UNITS,
    IssueEditBlocked,
    add_issue,
    check_run_size,
    edit_issue,
    remove_issue,
)
from reno_agents.web.deps import DB, owned, require_roles, return_path, unit_for
from reno_agents.web.routes.jobs import status_partial
from reno_agents.web.templating import is_htmx, render

router = APIRouter()

REVIEWERS = ("field_inspector", "pm")
QTY_RE = re.compile(r"\d{1,7}(\.\d{1,2})?")
_SEVERITY_ORDER = {sev.value: rank for rank, sev in enumerate(reversed(list(Severity)))}
ISSUE_LIMIT = 500


def _parse_quantity(raw: str) -> Decimal | None:
    text = raw.strip()
    if not text:
        return None
    if not QTY_RE.fullmatch(text):
        raise ValueError("The confirmed quantity must be a number such as 12 or 12.5.")
    return Decimal(text)


def _parse_severity(raw: str) -> Severity | None:
    if not raw:
        return None
    try:
        return Severity(raw)
    except ValueError:
        raise ValueError("Pick a severity from the list.") from None


def edit_token(issue: Issue) -> str:
    """A short fingerprint of the fields the edit form changes. The form carries it back
    (``seen``), so an edit made from a stale tab is refused instead of overwriting a newer one."""
    parts = [
        issue.description,
        issue.severity,
        issue.room,
        # stored with 6 places, shown with 2: compare the same value either way
        "" if issue.confirmed_quantity is None else f"{issue.confirmed_quantity:.2f}",
        issue.quantity_unit or "",
    ]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def _blocked(exc: IssueEditBlocked) -> GuardFailed:
    return GuardFailed([str(exc)])  # 409: the unit moved on; the page says to reload


def _evidence(s: Session, issue_ids: list[str]) -> dict[str, list[IssueEvidence]]:
    out: dict[str, list[IssueEvidence]] = {i: [] for i in issue_ids}
    if issue_ids:
        rows = s.scalars(
            select(IssueEvidence)
            .where(IssueEvidence.issue_id.in_(issue_ids))
            .order_by(IssueEvidence.id)
        )
        for row in rows:
            out[row.issue_id].append(row)
    return out


def _context(s: Session, unit: Unit, issues: list[Issue]) -> dict[str, object]:
    evidence = _evidence(s, [i.id for i in issues])
    return {
        "unit": unit,
        "cards": [{"issue": i, "evidence": evidence[i.id], "token": edit_token(i)} for i in issues],
        "editable": Stage(unit.stage) in EDITABLE_STAGES,
        "rooms": ROOMS,
        "categories": sorted(CATEGORIES),
        "severities": [s.value for s in Severity],
        "quantity_units": sorted(QUANTITY_UNITS),
    }


def _live_issues(s: Session, unit_id: str) -> list[Issue]:
    issues = list(
        s.scalars(
            select(Issue)
            .where(Issue.unit_id == unit_id, Issue.removed.is_(False))
            .limit(ISSUE_LIMIT)
        )
    )
    issues.sort(key=lambda i: (i.room, _SEVERITY_ORDER.get(i.severity, 99), i.created_at, i.id))
    return issues


@router.get("/units/{unit_id}/issues")
def issues_page(
    request: Request,
    user: User = Depends(require_roles(*REVIEWERS)),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    context = _context(s, unit, _live_issues(s, unit.id))
    context["error"] = None
    context["can_plan"] = "pm" in user.roles
    context["can_assess"] = Stage(unit.stage) in (Stage.DRAFT, Stage.ASSESSED)
    context["can_plan_now"] = Stage(unit.stage) in (Stage.ASSESSED, Stage.PLANNED)
    context["media_count"] = (
        s.scalar(
            select(func.count())
            .select_from(Media)
            .where(Media.unit_id == unit.id, Media.phase == "before")
        )
        or 0
    )
    return render(request, "issues/page.html", context)


def _card(
    request: Request, s: Session, unit: Unit, issue: Issue, *, error: str | None, status: int
) -> Response:
    context = _context(s, unit, [issue])
    context["card"] = context["cards"][0]  # type: ignore[index]
    context["error"] = error
    return render(request, "issues/_card.html", context, status_code=status)


@router.post("/units/{unit_id}/issues/{issue_id}/edit")
def edit(
    request: Request,
    issue_id: str,
    user: User = Depends(require_roles(*REVIEWERS)),
    unit: Unit = Depends(unit_for),
    description: str = Form(default="", max_length=2000),
    severity: str = Form(default="", max_length=20),
    room: str = Form(default="", max_length=200),
    confirmed_quantity: str = Form(default="", max_length=40),
    quantity_unit: str = Form(default="", max_length=40),
    seen: str = Form(default="", max_length=64),
    s: Session = DB,
) -> Response:
    unit_id = unit.id
    issue = owned(s, Issue, issue_id, unit_id)
    if seen and seen != edit_token(issue):
        raise GuardFailed(["This issue was changed by someone else after you opened it. Reload."])
    try:
        edit_issue(
            s,
            issue.id,
            actor_id=user.id,
            description=description or None,
            severity=_parse_severity(severity),
            confirmed_quantity=_parse_quantity(confirmed_quantity),
            quantity_unit=quantity_unit or None,
            room=room or None,
        )
    except IssueEditBlocked as exc:
        raise _blocked(exc) from exc
    except ValueError as exc:
        if not is_htmx(request):
            raise
        s.rollback()
        return _card(request, s, unit, s.get(Issue, issue.id) or issue, error=str(exc), status=422)
    log_activity(s, unit_id, actor_id=user.id, action="issue_edited", detail={"issue_id": issue.id})
    if is_htmx(request):
        return _card(request, s, unit, issue, error=None, status=200)
    return RedirectResponse(f"/units/{unit_id}/issues", status_code=303)


@router.post("/units/{unit_id}/issues/{issue_id}/remove")
def remove(
    request: Request,
    issue_id: str,
    user: User = Depends(require_roles(*REVIEWERS)),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    unit_id = unit.id
    issue = owned(s, Issue, issue_id, unit_id)
    try:
        remove_issue(s, issue.id, actor_id=user.id, reason=RemovalReason.NOT_AN_ISSUE, now=utcnow())
    except IssueEditBlocked as exc:
        raise _blocked(exc) from exc
    log_activity(
        s, unit_id, actor_id=user.id, action="issue_removed", detail={"issue_id": issue.id}
    )
    if is_htmx(request):
        return Response("", status_code=200)  # the card is swapped for nothing
    return RedirectResponse(f"/units/{unit_id}/issues", status_code=303)


@router.post("/units/{unit_id}/issues/add")
def add(
    request: Request,
    user: User = Depends(require_roles(*REVIEWERS)),
    unit: Unit = Depends(unit_for),
    room: str = Form(default="", max_length=200),
    category: str = Form(max_length=40),
    description: str = Form(max_length=2000),
    severity: str = Form(max_length=20),
    confirmed_quantity: str = Form(default="", max_length=40),
    quantity_unit: str = Form(default="", max_length=40),
    s: Session = DB,
) -> Response:
    if not room.strip():
        raise ValueError("Choose a room")
    sev = _parse_severity(severity)
    if sev is None:
        raise ValueError("Pick a severity from the list.")
    try:
        issue = add_issue(
            s,
            unit.id,
            actor_id=user.id,
            room=room,
            category=category,
            description=description,
            severity=sev,
            confirmed_quantity=_parse_quantity(confirmed_quantity),
            quantity_unit=quantity_unit or None,
            evidence=[],
        )
    except IssueEditBlocked as exc:
        raise _blocked(exc) from exc
    log_activity(s, unit.id, actor_id=user.id, action="issue_added", detail={"issue_id": issue.id})
    target = f"/units/{unit.id}/issues"
    if is_htmx(request):
        return Response("", status_code=200, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


# --- model work: enqueue only -------------------------------------------------------------------


def _enqueue_once(s: Session, kind: str, unit: Unit, user: User) -> None:
    already = s.scalar(
        select(Job.id)
        .where(Job.unit_id == unit.id, Job.kind == kind, Job.status.in_(UNFINISHED))
        .limit(1)
    )
    enqueue(s, kind, unit_id=unit.id, payload={"actor_id": user.id})
    if already is None:
        log_activity(s, unit.id, actor_id=user.id, action=f"{kind}_requested", detail={})


def _after_enqueue(request: Request, s: Session, unit: Unit, user: User) -> Response:
    if is_htmx(request):
        s.flush()
        return status_partial(request, s, unit, user)
    back = return_path(request)
    return RedirectResponse(back if back != "/" else f"/units/{unit.id}", status_code=303)


@router.post("/units/{unit_id}/assess")
def assess(
    request: Request,
    user: User = Depends(require_roles(*REVIEWERS)),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    """Queue the assessor (also "re-run assessor"). Allowed in ``draft`` and ``assessed``."""
    transition(Stage(unit.stage), Event.ASSESSOR_RUN)  # InvalidTransition → 409
    before = list(s.scalars(select(Media).where(Media.unit_id == unit.id, Media.phase == "before")))
    if not before:
        raise ValueError("Upload at least one 'before' photo or video first.")
    check_run_size(before, request.app.state.settings)  # too much for one run → 422 now
    _enqueue_once(s, "assess_unit", unit, user)
    return _after_enqueue(request, s, unit, user)


@router.post("/units/{unit_id}/plan")
def plan(
    request: Request,
    user: User = Depends(require_roles("pm")),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    """Queue the planner. Allowed in ``assessed`` and ``planned``."""
    transition(Stage(unit.stage), Event.PLANNER_RUN)  # InvalidTransition → 409
    _enqueue_once(s, "plan_unit", unit, user)
    return _after_enqueue(request, s, unit, user)
