"""Issue review: edit, remove and add issues, set what is not being renovated, and ask for an
assessor or planner run.

The assessor and planner call a model, so a request never runs them: ``assess`` and ``plan`` only
enqueue a job (``assess_unit`` / ``plan_unit``) for ``reno-worker``, and the page polls its status.
The Phase 2 services own the rules (editable stages, validation, who edited); a refusal is raised
by them and mapped by ``web/errors.py`` (an edit outside ``assessed``/``planned`` is 409).
"""

import hashlib
import math
import re
from decimal import Decimal

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.db.base import utcnow
from reno_agents.db.models import Issue, IssueEvidence, Job, Media, Unit, User
from reno_agents.domain.enums import HUMAN_REASONS, Event, RemovalReason, Severity, Stage
from reno_agents.domain.lifecycle import GuardFailed, transition
from reno_agents.jobs.queue import UNFINISHED, enqueue
from reno_agents.media.boxes import Box, svg_rect
from reno_agents.media.intake import ROOMS
from reno_agents.services.access import is_pm
from reno_agents.services.activity import log_activity
from reno_agents.services.assessment import (
    CATEGORIES,
    EDITABLE_STAGES,
    IGNORE_STAGES,
    MAX_IGNORE_NOTE_CHARS,
    MAX_NOTE_CHARS,
    QUANTITY_UNITS,
    IssueEditBlocked,
    add_issue,
    check_run_size,
    edit_issue,
    remove_issue,
    set_ignore_list,
)
from reno_agents.web.deps import (
    DB,
    owned,
    require_roles,
    require_worker,
    return_path,
    unit_for,
)
from reno_agents.web.routes.jobs import status_partial
from reno_agents.web.routes.media import frames_by_time, picture_url, stored_box
from reno_agents.web.routes.plan import require_unit_pm
from reno_agents.web.templating import evidence_url, is_htmx, render
from reno_agents.web.unit_view import stamp, user_names

router = APIRouter()

REVIEWERS = ("field_inspector", "pm")
QTY_RE = re.compile(r"\d{1,7}(\.\d{1,2})?")
_SEVERITY_ORDER = {sev.value: rank for rank, sev in enumerate(reversed(list(Severity)))}
ISSUE_LIMIT = 500
LEFT_OUT_LIMIT = 200
PHOTO_LIMIT = 60  # offered on Add issue, newest first
BAD_BOX = "The box on the photo is not valid: draw it again."
# A browser sends a line break as two characters, so a full note with breaks is longer than the
# limit on arrival; the service measures it as stored.
NOTE_FIELD_MAX = 2 * MAX_NOTE_CHARS
REASON_LABELS = {
    RemovalReason.NOT_AN_ISSUE: "Not a real issue",
    RemovalReason.DUPLICATE: "Duplicate",
    RemovalReason.NOT_UNIT: "Not part of the unit: tenant belongings, common area",
    RemovalReason.OUT_OF_SCOPE: "Out of scope for this renovation",
    RemovalReason.ALREADY_FIXED: "Already fixed",
    RemovalReason.OTHER: "Other",
    RemovalReason.IGNORE_LIST: "On the ignore list",
}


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


def _parse_box(raw: tuple[str, str, str, str]) -> Box | None:
    """The four box fields: all empty (no box) or four finite numbers. The service checks range."""
    texts = [v.strip() for v in raw]
    if not any(texts):
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in texts)
    except ValueError:  # an empty field or not a number
        raise ValueError(BAD_BOX) from None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        raise ValueError(BAD_BOX)
    return x1, y1, x2, y2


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


def _thumbs(
    s: Session, unit_id: str, evidence: dict[str, list[IssueEvidence]]
) -> dict[str, dict[str, object]]:
    """Per issue, a small picture with its box: from the first evidence row that has one."""
    firsts = {}
    for issue_id, rows in evidence.items():
        for row in rows:
            box = stored_box(row)
            if box is not None:
                firsts[issue_id] = (row, box)
                break
    media_ids = {row.media_id for row, _ in firsts.values()}
    if not media_ids:
        return {}
    media = {
        m.id: m
        for m in s.scalars(select(Media).where(Media.id.in_(media_ids), Media.unit_id == unit_id))
    }
    frames = frames_by_time(s, [m.id for m in media.values() if m.kind == "video"])
    out: dict[str, dict[str, object]] = {}
    for issue_id, (row, box) in firsts.items():
        m = media.get(row.media_id)
        picture = None if m is None else picture_url(unit_id, m, row.ts_s, frames)
        if m is None or picture is None:
            continue
        fragment = "" if row.ts_s is None else f"#t={row.ts_s}"
        out[issue_id] = {
            "src": f"{picture}/thumb" if m.kind == "photo" else picture,
            "href": evidence_url(unit_id, m.id, "issues", fragment, ev=row.id),
            "rect": svg_rect(box),
        }
    return out


