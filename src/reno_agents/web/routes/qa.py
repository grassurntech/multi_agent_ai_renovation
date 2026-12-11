"""The QA review screen, the reviewer's decision, re-runs, the QA PDF and the evidence bundle.

``GET /units/{id}/qa`` shows the latest report (result, the four deviation figures, per-line
verdicts with before/after evidence, what could not be verified, recommended rework) and the
earlier ones, collapsed. The QA reviewer decides with ``POST …/qa/decide``; the unit's PM can
see the report and ask for a re-run but never decide (the service refuses a reviewer who is the
unit's PM, and the route refuses anyone without the ``qa_reviewer`` role).

Two people on one report (Review Focus 2): the decide form carries the ``report_id`` the reviewer
looked at. If a re-run superseded it, ``decide_qa`` raises ``QaChanged``, which is a 409 "this
unit changed, reload", and nothing is written. A re-run is enqueued, never run in the request.
A report id is always looked up through the unit in the path (404 otherwise). The PDF and the
zip are built inside the handler, while the session is open; file names come from ids only.
"""

import unicodedata

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.config import Settings
from reno_agents.db.models import QaReport, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import is_pm, is_reviewer
from reno_agents.services.qa_review import (
    acted_as_pm,
    barred_reviewers,
    decide_qa,
    request_qa_rerun,
)
from reno_agents.services.reference_admin import active_reference
from reno_agents.timeutil import local_today
from reno_agents.web.bundle import qa_bundle_zip
from reno_agents.web.deps import DB, has_role, owned, require_roles, unit_for
from reno_agents.web.pdf import qa_report_pdf
from reno_agents.web.qa_view import (
    EARLIER_LIMIT,
    bundle_rows,
    file_stem,
    report_summary,
    report_view,
    reports_of,
)
from reno_agents.web.templating import render
from reno_agents.web.unit_view import stage_title

router = APIRouter()

# Admin is not listed: the plan names the QA reviewer, the PM and the asset manager.
VIEWERS = ("qa_reviewer", "pm", "asset_manager")
# An admin may also read the page (they see every unit and its photos), but not download the files.
PAGE_VIEWERS = (*VIEWERS, "admin")
NOTE_MAX = 2000  # the service's REVIEW_NOTE_MAX; a longer note is refused before the service


def _completed_by(s: Session, unit_id: str, user_id: str) -> bool:
    """Whether ``user_id`` ran this unit's work as its PM (``decide_qa`` refuses them as reviewer):
    the same rule the service applies, so the form is never offered to someone it would refuse."""
    return user_id in acted_as_pm(s, unit_id)


def _clean_note(note: str) -> str:
    """The review note, refused if it holds control characters (newlines and tabs are fine)."""
    for ch in note:
        if unicodedata.category(ch) == "Cc" and ch not in "\n\r\t":
            raise ValueError("the note can't contain control characters")
    return note


def _unit_ref(unit: Unit) -> dict[str, str]:
    return {"id": unit.id, "code": unit.code, "label": unit.label, "stage": unit.stage,
            "stage_label": stage_title(unit.stage)}  # fmt: skip


@router.get("/units/{unit_id}/qa")
def qa_page(
    request: Request,
    user: User = Depends(require_roles(*PAGE_VIEWERS)),  # first: a 403 never says "exists"
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    settings: Settings = request.app.state.settings
    reports = reports_of(s, unit.id)
    latest = reports[-1] if reports else None
    earlier = list(reversed(reports[:-1]))[:EARLIER_LIMIT]
    in_review = unit.stage == Stage.QA_REVIEW.value
    assigned = is_reviewer(unit, user)
    pending = latest is not None and latest.decision == "pending"
    reviewer_here = in_review and pending and assigned and unit.pm_user_id != user.id
    completed_by_you = reviewer_here and _completed_by(s, unit.id, user.id)
    context = {
        "unit": _unit_ref(unit),
        "latest": report_view(s, unit, latest, settings) if latest else None,
        "earlier": [report_summary(r, settings) for r in earlier],
        "earlier_total": max(len(reports) - 1, 0),
        # The form is only offered to someone the service would accept as the reviewer.
        "can_decide": reviewer_here and user.id not in barred_reviewers(s, unit),
        "completed_by_you": completed_by_you,
        "can_rerun": in_review and (assigned or is_pm(unit, user)),
        "can_download": any(has_role(user, role) for role in VIEWERS),
    }
    return render(request, "qa/page.html", context)


@router.post("/units/{unit_id}/qa/decide")
def decide(
    request: Request,
    unit_id: str,
    report_id: str = Form(max_length=64),
    decision: str = Form(max_length=8),
    note: str = Form(default="", max_length=NOTE_MAX),
    user: User = Depends(require_roles("qa_reviewer")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    if decision not in ("pass", "fail"):
        raise ValueError("choose pass or fail")
    settings: Settings = request.app.state.settings
    decide_qa(
        s,
        unit.id,
        report_id=report_id,
        reviewer_id=user.id,
        passed=decision == "pass",
        note=_clean_note(note),
        today=local_today(settings),
        settings=settings,
        ref=active_reference(s, settings),
    )
    return RedirectResponse(f"/units/{unit.id}/qa", status_code=303)


@router.post("/units/{unit_id}/qa/rerun")
def rerun(
    unit_id: str,
    user: User = Depends(require_roles("qa_reviewer", "pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    request_qa_rerun(s, unit.id, actor_id=user.id)  # enqueues the job; the worker runs the model
    return RedirectResponse(f"/units/{unit.id}/qa", status_code=303)


def _report_of(s: Session, user: User, unit_id: str, report_id: str) -> tuple[Unit, QaReport]:
    unit = unit_for(unit_id, user, s)
    return unit, owned(s, QaReport, report_id, unit.id)


@router.get("/units/{unit_id}/qa/{report_id}/pdf")
def report_pdf(
    request: Request,
    unit_id: str,
    report_id: str,
    user: User = Depends(require_roles(*VIEWERS)),
    s: Session = DB,
) -> Response:
    unit, report = _report_of(s, user, unit_id, report_id)
    settings: Settings = request.app.state.settings
    data = qa_report_pdf(report_view(s, unit, report, settings).pdf_report, unit, settings)
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="qa-report-{file_stem(report.id)}.pdf"'},
    )


@router.get("/units/{unit_id}/qa/{report_id}/bundle.zip")
def bundle(
    request: Request,
    unit_id: str,
    report_id: str,
    user: User = Depends(require_roles(*VIEWERS)),
    s: Session = DB,
) -> Response:
    unit, report = _report_of(s, user, unit_id, report_id)
    settings: Settings = request.app.state.settings
    pdf = qa_report_pdf(report_view(s, unit, report, settings).pdf_report, unit, settings)
    scope, purchase_orders, media = bundle_rows(s, unit, report)
    data = qa_bundle_zip(report_pdf=pdf, scope=scope, purchase_orders=purchase_orders, media=media)
    return Response(
        data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="qa-bundle-{file_stem(report.id)}.zip"'
        },
    )
