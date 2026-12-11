"""The schedule as a graph: "must finish before" links (delivery and oversight §8)."""

import random
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal

import pytest

from reno_agents.calc.schedule import (
    TRADE_ORDER,
    Schedule,
    ScheduleLoop,
    ScheduleTask,
    WorkCalendar,
    _duration_days,
    build_schedule,
    project_finish,
)

D = Decimal
START = date(2027, 1, 4)  # a Monday
CAL = WorkCalendar()


def _task(task_id: str, trade: str, hours: str = "8", ready: date | None = None) -> ScheduleTask:
    return ScheduleTask(task_id, trade, D(hours), ready)


def _reference_plan(
    tasks: Sequence[ScheduleTask], start: date, calendar: WorkCalendar, hours_per_day: Decimal
) -> Schedule:
    """The scheduler as it was before links: trade steps in sequence, a step's tasks in parallel.
    Kept here so the new one can be held to exactly its dates."""
    one_day = timedelta(days=1)
    planned: dict[str, tuple[date, date]] = {}
    cursor = calendar.next_workday(start)
    for trade in TRADE_ORDER:
        step = [t for t in tasks if t.trade == trade]
        if not step:
            continue
        step_finish = cursor
        for t in step:
            begin = cursor
            if t.materials_ready is not None:
                begin = max(cursor, calendar.next_workday(t.materials_ready))
            end = calendar.add_working_days(begin, _duration_days(t.hours, hours_per_day))
            planned[t.task_id] = (begin, end)
            step_finish = max(step_finish, end)
        cursor = calendar.next_workday(step_finish + one_day)
    return Schedule(planned, max(end for _, end in planned.values()))


def test_no_links_matches_trade_order_exactly() -> None:
    rnd = random.Random(7)
    for case in range(200):
        tasks = [
            ScheduleTask(
                f"t{i}",
                rnd.choice(TRADE_ORDER),
                D(rnd.randint(1, 40)),
                START + timedelta(days=rnd.randint(0, 30)) if rnd.random() < 0.5 else None,
            )
            for i in range(rnd.randint(1, 12))
        ]
        hours_per_day = rnd.choice([D("8"), D("6"), D("10")])
        today = START + timedelta(days=rnd.randint(0, 20))

        assert build_schedule(tasks, today, CAL, hours_per_day) == _reference_plan(
            tasks, today, CAL, hours_per_day
        ), f"case {case}"


def test_no_links_with_holidays_and_a_short_week_matches_too() -> None:
    cal = WorkCalendar(frozenset({0, 1, 2, 3}), frozenset({date(2027, 1, 6), date(2027, 1, 14)}))
    tasks = [
        _task("a", "demo", "20"),
        _task("b", "paint", "9", date(2027, 1, 13)),
        _task("c", "paint", "3"),
        _task("d", "clean", "1"),
    ]

    assert build_schedule(tasks, START, cal) == _reference_plan(tasks, START, cal, D("8"))


def test_link_within_a_step_serialises() -> None:
    tasks = [_task("a", "paint", "16"), _task("b", "paint", "8")]

    parallel = build_schedule(tasks, START, CAL)
    linked = build_schedule(tasks, START, CAL, links=[("a", "b")])

    assert parallel.tasks == {"a": (START, date(2027, 1, 5)), "b": (START, START)}
    # b waits for a to finish on Tuesday, so starts Wednesday.
    assert linked.tasks == {
        "a": (START, date(2027, 1, 5)),
        "b": (date(2027, 1, 6), date(2027, 1, 6)),
    }
    assert linked.finish == date(2027, 1, 6)


def test_link_across_steps_in_trade_order_changes_nothing() -> None:
    tasks = [_task("p", "paint", "16"), _task("f", "flooring", "8")]

    assert build_schedule(tasks, START, CAL, links=[("p", "f")]) == build_schedule(
        tasks, START, CAL
    )


def test_a_link_adds_a_wait_on_one_task_of_a_step_not_the_whole_step() -> None:
    tasks = [
        _task("demo1", "demo", "8"),
        _task("demo2", "demo", "40"),
        _task("rough", "rough_in", "8"),
    ]

    # By default rough-in waits for both demo tasks (the long one ends Friday).
    plain = build_schedule(tasks, START, CAL)
    assert plain.tasks["rough"][0] == date(2027, 1, 11)
    # A task in the same step as `demo1` can be made to wait for it as well.
    linked = build_schedule(tasks, START, CAL, links=[("demo1", "demo2")])
    assert linked.tasks["demo2"] == (date(2027, 1, 5), date(2027, 1, 11))
    assert linked.tasks["rough"][0] == date(2027, 1, 12)


def test_neighbouring_reversal_paint_after_flooring() -> None:
    tasks = [_task("floor", "flooring", "16"), _task("paint", "paint", "8")]

    schedule = build_schedule(tasks, START, CAL, links=[("floor", "paint")])

    # Flooring first (Mon-Tue), then paint on Wednesday: the default order is turned round.
    assert schedule.tasks == {
        "floor": (START, date(2027, 1, 5)),
        "paint": (date(2027, 1, 6), date(2027, 1, 6)),
    }
    assert schedule.finish == date(2027, 1, 6)


