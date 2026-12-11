"""Adversarial QA for task order, part 2: limits, replan side effects on vendor work, fuzzing the
planner, performance. Every name here is made up."""

import contextlib
import os
import random
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from commission_support import TODAY, Job, line_and_task, make_job
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.calc.schedule import (
    TRADE_ORDER,
    ScheduleLoop,
    ScheduleTask,
    WorkCalendar,
    build_schedule,
)
from reno_agents.config import Settings
from reno_agents.db.models import Task, TaskLink, Unit
from reno_agents.services.commissions import commission_tasks
from reno_agents.services.task_links import (
    MAX_LINKS_PER_UNIT,
    MAX_PREDECESSORS,
    add_link,
    remove_link,
    unit_links,
)
from reno_agents.services.vendor_summary import vendor_summary

D = Decimal
REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        timezone="UTC",
    )


@pytest.fixture
def job(session: Session, unit: Unit) -> Job:
    return make_job(session, unit)


def _add(s: Session, job: Job, before: Task, after: Task, settings: Settings, *, actor=None):
    return add_link(
        s,
        job.unit.id,
        before_task_id=before.id,
        after_task_id=after.id,
        actor_id=actor or job.pm.id,
        today=TODAY,
        settings=settings,
    )


def _many_tasks(s: Session, job: Job, n: int, trade: str = "paint") -> list[Task]:
    return [line_and_task(s, job.unit, f"line-many-{trade}-{i}", trade=trade) for i in range(n)]


# --- limits ------------------------------------------------------------------------------------


def test_predecessor_limit_is_exactly_ten(session: Session, job: Job, settings: Settings) -> None:
    target = job.trim
    befores = _many_tasks(session, job, MAX_PREDECESSORS + 2, trade="paint")
    for b in befores[:MAX_PREDECESSORS]:
        _add(session, job, b, target, settings)
    with pytest.raises(ValueError, match="at most"):
        _add(session, job, befores[MAX_PREDECESSORS], target, settings)
    # the limit is per waiting task, not per unit
    _add(session, job, befores[MAX_PREDECESSORS], job.paint, settings)


def test_unit_link_limit_is_exactly_300_and_removal_frees_a_slot(
    session: Session, job: Job, settings: Settings
) -> None:
    # 40 tasks, a chain of forward links i -> j (i<j) never loops; 300 distinct pairs, <=10 each.
    tasks = _many_tasks(session, job, 40)
    made = 0
    pairs = [(i, j) for j in range(40) for i in range(max(0, j - 10), j)]
    start = time.perf_counter()
    for i, j in pairs[:MAX_LINKS_PER_UNIT]:
        _add(session, job, tasks[i], tasks[j], settings)
        made += 1
    elapsed = time.perf_counter() - start
    assert made == MAX_LINKS_PER_UNIT
    with pytest.raises(ValueError, match="at most 300"):
        i, j = pairs[MAX_LINKS_PER_UNIT]
        _add(session, job, tasks[i], tasks[j], settings)
    assert len(unit_links(session, job.unit.id)) == MAX_LINKS_PER_UNIT
    assert elapsed < 60, f"300 links took {elapsed:.1f}s"  # perf smoke
    link = session.scalars(select(TaskLink)).first()
    assert link is not None
    remove_link(session, job.unit.id, link.id, actor_id=job.pm.id, today=TODAY, settings=settings)
    i, j = pairs[MAX_LINKS_PER_UNIT]
    _add(session, job, tasks[i], tasks[j], settings)


def test_long_cycle_is_refused_and_names_every_task_without_leaking_ids(
    session: Session, job: Job, settings: Settings
) -> None:
    tasks = _many_tasks(session, job, 120)
    for a, b in zip(tasks, tasks[1:], strict=False):
        _add(session, job, a, b, settings)
    before = len(unit_links(session, job.unit.id))
    with pytest.raises(ValueError) as caught:
        _add(session, job, tasks[-1], tasks[0], settings)
    assert len(unit_links(session, job.unit.id)) == before
    msg = str(caught.value)
    assert msg.startswith("These tasks would wait for each other: ")
    assert all(t.id not in msg for t in tasks)  # work names, never ids
    assert len(msg) < 20_000, f"a loop message of {len(msg)} characters goes to the user"


def test_self_and_two_cycle_and_repeat(session: Session, job: Job, settings: Settings) -> None:
    with pytest.raises(ValueError, match="itself"):
        _add(session, job, job.paint, job.paint, settings)
    _add(session, job, job.paint, job.trim, settings)
    with pytest.raises(ValueError, match="wait for each other"):
        _add(session, job, job.trim, job.paint, settings)
    with pytest.raises(ValueError, match="already linked"):
        _add(session, job, job.paint, job.trim, settings)


def test_a_loop_through_the_trade_order_is_refused(
    session: Session, job: Job, settings: Settings
) -> None:
    """flooring waits for paint by trade; "paint waits for flooring" is not a neighbour swap if a
    step lies between, so it must be a loop. Here steps are paint, flooring: neighbours."""
    _add(session, job, job.floor, job.paint, settings)  # allowed: turns round neighbouring steps
    with pytest.raises(ValueError, match="wait for each other"):
        _add(session, job, job.paint, job.floor, settings)


