"""QA (batch 4, PR 3): property checks on the graph scheduler against an independent model."""

import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

from reno_agents.calc.schedule import (
    TRADE_ORDER,
    ScheduleLoop,
    ScheduleTask,
    WorkCalendar,
    build_schedule,
)

D = Decimal
START = date(2027, 1, 4)
CAL = WorkCalendar(frozenset({0, 1, 2, 3, 4}), frozenset({date(2027, 1, 18)}))
ONE = timedelta(days=1)


def _model_waits(tasks, links):
    """Independent restatement of the rule in the design doc (section 8)."""
    present = [t for t in TRADE_ORDER if any(x.trade == t for x in tasks)]
    prev = {b: a for a, b in zip(present, present[1:], strict=False)}
    trade = {t.task_id: t.trade for t in tasks}
    waits = {t.task_id: set() for t in tasks}
    for t in tasks:
        if t.trade in prev:
            waits[t.task_id] |= {o.task_id for o in tasks if o.trade == prev[t.trade]}
    defaults = {k: set(v) for k, v in waits.items()}
    live = [(a, b) for a, b in links if a in trade and b in trade]
    for a, b in live:  # a must finish before b
        if prev.get(trade[a]) == trade[b]:  # reverses neighbouring steps
            waits[a].discard(b)
            waits[a] |= defaults[b] - {a}  # and keeps the steps before b (review, PR 3)
    for a, b in live:
        waits[b].add(a)
    return waits


def _has_cycle(waits):
    state = {}

    def visit(n):
        state[n] = 1
        for m in waits[n]:
            if state.get(m) == 1 or (m not in state and visit(m)):
                return True
        state[n] = 2
        return False

    return any(n not in state and visit(n) for n in waits)


def _random_case(rnd):
    n = rnd.randint(1, 9)
    tasks = [
        ScheduleTask(
            f"t{i}",
            rnd.choice(TRADE_ORDER),
            D(rnd.randint(1, 30)),
            START + timedelta(days=rnd.randint(0, 25)) if rnd.random() < 0.3 else None,
        )
        for i in range(n)
    ]
    ids = [t.task_id for t in tasks] + ["ghost"]
    links = [(rnd.choice(ids), rnd.choice(ids)) for _ in range(rnd.randint(0, 6))]
    return tasks, links


@pytest.mark.parametrize("seed", range(6))
def test_schedule_matches_an_independent_model(seed: int) -> None:
    rnd = random.Random(seed)
    for _ in range(300):
        tasks, links = _random_case(rnd)
        today = START + timedelta(days=rnd.randint(0, 10))
        waits = _model_waits(tasks, links)
        if _has_cycle(waits):
            with pytest.raises(ScheduleLoop) as caught:
                build_schedule(tasks, today, CAL, links=links)
            loop = list(caught.value.task_ids)
            assert loop, "a loop names its tasks"
            for a, b in zip(loop, loop[1:] + loop[:1], strict=True):
                # each task is followed by one that waits for it
                assert a in waits[b], (loop, waits)
            continue
        plan = build_schedule(tasks, today, CAL, links=links)
        first = CAL.next_workday(today)
        for t in tasks:
            begin, _end = plan.tasks[t.task_id]
            assert begin >= first and CAL.is_workday(begin)
            for p in waits[t.task_id]:
                assert begin > plan.tasks[p][1], (t.task_id, p)
            # ASAP: it starts at the earliest day its waits and materials allow
            lower = first
            if waits[t.task_id]:
                last = max(plan.tasks[p][1] for p in waits[t.task_id])
                lower = max(lower, CAL.next_workday(last + ONE))
            if t.materials_ready:
                lower = max(lower, CAL.next_workday(t.materials_ready))
            assert begin == lower, (t.task_id, begin, lower)
        assert plan.finish == max(e for _, e in plan.tasks.values())
        # Link order and repeats never change the dates.
        shuffled = [*links, *links]
        rnd.shuffle(shuffled)
        assert build_schedule(tasks, today, CAL, links=shuffled) == plan


def test_many_tasks_and_links_stay_fast() -> None:
    """2000 tasks over all trades and 300 links: no quadratic blow-up in the loop search."""
    import time

    tasks = [ScheduleTask(f"t{i}", TRADE_ORDER[i % len(TRADE_ORDER)], D("8")) for i in range(2000)]
    links = [(f"t{i}", f"t{i + 8}") for i in range(300)]
    started = time.monotonic()
    build_schedule(tasks, START, CAL, links=links)
    assert time.monotonic() - started < 10
