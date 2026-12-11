"""Task order: "must finish before" links (delivery and oversight §8).

The unit's PM says one task must finish before another starts; the schedule follows
(``calc.schedule``). Adding or removing a link re-plans the unit's unfinished tasks at once. The
baseline stays, so a link that lengthens the job shows as slip. These functions flush but never
commit.
"""

from collections.abc import Iterable, Sequence
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from reno_agents.calc.schedule import (
    ScheduleLoop,
    ScheduleTask,
    WorkCalendar,
    build_schedule,
)
from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import ScopeLine, Task, TaskLink, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import is_pm
from reno_agents.services.activity import log_activity
from reno_agents.services.planning import lock_unit

MAX_PREDECESSORS = 10
MAX_LINKS_PER_UNIT = 300

ADDED = "task_link_added"
REMOVED = "task_link_removed"
_STAGES = (Stage.APPROVED, Stage.IN_PROGRESS)


def unit_links(s: Session, unit_id: str) -> list[tuple[str, str]]:
    """The unit's links as ``(before_task_id, after_task_id)``, in a stable order."""
    rows = s.execute(
        select(TaskLink.before_task_id, TaskLink.after_task_id)
        .where(TaskLink.unit_id == unit_id)
        .order_by(TaskLink.created_at, TaskLink.id)
    )
    return [(before, after) for before, after in rows]


def add_link(
    s: Session,
    unit_id: str,
    *,
    before_task_id: str,
    after_task_id: str,
    actor_id: str,
    today: date,
    settings: Settings,
) -> TaskLink:
    """The unit's PM says ``before_task_id`` must finish before ``after_task_id`` starts.

    ``ValueError`` for a task waiting for itself, a repeated link, the limits, or a link that
    would make tasks wait for each other (naming them). ``LookupError`` for a task that isn't
    this unit's. The unit's unfinished tasks are re-planned.
    """
    unit = _editable_unit(s, unit_id, actor_id)
    if before_task_id == after_task_id:
        raise ValueError("A task can't wait for itself")
    before, after = _task(s, unit, before_task_id), _task(s, unit, after_task_id)
    if after_task_id in {a for b, a in unit_links(s, unit.id) if b == before_task_id}:
        raise ValueError("These tasks are already linked")
    mine = s.scalar(select(func.count()).select_from(TaskLink).where(TaskLink.unit_id == unit.id))
    if (mine or 0) >= MAX_LINKS_PER_UNIT:
        raise ValueError(f"A unit can have at most {MAX_LINKS_PER_UNIT} links")
    waits = s.scalar(
        select(func.count()).select_from(TaskLink).where(TaskLink.after_task_id == after_task_id)
    )
    if (waits or 0) >= MAX_PREDECESSORS:
        raise ValueError(f"A task can wait for at most {MAX_PREDECESSORS} others")
    _refuse_a_chain_back(s, unit, unit_links(s, unit.id), before, after)
    # Plan first with the link added, and write only if that works.
    planned = _plan(
        s, unit, today=today, settings=settings,
        links=[*unit_links(s, unit.id), (before_task_id, after_task_id)],
    )  # fmt: skip
    link = TaskLink(
        id=new_id(),
        unit_id=unit.id,
        before_task_id=before_task_id,
        after_task_id=after_task_id,
        created_by=actor_id,
    )
    s.add(link)
    _apply(s, planned)
    _log(s, unit, ADDED, actor_id, before, after)
    return link


def remove_link(
    s: Session, unit_id: str, link_id: str, *, actor_id: str, today: date, settings: Settings
) -> None:
    """Take a link away and re-plan. ``LookupError`` if the unit has no such link."""
    unit = _editable_unit(s, unit_id, actor_id)
    link = s.get(TaskLink, link_id) if isinstance(link_id, str) else None
    if link is None or link.unit_id != unit.id:
        raise LookupError(f"link {link_id!r} not found")
    before, after = s.get_one(Task, link.before_task_id), s.get_one(Task, link.after_task_id)
    kept = [pair for pair in unit_links(s, unit.id) if pair != (before.id, after.id)]
    planned = _plan(s, unit, today=today, settings=settings, links=kept)
    s.delete(link)
    _apply(s, planned)
    _log(s, unit, REMOVED, actor_id, before, after)