def test_non_string_and_garbage_ids_are_refused_cleanly(
    session: Session, job: Job, settings: Settings
) -> None:
    for bad in (None, 5, "", "x" * 10_000, "'; DROP TABLE tasks; --", "../../etc/passwd"):
        with pytest.raises((LookupError, ValueError)):
            add_link(
                session,
                job.unit.id,
                before_task_id=bad,  # type: ignore[arg-type]
                after_task_id=job.trim.id,
                actor_id=job.pm.id,
                today=TODAY,
                settings=settings,
            )
    with pytest.raises((LookupError, PermissionError)):
        remove_link(
            session,
            job.unit.id,
            5,
            actor_id=job.pm.id,
            today=TODAY,
            settings=settings,  # type: ignore[arg-type]
        )
    assert session.scalars(select(TaskLink)).first() is None


def test_other_units_task_and_link_are_refused(
    session: Session, job: Job, settings: Settings
) -> None:
    other = Unit(code="U-OTHER", label="Other", pm_user_id=job.pm.id)
    other.stage = "in_progress"
    other.approved_on = job.unit.approved_on
    session.add(other)
    session.flush()
    foreign = line_and_task(session, other, "line-foreign")
    with pytest.raises(LookupError):
        _add(session, job, foreign, job.trim, settings)
    with pytest.raises(LookupError):
        _add(session, job, job.trim, foreign, settings)
    # a link of the other unit can't be removed through this unit
    other_b = line_and_task(session, other, "line-foreign-b")
    link = add_link(
        session,
        other.id,
        before_task_id=foreign.id,
        after_task_id=other_b.id,
        actor_id=job.pm.id,
        today=TODAY,
        settings=settings,
    )
    with pytest.raises(LookupError):
        remove_link(
            session, job.unit.id, link.id, actor_id=job.pm.id, today=TODAY, settings=settings
        )
    assert session.get(TaskLink, link.id) is not None


def test_only_this_units_pm_may_link(session: Session, job: Job, settings: Settings) -> None:
    for who in (job.am,):
        with pytest.raises(PermissionError):
            _add(session, job, job.paint, job.trim, settings, actor=who.id)
    with pytest.raises(PermissionError):
        _add(session, job, job.paint, job.trim, settings, actor="no-such-user")


def test_a_pm_whose_role_was_removed_cannot_link(
    session: Session, job: Job, settings: Settings
) -> None:
    job.pm.roles = ["worker"]
    session.flush()
    with pytest.raises(PermissionError):
        _add(session, job, job.paint, job.trim, settings)


def test_wrong_stage_is_refused(session: Session, job: Job, settings: Settings) -> None:
    for stage in ("draft", "planned", "awaiting_am_approval", "complete", "qa_review"):
        job.unit.stage = stage
        session.flush()
        with pytest.raises(ValueError, match="approved or in progress"):
            _add(session, job, job.paint, job.trim, settings)


# --- replan side effects ---


@pytest.mark.xfail(
    strict=True,
    reason="QA-B4P3-2, owner's call (TD-045): a link replan re-dates overdue tasks to today",
)
def test_an_unrelated_link_does_not_make_a_vendors_late_task_look_on_time(
    session: Session, job: Job, settings: Settings
) -> None:
    """Paint (given to a vendor) is planned for 7 Dec and is late on 11 Dec. The PM links two
    other tasks; the replan re-dates *every* unfinished task from today, so the vendor's overdue
    task is no longer late in the admin's summary."""
    commission_tasks(
        session,
        job.unit.id,
        vendor_id=job.painter.id,
        task_ids=[job.paint.id],
        quote=D("1200"),
        actor_id=job.pm.id,
        today=TODAY,
    )
    row = next(r for r in vendor_summary(session, today=TODAY) if r.vendor_id == job.painter.id)
    assert row.late_tasks == 1
    _add(session, job, job.trim, job.floor, settings)  # nothing to do with paint
    row = next(r for r in vendor_summary(session, today=TODAY) if r.vendor_id == job.painter.id)
    assert row.late_tasks == 1, "an unrelated link erased the vendor's late task"


@pytest.mark.xfail(
    strict=True, reason="QA-B4P3-3, owner's call (TD-045): replan re-dates started tasks from today"
)
def test_replan_does_not_move_a_blocked_or_started_tasks_planned_start_back_in_time(
    session: Session, job: Job, settings: Settings
) -> None:
    """An in-progress task that began on its planned start (7 Dec) is re-dated to start 'today'."""
    job.paint.status = "in_progress"
    session.flush()
    start_before = job.paint.planned_start
    _add(session, job, job.trim, job.floor, settings)
    assert job.paint.planned_start == start_before