def test_a_task_moved_ahead_of_its_neighbour_still_waits_for_the_steps_before_that_neighbour() -> (
    None
):
    # "Flooring before paint" must not mean "flooring with the demolition".
    tasks = [
        _task("demo", "demo", "40"),
        _task("paint", "paint", "8"),
        _task("floor", "flooring", "8"),
    ]

    schedule = build_schedule(tasks, START, CAL, links=[("floor", "paint")])

    assert schedule.tasks["demo"] == (START, date(2027, 1, 8))
    assert schedule.tasks["floor"] == (date(2027, 1, 11), date(2027, 1, 11))
    assert schedule.tasks["paint"] == (date(2027, 1, 12), date(2027, 1, 12))


def test_reversal_replaces_the_default_edge_between_those_two_tasks_only() -> None:
    tasks = [
        _task("paint1", "paint", "8"),
        _task("paint2", "paint", "40"),
        _task("floor", "flooring", "8"),
    ]

    schedule = build_schedule(tasks, START, CAL, links=[("floor", "paint1")])

    # floor still waits for paint2 (Mon-Fri); paint1 waits for floor.
    assert schedule.tasks["paint2"] == (START, date(2027, 1, 8))
    assert schedule.tasks["floor"] == (date(2027, 1, 11), date(2027, 1, 11))
    assert schedule.tasks["paint1"] == (date(2027, 1, 12), date(2027, 1, 12))


def test_non_neighbouring_reversal_is_a_loop() -> None:
    tasks = [
        _task("paint", "paint"),
        _task("floor", "flooring"),
        _task("fixtures", "fixtures_appliances"),
    ]

    with pytest.raises(ScheduleLoop) as loop:
        build_schedule(tasks, START, CAL, links=[("fixtures", "paint")])

    assert set(loop.value.task_ids) == {"paint", "floor", "fixtures"}
    assert len(loop.value.task_ids) == 3
    assert "would wait for each other" in str(loop.value)


def test_two_links_that_wait_for_each_other_are_a_loop() -> None:
    tasks = [_task("a", "paint"), _task("b", "paint")]

    with pytest.raises(ScheduleLoop) as loop:
        build_schedule(tasks, START, CAL, links=[("a", "b"), ("b", "a")])

    assert set(loop.value.task_ids) == {"a", "b"}


def test_a_task_cannot_wait_for_itself() -> None:
    with pytest.raises(ScheduleLoop) as loop:
        build_schedule([_task("a", "paint")], START, CAL, links=[("a", "a")])

    assert loop.value.task_ids == ("a",)


def test_the_loop_is_reported_in_order() -> None:
    tasks = [_task("a", "paint"), _task("b", "paint"), _task("c", "paint")]

    with pytest.raises(ScheduleLoop) as loop:
        build_schedule(tasks, START, CAL, links=[("a", "b"), ("b", "c"), ("c", "a")])

    ids = loop.value.task_ids
    assert set(ids) == {"a", "b", "c"}
    # Each task is followed by the one that waits for it, round to the first.
    follows = {"a": "b", "b": "c", "c": "a"}
    assert all(follows[x] == y for x, y in zip(ids, ids[1:] + ids[:1], strict=True))


def test_link_to_unknown_id_ignored() -> None:
    tasks = [_task("a", "paint"), _task("b", "flooring")]

    schedule = build_schedule(
        tasks, START, CAL, links=[("done-task", "a"), ("b", "gone"), ("x", "y")]
    )

    assert schedule == build_schedule(tasks, START, CAL)


def test_materials_still_hold_a_task_back() -> None:
    late = date(2027, 1, 20)
    tasks = [_task("a", "paint", "8"), _task("b", "paint", "8", late)]

    schedule = build_schedule(tasks, START, CAL, links=[("a", "b")])

    assert schedule.tasks["b"] == (late, late)


def test_ties_are_broken_by_trade_then_input_order() -> None:
    tasks = [_task("z", "paint"), _task("a", "demo"), _task("m", "paint")]
    links = [("m", "z")]

    first = build_schedule(tasks, START, CAL, links=links)
    second = build_schedule(list(tasks), START, CAL, links=list(links))

    assert first == second
    assert first.tasks["z"][0] > first.tasks["m"][1]


def test_project_finish_follows_the_links() -> None:
    tasks = [_task("floor", "flooring", "16"), _task("paint", "paint", "8")]

    plain = project_finish(tasks, START, START, None, CAL)
    linked = project_finish(tasks, START, START, None, CAL, links=[("floor", "paint")])

    assert plain == date(2027, 1, 6)  # paint Monday, flooring Tuesday and Wednesday
    assert linked == date(2027, 1, 6)
    assert project_finish([], START, START, date(2027, 1, 1), CAL, links=[("a", "b")]) == date(
        2027, 1, 1
    )


def test_a_loop_in_project_finish_is_a_value_error() -> None:
    tasks = [_task("a", "paint"), _task("b", "paint")]

    with pytest.raises(ValueError, match="would wait for each other"):
        project_finish(tasks, START, START, None, CAL, links=[("a", "b"), ("b", "a")])