def _photos(s: Session, unit_id: str) -> list[dict[str, str]]:
    """The photos Add issue can attach: ``before`` photos, newest first."""
    rows = s.scalars(
        select(Media)
        .where(Media.unit_id == unit_id, Media.phase == "before", Media.kind == "photo")
        .order_by(Media.created_at.desc(), Media.id)
        .limit(PHOTO_LIMIT)
    )
    return [
        {
            "id": m.id,
            "room": m.room or "No room",
            "thumb": f"/units/{unit_id}/media/{m.id}/thumb",
        }
        for m in rows
    ]


def _context(s: Session, unit: Unit, issues: list[Issue]) -> dict[str, object]:
    evidence = _evidence(s, [i.id for i in issues])
    thumbs = _thumbs(s, unit.id, evidence)
    return {
        "unit": unit,
        "cards": [
            {
                "issue": i,
                "evidence": evidence[i.id],
                "thumb": thumbs.get(i.id),
                "token": edit_token(i),
            }
            for i in issues
        ],
        "editable": Stage(unit.stage) in EDITABLE_STAGES,
        "rooms": ROOMS,
        "categories": sorted(CATEGORIES),
        "severities": [s.value for s in Severity],
        "quantity_units": sorted(QUANTITY_UNITS),
        "removal_reasons": [(r.value, REASON_LABELS[r]) for r in HUMAN_REASONS],
        "note_max": MAX_NOTE_CHARS,
        # What the remove form was sent with, to show it again after a refusal.
        "remove_reason": "",
        "remove_note": "",
    }


def ignore_context(unit: Unit) -> dict[str, object]:
    """What the "Not being renovated" form needs (also on the upload page)."""
    return {
        "categories": sorted(unit.ignore_categories),
        "rooms": [r for r in ROOMS if r in unit.ignore_rooms],
        "note": unit.ignore_note,
        "note_max": MAX_IGNORE_NOTE_CHARS,
        "editable": Stage(unit.stage) in IGNORE_STAGES,
        "all_categories": sorted(CATEGORIES),
        "all_rooms": ROOMS,
    }


