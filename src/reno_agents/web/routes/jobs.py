"""Job status and retry.

``GET /units/{id}/_jobs`` is the status partial a unit page loads: it polls every 3 s while a
job is queued or running and stops once none is. ``GET /jobs`` (admin) lists jobs, by default the
failed ones. ``POST /jobs/{id}/retry`` (admin, or the unit's PM) re-enqueues a failed job's kind
and unit. The error text of a failed job is shown to admins only.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.db.models import Job, Unit, User
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.jobs.queue import UNFINISHED, enqueue
from reno_agents.services.access import can_see, is_worker
from reno_agents.services.activity import log_activity
from reno_agents.web.deps import DB, has_role, require_roles, return_path, unit_for
from reno_agents.web.templating import is_htmx, render

router = APIRouter()

VIEWERS = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "admin")
STATUSES = ("failed", "queued", "running", "done")
UNIT_KINDS = ("assess_unit", "plan_unit", "qa_unit")
KIND_LABELS = {
    "assess_unit": "Assessor",
    "plan_unit": "Planner",
    "qa_unit": "QA review",
    "daily_run": "Daily run",
    "sweep_media": "Media clean-up",
}
SHOWN_PER_UNIT = 5
LIST_LIMIT = 200
UNIT_LINKS = {"assess_unit": "/units/{id}/issues", "plan_unit": "/units/{id}/plan"}
PLAN_VIEWERS = ("pm", "asset_manager", "admin")


def _is_admin(user: User) -> bool:
    return has_role(user, "admin")


def _can_retry(user: User, unit: Unit | None) -> bool:
    if _is_admin(user):
        return True
    return unit is not None and has_role(user, "pm") and unit.pm_user_id == user.id


def _links(unit: Unit, user: User) -> dict[str, str]:
    """The "see the result" links ``user`` may follow, by job kind."""
    may_open = {
        "assess_unit": is_worker(unit, user),
        "plan_unit": any(has_role(user, role) for role in PLAN_VIEWERS),
    }
    return {k: v.format(id=unit.id) for k, v in UNIT_LINKS.items() if may_open[k]}


def status_partial(request: Request, s: Session, unit: Unit, user: User) -> Response:
    """The status block for ``unit``: its latest jobs, polling while one is unfinished."""
    jobs = list(
        s.scalars(
            select(Job)
            .where(Job.unit_id == unit.id, Job.kind.in_(UNIT_KINDS))
            .order_by(Job.created_at.desc(), Job.id)
            .limit(SHOWN_PER_UNIT)
        )
    )
    newest: dict[str, str] = {}
    for job in jobs:  # newest first: the first of each kind is the one worth retrying
        newest.setdefault(job.kind, job.id)
    return render(
        request,
        "jobs/_status.html",
        {
            "unit": unit,
            "jobs": jobs,
            "newest": set(newest.values()),
            "active": any(j.status in UNFINISHED for j in jobs),
            "is_admin": _is_admin(user),
            "can_retry": _can_retry(user, unit),
            "labels": KIND_LABELS,
            "links": _links(unit, user),
        },
    )


@router.get("/units/{unit_id}/_jobs")
def unit_jobs(
    request: Request,
    user: User = Depends(require_roles(*VIEWERS)),
    unit: Unit = Depends(unit_for),
    s: Session = DB,
) -> Response:
    return status_partial(request, s, unit, user)


@router.get("/jobs")
def job_list(
    request: Request,
    status: str = "failed",
    user: User = Depends(require_roles("admin")),
    s: Session = DB,
) -> Response:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    jobs = list(
        s.scalars(
            select(Job)
            .where(Job.status == status)
            .order_by(Job.created_at.desc(), Job.id)
            .limit(LIST_LIMIT)
        )
    )
    if status == "failed":
        jobs = [j for j in jobs if not _superseded(s, j)]
    unit_ids = {j.unit_id for j in jobs if j.unit_id}
    codes = (
        {u.id: u.code for u in s.scalars(select(Unit).where(Unit.id.in_(unit_ids)))}
        if unit_ids
        else {}
    )
    return render(
        request,
        "jobs/list.html",
        {
            "jobs": jobs,
            "status": status,
            "statuses": STATUSES,
            "codes": codes,
            "labels": KIND_LABELS,
        },
    )


def _superseded(s: Session, job: Job) -> bool:
    """A failed job a later job of the same kind and unit has replaced (a retry)."""
    return (
        s.scalar(
            select(Job.id)
            .where(
                Job.kind == job.kind,
                Job.unit_id.is_(None) if job.unit_id is None else Job.unit_id == job.unit_id,
                Job.created_at > job.created_at,
            )
            .limit(1)
        )
        is not None
    )


@router.post("/jobs/{job_id}/retry")
def retry(
    request: Request,
    job_id: str,
    user: User = Depends(require_roles("admin", "pm")),
    s: Session = DB,
) -> Response:
    """Queue the failed job's kind again for the same unit. A second tap changes nothing."""
    job = s.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Not found")
    unit = s.get(Unit, job.unit_id) if job.unit_id else None
    if unit is not None and not can_see(s, user, unit.id):
        raise HTTPException(status_code=404, detail="Not found")
    if not _can_retry(user, unit):
        raise PermissionError("not this unit's PM")
    if job.status != "failed":
        raise GuardFailed(["Only a failed job can be retried."])
    if _superseded(s, job):
        raise GuardFailed(["A newer job of this kind exists. Retry that one."])
    payload = dict(job.payload) if isinstance(job.payload, dict) else {}
    if "actor_id" in payload:
        payload["actor_id"] = user.id  # the person who asked again
    enqueue(s, job.kind, unit_id=job.unit_id, payload=payload, max_attempts=job.max_attempts)
    if unit is not None:
        log_activity(s, unit.id, actor_id=user.id, action="job_retried", detail={"kind": job.kind})
    if is_htmx(request) and unit is not None:
        s.flush()
        return status_partial(request, s, unit, user)
    back = return_path(request)
    fallback = (
        f"/units/{unit.id}" if unit is not None and not _is_admin(user) else "/jobs?status=failed"
    )
    return RedirectResponse(back if back != "/" else fallback, status_code=303)
