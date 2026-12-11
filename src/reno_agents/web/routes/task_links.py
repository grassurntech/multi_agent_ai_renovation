"""Task order, from the tracking page: ``POST /units/{id}/tasks/{task_id}/links`` (this task waits
for the task in ``before_task_id``) and ``POST /units/{id}/links/{link_id}/delete``.

Only the unit's PM. The rules are ``services.task_links``'s: a task of another unit is 404, a task
waiting for itself, a repeated link, the limits and a loop are 422 with a message that names the
work. Saving re-plans the unit's unfinished tasks.
"""

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from reno_agents.db.models import Task, TaskLink, User
from reno_agents.services.task_links import add_link, remove_link
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, owned, require_roles, unit_for
from reno_agents.web.routes.plan import require_unit_pm
from reno_agents.web.routes.tracking import done

router = APIRouter()


@router.post("/units/{unit_id}/tasks/{task_id}/links")
def create(
    request: Request,
    unit_id: str,
    task_id: str,
    before_task_id: str = Form(default="", max_length=64),
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    task = owned(s, Task, task_id, unit.id)
    if not before_task_id:
        raise ValueError("Choose the task that must finish first")
    settings = request.app.state.settings
    add_link(
        s,
        unit.id,
        before_task_id=before_task_id,
        after_task_id=task.id,
        actor_id=user.id,
        today=local_today(settings),
        settings=settings,
    )
    return done(unit.id, "link_added", f"task-{task.id}")


@router.post("/units/{unit_id}/links/{link_id}/delete")
def delete(
    request: Request,
    unit_id: str,
    link_id: str,
    user: User = Depends(require_roles("pm")),
    s: Session = DB,
) -> Response:
    unit = unit_for(unit_id, user, s)
    require_unit_pm(unit, user)
    link = owned(s, TaskLink, link_id, unit.id)
    after = link.after_task_id
    settings = request.app.state.settings
    remove_link(
        s, unit.id, link.id, actor_id=user.id, today=local_today(settings), settings=settings
    )
    return done(unit.id, "link_removed", f"task-{after}")