def _left_out(s: Session, request: Request, unit_id: str) -> tuple[int, list[dict[str, object]]]:
    """How many issues are removed, and the newest of them with why, who and when."""
    removed = (Issue.unit_id == unit_id, Issue.removed.is_(True))
    total = s.scalar(select(func.count()).select_from(Issue).where(*removed)) or 0
    issues = list(
        s.scalars(
            select(Issue)
            .where(*removed)
            .order_by(Issue.removed_at.desc().nulls_last(), Issue.created_at.desc(), Issue.id)
            .limit(LEFT_OUT_LIMIT)
        )
    )
    names = user_names(s, [i.edited_by for i in issues])
    settings = request.app.state.settings
    rows: list[dict[str, object]] = []
    for i in issues:
        by_list = i.removed_reason == RemovalReason.IGNORE_LIST
        reason = REASON_LABELS.get(i.removed_reason) if i.removed_reason else None  # type: ignore[call-overload]
        rows.append(
            {
                "description": i.description,
                "room": i.room,
                "reason": reason or "No reason recorded",
                "note": i.removed_note,
                "by": "Ignore list" if by_list else names.get(i.edited_by or "", "Unknown"),
                "at": stamp(i.removed_at, settings) if i.removed_at else None,
            }
        )
    return total, rows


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
    require_worker(unit, user)
    context = _context(s, unit, _live_issues(s, unit.id))
    context["error"] = None
    context["photos"] = _photos(s, unit.id)
    context["can_plan"] = is_pm(unit, user)
    context["can_assess"] = Stage(unit.stage) in (Stage.DRAFT, Stage.ASSESSED)
    context["can_plan_now"] = Stage(unit.stage) in (Stage.ASSESSED, Stage.PLANNED)
    context["ignore"] = ignore_context(unit)
    context["left_out_total"], context["left_out"] = _left_out(s, request, unit.id)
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
    request: Request,
    s: Session,
    unit: Unit,
    issue: Issue,
    *,
    error: str | None,
    status: int,
    remove_reason: str = "",
    remove_note: str = "",
) -> Response:
    context = _context(s, unit, [issue])
    context["card"] = context["cards"][0]  # type: ignore[index]
    context["error"] = error
    context["remove_reason"] = remove_reason
    context["remove_note"] = remove_note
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
    require_worker(unit, user)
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
    reason: str = Form(default="", max_length=40),
    note: str = Form(default="", max_length=NOTE_FIELD_MAX),
    s: Session = DB,
) -> Response:
    require_worker(unit, user)
    unit_id = unit.id
    issue = owned(s, Issue, issue_id, unit_id)
    try:
        remove_issue(s, issue.id, actor_id=user.id, reason=reason, note=note, now=utcnow())
    except IssueEditBlocked as exc:
        raise _blocked(exc) from exc
    except ValueError as exc:
        if not is_htmx(request) or issue.removed:  # a removed issue has no card to show again
            raise
        s.rollback()
        return _card(
            request,
            s,
            unit,
            s.get(Issue, issue.id) or issue,
            error=str(exc),
            status=422,
            remove_reason=reason,
            remove_note=note,
        )
    log_activity(
        s,
        unit_id,
        actor_id=user.id,
        action="issue_removed",
        detail={"issue_id": issue.id, "reason": reason},
    )
    if is_htmx(request):
        # The card is swapped for nothing, and "Left out" is swapped in place: the issue must be
        # seen to move there, not just vanish.
        total, rows = _left_out(s, request, unit_id)
        context = {"left_out_total": total, "left_out": rows, "oob": True}
        return render(request, "issues/_left_out.html", context)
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
    photo_id: str = Form(default="", max_length=64),
    box_x1: str = Form(default="", max_length=40),
    box_y1: str = Form(default="", max_length=40),
    box_x2: str = Form(default="", max_length=40),
    box_y2: str = Form(default="", max_length=40),
    s: Session = DB,
) -> Response:
    require_worker(unit, user)
    if not room.strip():
        raise ValueError("Choose a room")
    sev = _parse_severity(severity)
    if sev is None:
        raise ValueError("Pick a severity from the list.")
    box = _parse_box((box_x1, box_y1, box_x2, box_y2))
    evidence: list[tuple[str, float | None]] = []
    if photo_id:
        photo = owned(s, Media, photo_id, unit.id)  # another unit's id → 404
        if photo.kind != "photo" or photo.phase != "before":
            raise ValueError("Choose a photo taken before the work.")
        evidence = [(photo.id, None)]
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
            evidence=evidence,
            photo_box=box,
        )
    except IssueEditBlocked as exc:
        raise _blocked(exc) from exc
    log_activity(s, unit.id, actor_id=user.id, action="issue_added", detail={"issue_id": issue.id})
    target = f"/units/{unit.id}/issues"
    if is_htmx(request):
        return Response("", status_code=200, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


@router.post("/units/{unit_id}/ignore")
def ignore(
    request: Request,
    user: User = Depends(require_roles(*REVIEWERS)),
    unit: Unit = Depends(unit_for),
    category: list[str] = Form(default=[], max_length=50),
    room: list[str] = Form(default=[], max_length=50),
    note: str = Form(default="", max_length=4 * MAX_IGNORE_NOTE_CHARS),  # line breaks, spaces
    # An empty field reads as an absent one, so the form says that it showed the box.
    note_shown: str = Form(default="", max_length=2),
    s: Session = DB,
) -> Response:
    """Set what is not being renovated. Applied by the next assessor run."""
    require_worker(unit, user)
    try:
        set_ignore_list(
            s,
            unit.id,
            actor_id=user.id,
            categories=category,
            rooms=room,
            note=note if note or note_shown else None,
        )
    except IssueEditBlocked as exc:
        raise _blocked(exc) from exc
    log_activity(
        s,
        unit.id,
        actor_id=user.id,
        action="ignore_list_changed",
        # The audit line sorts keys and is clipped: the note's key sorts last, so a long or
        # misleading note never hides which rooms were ticked.
        detail={"categories": unit.ignore_categories, "rooms": unit.ignore_rooms}
        | ({"written_note": unit.ignore_note} if unit.ignore_note else {}),
    )
    back = return_path(request)
    return RedirectResponse(back if back != "/" else f"/units/{unit.id}/issues", status_code=303)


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
    then: str = Form(default="", max_length=20),
    s: Session = DB,
) -> Response:
    """Queue the assessor (also "re-run assessor"). Allowed in ``draft`` and ``assessed``.

    ``then=issues`` (the upload page) opens the issues page instead of going back."""
    require_worker(unit, user)
    transition(Stage(unit.stage), Event.ASSESSOR_RUN)  # InvalidTransition → 409
    before = list(s.scalars(select(Media).where(Media.unit_id == unit.id, Media.phase == "before")))
    if not before:
        raise ValueError("Upload at least one 'before' photo or video first.")
    check_run_size(before, request.app.state.settings)  # too much for one run → 422 now
    _enqueue_once(s, "assess_unit", unit, user)
    if then == "issues" and not is_htmx(request):
        return RedirectResponse(f"/units/{unit.id}/issues", status_code=303)
    return _after_enqueue(request, s, unit, user)


@router.post("/units/{unit_id}/plan")
def plan(
    request: Request,
    user: User = Depends(require_roles("pm")),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    """Queue the planner. Allowed in ``assessed`` and ``planned``."""
    require_unit_pm(unit, user)
    transition(Stage(unit.stage), Event.PLANNER_RUN)  # InvalidTransition → 409
    _enqueue_once(s, "plan_unit", unit, user)
    return _after_enqueue(request, s, unit, user)
