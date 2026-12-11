"""What the tracking page shows about task order: for each task what must finish first, and the
choices for a new link. Reads only; the forms post to ``routes/task_links.py``."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import ScopeLine, Task, TaskLink, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import is_pm
from reno_agents.services.task_links import MAX_PREDECESSORS
from reno_agents.web.unit_view import date_text, label


def task_name(task: Task, line: ScopeLine | None) -> str:
    """How a task is named in a list of choices: its work, the trade, "rework" and the planned
    dates, so two tasks worded alike can be told apart."""
    work = line.description if line is not None else "(line removed)"
    rework = " · rework" if task.rework else ""
    start, finish = date_text(task.planned_start), date_text(task.planned_finish)
    when = start if start == finish else f"{start} to {finish}"
    return f"{work} · {label(task.trade)}{rework} · {when}"


def link_context(s: Session, unit: Unit, user: User, tasks: Sequence[Task]) -> dict[str, Any]:
    lines = {
        line.id: line for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit.id))
    }
    names = {t.id: task_name(t, lines.get(t.scope_line_id)) for t in tasks}
    first: dict[str, list[tuple[str, str]]] = {t.id: [] for t in tasks}
    for link in s.scalars(
        select(TaskLink)
        .where(TaskLink.unit_id == unit.id)
        .order_by(TaskLink.created_at, TaskLink.id)
    ):
        if link.before_task_id in names and link.after_task_id in first:
            first[link.after_task_id].append((link.id, names[link.before_task_id]))
    waiting_for = {
        t.id: {
            link.before_task_id
            for link in s.scalars(select(TaskLink).where(TaskLink.after_task_id == t.id))
        }
        for t in tasks
    }
    can_order = (
        is_pm(unit, user)
        and Stage(unit.stage) in (Stage.APPROVED, Stage.IN_PROGRESS)
        and len(tasks) > 1
    )
    return {
        "first_by_task": first,
        "waiting_for": waiting_for,
        "link_choices": sorted(((t.id, names[t.id]) for t in tasks), key=lambda c: (c[1], c[0])),
        "can_order": can_order,
        "max_predecessors": MAX_PREDECESSORS,
    }