def _refuse_a_chain_back(
    s: Session, unit: Unit, links: Sequence[tuple[str, str]], before: Task, after: Task
) -> None:
    """Refuse a link when the links already say ``after`` must finish before ``before``, however
    many tasks that goes through, done ones included: the planner leaves done tasks out, so it
    can't see a loop that a reopened task would bring back."""
    onward: dict[str, list[str]] = {}
    for a, b in links:
        onward.setdefault(a, []).append(b)
    came_from: dict[str, str] = {}
    waiting, seen = [after.id], {after.id}
    while waiting:
        here = waiting.pop()
        for nxt in onward.get(here, ()):
            if nxt in seen:
                continue
            seen.add(nxt)
            came_from[nxt] = here
            waiting.append(nxt)
    if before.id not in seen:
        return
    path, here = [before.id], before.id
    while here != after.id:
        here = came_from[here]
        path.append(here)
    raise ValueError(
        "These tasks would wait for each other: " + ", ".join(_descriptions(s, reversed(path)))
    )


def _plan(
    s: Session, unit: Unit, *, today: date, settings: Settings, links: Sequence[tuple[str, str]]
) -> list[tuple[Task, date, date]]:
    """Where the unit's unfinished tasks would go if planned again from today (never before
    approval) with ``links``. Writes nothing. ``ValueError`` if that can't be done; a loop names
    the tasks by their work."""
    tasks = list(s.scalars(select(Task).where(Task.unit_id == unit.id, Task.status != "done")))
    if not tasks:
        return []
    try:
        schedule = build_schedule(
            [ScheduleTask(t.id, t.trade, t.remaining_hours, t.materials_ready) for t in tasks],
            max(today, unit.approved_on or today),
            WorkCalendar(settings.workdays, settings.holidays),
            settings.hours_per_day,
            links,
        )
    except ScheduleLoop as loop:
        names = _descriptions(s, loop.task_ids)
        raise ValueError("These tasks would wait for each other: " + ", ".join(names)) from None
    return [(t, *schedule.tasks[t.id]) for t in tasks]


def _apply(s: Session, planned: Sequence[tuple[Task, date, date]]) -> None:
    for task, start, finish in planned:
        task.planned_start, task.planned_finish = start, finish
    s.flush()


def _descriptions(s: Session, task_ids: Iterable[str]) -> list[str]:
    out = []
    for task_id in task_ids:
        task = s.get(Task, task_id)
        line = s.get(ScopeLine, task.scope_line_id) if task is not None else None
        out.append(_name(task, line))
    return out


def _name(task: Task | None, line: ScopeLine | None) -> str:
    work = line.description if line is not None else "(line removed)"
    return work + (" (rework)" if task is not None and task.rework else "")


def _editable_unit(s: Session, unit_id: str, actor_id: str) -> Unit:
    unit = lock_unit(s, unit_id)
    user = s.get(User, actor_id) if isinstance(actor_id, str) else None
    if user is None or not is_pm(unit, user):
        raise PermissionError("only the unit's PM can set the order of its tasks")
    if Stage(unit.stage) not in _STAGES:
        raise ValueError(
            "The order of tasks can be set only while the unit is approved or in progress"
        )
    return unit


def _task(s: Session, unit: Unit, task_id: str) -> Task:
    task = s.get(Task, task_id) if isinstance(task_id, str) else None
    if task is None or task.unit_id != unit.id:
        raise LookupError("no such task on this unit")
    return task


def _log(s: Session, unit: Unit, action: str, actor_id: str, before: Task, after: Task) -> None:
    names = {t.id: _name(t, s.get(ScopeLine, t.scope_line_id)) for t in (before, after)}
    log_activity(
        s,
        unit.id,
        actor_id=actor_id,
        action=action,
        detail={
            "before": names[before.id],
            "after": names[after.id],
            "before_task_id": before.id,
            "after_task_id": after.id,
        },
    )