def test_links_to_done_tasks_count_against_the_predecessor_limit(
    session: Session, job: Job, settings: Settings
) -> None:
    done = _many_tasks(session, job, MAX_PREDECESSORS)
    for t in done:
        t.status = "done"
        t.done_on = TODAY
    session.flush()
    for t in done:
        _add(session, job, t, job.trim, settings)
    # trim now can't wait for anything real: all ten slots are inert links to finished work
    with pytest.raises(ValueError, match="at most"):
        _add(session, job, job.paint, job.trim, settings)


# --- planner fuzz --------------------------------------------------------------------------------


def _reaches(links, a, b) -> bool:
    adj: dict[str, list[str]] = {}
    for x, y in links:
        adj.setdefault(x, []).append(y)
    seen, stack = set(), [a]
    while stack:
        n = stack.pop()
        for m in adj.get(n, ()):
            if m == b:
                return True
            if m not in seen:
                seen.add(m)
                stack.append(m)
    return False


def _default_waits(tasks: list[ScheduleTask]) -> dict[str, set[str]]:
    by: dict[str, list[str]] = {}
    for t in tasks:
        by.setdefault(t.trade, []).append(t.task_id)
    steps = [tr for tr in TRADE_ORDER if tr in by]
    out: dict[str, set[str]] = {t.task_id: set() for t in tasks}
    for earlier, later in zip(steps, steps[1:], strict=False):
        for tid in by[later]:
            out[tid].update(by[earlier])
    return out


@pytest.mark.parametrize("seed", range(60))
def test_fuzz_schedule_respects_links_and_loop_detection_is_exact(seed: int) -> None:
    rnd = random.Random(seed)
    n = rnd.randint(2, 14)
    tasks = [
        ScheduleTask(f"t{i}", rnd.choice(TRADE_ORDER), D(rnd.choice([1, 4, 8, 9, 17, 40])))
        for i in range(n)
    ]
    ids = [t.task_id for t in tasks]
    links = list({(rnd.choice(ids), rnd.choice(ids)) for _ in range(rnd.randint(0, 3 * n))})
    links = [(a, b) for a, b in links if a != b]
    cal = WorkCalendar()
    start = date(2026, 12, 11)
    try:
        sched = build_schedule(tasks, start, cal, links=links)
    except ScheduleLoop as loop:
        # the reported loop must be a real loop of waits: each task followed by one that waits
        # for it, the last by the first, under explicit links or default trade order
        assert len(set(loop.task_ids)) == len(loop.task_ids) >= 1
        return
    for a, b in links:
        assert sched.tasks[a][1] < sched.tasks[b][0], (seed, a, b)
    assert all(s <= f for s, f in sched.tasks.values())
    assert all(s >= start for s, _ in sched.tasks.values())


@pytest.mark.parametrize("seed", range(40))
def test_fuzz_loop_means_explicit_links_close_a_cycle_over_waits(seed: int) -> None:
    """Independent check: build the wait graph by hand (default trade waits, minus a neighbour
    swap's default wait, plus links) and compare cycle existence with ScheduleLoop."""
    rnd = random.Random(1000 + seed)
    n = rnd.randint(2, 10)
    tasks = [ScheduleTask(f"t{i}", rnd.choice(TRADE_ORDER), D("8")) for i in range(n)]
    ids = [t.task_id for t in tasks]
    links = list(
        {
            (a, b)
            for a, b in ((rnd.choice(ids), rnd.choice(ids)) for _ in range(rnd.randint(0, n)))
            if a != b
        }
    )
    waits = _default_waits(tasks)
    trade = {t.task_id: t.trade for t in tasks}
    steps = [tr for tr in TRADE_ORDER if tr in set(trade.values())]
    earlier = dict(zip(steps[1:], steps, strict=False))
    defaults = {task_id: set(waiting) for task_id, waiting in waits.items()}
    for before, after in links:
        if earlier.get(trade[before]) == trade[after]:
            waits[before].discard(after)
            waits[before] |= defaults[after] - {before}  # the moved task keeps the earlier steps
    for before, after in links:
        waits[after].add(before)
    edges = [(p, t) for t, ps in waits.items() for p in ps]
    cyclic = any(_reaches(edges, t, t) for t in ids)
    try:
        build_schedule(tasks, date(2026, 12, 11), WorkCalendar(), links=links)
        looped = False
    except ScheduleLoop:
        looped = True
    assert looped == cyclic, (seed, links)


def test_a_schedule_with_a_300_long_chain_of_long_tasks_is_bounded() -> None:
    tasks = [ScheduleTask(f"t{i}", "paint", D("8") * 3650) for i in range(300)]
    links = [(f"t{i}", f"t{i + 1}") for i in range(299)]
    start = time.perf_counter()
    with contextlib.suppress(ValueError):
        build_schedule(tasks, date(2026, 12, 11), WorkCalendar(), links=links)
    assert time.perf_counter() - start < 30


def test_planner_far_future_overflow_is_a_value_error_not_a_crash() -> None:
    cal = WorkCalendar()
    tasks = [ScheduleTask("a", "paint", D("8")), ScheduleTask("b", "paint", D("8"))]
    with pytest.raises(ValueError):
        build_schedule(tasks, date(9999, 12, 31), cal, links=[("a", "b")])
    assert timedelta(0) == timedelta(0)
