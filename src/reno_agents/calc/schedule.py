"""Working-day calendar and trade-ordered schedule (design §5.3).

The clock starts on the approval date. A task waits for the tasks in the nearest earlier trade
step that has tasks (so steps run in sequence and a step's tasks run in parallel), for any task
the PM said must finish before it, and for its materials. Durations are in working days. With
no links the dates are exactly those of the plain trade order.
"""

import heapq
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal

# Trade steps run in this order; tasks within one step run in parallel.
TRADE_ORDER: tuple[str, ...] = (
    "demo",
    "rough_in",
    "repairs",
    "paint",
    "flooring",
    "fixtures_appliances",
    "hardware",
    "clean",
)

# A single task longer than this many working days (about 14 years) is a data error, not a plan.
MAX_TASK_WORKING_DAYS = 3650
_ONE_DAY = timedelta(days=1)


class WorkCalendar:
    """Workdays are ``date.weekday()`` numbers (0 = Monday); holidays are never worked."""

    def __init__(
        self,
        workdays: frozenset[int] = frozenset({0, 1, 2, 3, 4}),
        holidays: frozenset[date] = frozenset(),
    ) -> None:
        if not workdays:
            raise ValueError("a calendar needs at least one workday")
        if any(not 0 <= d <= 6 for d in workdays):
            raise ValueError("workdays must be 0 (Mon) to 6 (Sun)")
        self.workdays = frozenset(workdays)
        self.holidays = frozenset(holidays)

    def is_workday(self, d: date) -> bool:
        return d.weekday() in self.workdays and d not in self.holidays

    def next_workday(self, d: date) -> date:
        """``d`` if it is a workday, else the next one."""
        # Bounded: each holiday can cost at most a week, plus one more week to reach a workday.
        for _ in range(7 * (len(self.holidays) + 1) + 1):
            if self.is_workday(d):
                return d
            d += _ONE_DAY
        raise ValueError("no workday found; check the workdays and holidays settings")

    def add_working_days(self, start: date, days: int) -> date:
        """Finish date of a ``days``-long task starting on ``start`` (which counts as day 1)."""
        if days < 1:
            raise ValueError("a task lasts at least 1 working day")
        if days > MAX_TASK_WORKING_DAYS:
            raise ValueError(f"a task cannot last more than {MAX_TASK_WORKING_DAYS} working days")
        d = self.next_workday(start)
        for _ in range(days - 1):
            d = self.next_workday(d + _ONE_DAY)
        return d

    def working_days_between(self, a: date, b: date) -> int:
        """Number of workdays in ``(a, b]``; negative (``-count in (b, a]``) if ``b < a``."""
        if b < a:
            return -self.working_days_between(b, a)
        span = (b - a).days
        weeks, extra = divmod(span, 7)
        count = weeks * len(self.workdays)
        count += sum((a + timedelta(n)).weekday() in self.workdays for n in range(1, extra + 1))
        count -= sum(1 for h in self.holidays if a < h <= b and h.weekday() in self.workdays)
        return count


class ScheduleLoop(ValueError):
    """Some tasks would wait for each other, so none of them could start.

    ``task_ids`` is the loop in order: each task is followed by the one that waits for it, and
    the last by the first.
    """

    def __init__(self, task_ids: Sequence[str]) -> None:
        self.task_ids = tuple(task_ids)
        super().__init__("These tasks would wait for each other: " + ", ".join(self.task_ids))


@dataclass(frozen=True)
class ScheduleTask:
    task_id: str
    trade: str
    hours: Decimal
    materials_ready: date | None = None


@dataclass(frozen=True)
class Schedule:
    tasks: dict[str, tuple[date, date]]  # task_id -> (start, finish), both inclusive
    finish: date


def _duration_days(hours: Decimal, hours_per_day: Decimal) -> int:
    try:
        days = (hours / hours_per_day).to_integral_value(rounding=ROUND_CEILING)
    except ArithmeticError as exc:  # decimal Overflow / InvalidOperation
        raise ValueError(f"task duration cannot be computed: {exc!r}") from None
    if days > MAX_TASK_WORKING_DAYS:
        raise ValueError(f"a task cannot last more than {MAX_TASK_WORKING_DAYS} working days")
    return max(1, int(days))


def build_schedule(
    tasks: Sequence[ScheduleTask],
    start: date,
    calendar: WorkCalendar,
    hours_per_day: Decimal = Decimal("8"),
    links: Sequence[tuple[str, str]] = (),
) -> Schedule:
    """Plan start/finish for every task, starting no earlier than ``start``.

    ``links`` are ``(before_id, after_id)``: the second task starts after the first finishes. A
    link naming a task that isn't in ``tasks`` (one already done, say) is ignored. A set of links
    that makes tasks wait for each other raises ``ScheduleLoop``.
    """
    if not tasks:
        raise ValueError("a schedule needs at least one task")
    if not hours_per_day.is_finite() or not Decimal("0.01") <= hours_per_day <= 24:
        raise ValueError("hours_per_day must be between 0.01 and 24")
    ids = [t.task_id for t in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task ids must be unique")
    for t in tasks:
        if t.trade not in TRADE_ORDER:
            raise ValueError(f"unknown trade {t.trade!r}; expected one of {', '.join(TRADE_ORDER)}")
        if not t.hours.is_finite() or t.hours < 0:
            raise ValueError(f"task {t.task_id!r} has invalid hours {t.hours}")

    try:
        return _plan(tasks, start, calendar, hours_per_day, links)
    except OverflowError:
        raise ValueError("schedule runs past the last representable date") from None


def _plan(
    tasks: Sequence[ScheduleTask],
    start: date,
    calendar: WorkCalendar,
    hours_per_day: Decimal,
    links: Sequence[tuple[str, str]],
) -> Schedule:
    waits = _waits_for(tasks, links)
    first = calendar.next_workday(start)
    planned: dict[str, tuple[date, date]] = {}
    for t in _in_order(tasks, waits):
        begin = first
        if waits[t.task_id]:
            last_wait = max(planned[p][1] for p in waits[t.task_id])
            begin = max(begin, calendar.next_workday(last_wait + _ONE_DAY))
        if t.materials_ready is not None:
            begin = max(begin, calendar.next_workday(t.materials_ready))
        end = calendar.add_working_days(begin, _duration_days(t.hours, hours_per_day))
        planned[t.task_id] = (begin, end)
    return Schedule(planned, max(end for _, end in planned.values()))


def _waits_for(
    tasks: Sequence[ScheduleTask], links: Sequence[tuple[str, str]]
) -> dict[str, set[str]]:
    """For each task, the tasks it waits for: every task of the nearest earlier trade step that
    has tasks, and the tasks linked before it.

    A link that turns round the order of two neighbouring steps replaces the default wait between
    those two tasks (and only those); the task moved ahead takes over the waits of the task it now
    comes before, so it still follows the steps before that one. Any other link adds a wait, which
    can make a loop.
    """
    by_trade: dict[str, list[str]] = defaultdict(list)
    trade_of: dict[str, str] = {}
    for t in tasks:
        by_trade[t.trade].append(t.task_id)
        trade_of[t.task_id] = t.trade
    steps = [trade for trade in TRADE_ORDER if trade in by_trade]
    earlier_step = dict(zip(steps[1:], steps, strict=False))
    waits: dict[str, set[str]] = {t.task_id: set() for t in tasks}
    for later, earlier in earlier_step.items():
        for task_id in by_trade[later]:
            waits[task_id].update(by_trade[earlier])
    default_waits = {task_id: set(waiting) for task_id, waiting in waits.items()}
    explicit = [(a, b) for a, b in links if a in trade_of and b in trade_of]
    for before, after in explicit:
        if earlier_step.get(trade_of[before]) == trade_of[after]:
            waits[before].discard(after)
            waits[before] |= default_waits[after] - {before}
    for before, after in explicit:
        waits[after].add(before)
    return waits


def _in_order(tasks: Sequence[ScheduleTask], waits: dict[str, set[str]]) -> list[ScheduleTask]:
    """The tasks so that each comes after everything it waits for. Where several could go next,
    the earlier trade and then the earlier input position goes first. ``ScheduleLoop`` if the
    waits go round in a circle."""
    rank = {t.task_id: (TRADE_ORDER.index(t.trade), i) for i, t in enumerate(tasks)}
    by_id = {t.task_id: t for t in tasks}
    open_waits = {task_id: set(w) for task_id, w in waits.items()}
    waiting_here: dict[str, list[str]] = defaultdict(list)
    for task_id, w in waits.items():
        for before in w:
            waiting_here[before].append(task_id)
    ready = [(rank[task_id], task_id) for task_id, w in open_waits.items() if not w]
    heapq.heapify(ready)
    ordered: list[ScheduleTask] = []
    while ready:
        _, task_id = heapq.heappop(ready)
        ordered.append(by_id[task_id])
        for after in waiting_here[task_id]:
            open_waits[after].discard(task_id)
            if not open_waits[after]:
                heapq.heappush(ready, (rank[after], after))
    if len(ordered) < len(tasks):
        stuck = {task_id: w for task_id, w in open_waits.items() if w}
        raise ScheduleLoop(_a_loop(stuck, rank))
    return ordered


def _a_loop(stuck: dict[str, set[str]], rank: dict[str, tuple[int, int]]) -> list[str]:
    """One loop among tasks that all still wait for another: follow what each waits for until a
    task repeats. Listed so each task is followed by the one that waits for it."""
    path = [min(stuck, key=lambda task_id: rank[task_id])]
    seen = {path[0]: 0}
    while True:
        waited_on = min((p for p in stuck[path[-1]] if p in stuck), key=lambda p: rank[p])
        if waited_on in seen:
            return list(reversed(path[seen[waited_on] :]))
        seen[waited_on] = len(path)
        path.append(waited_on)


def project_finish(
    remaining: Sequence[ScheduleTask],
    today: date,
    approval_date: date,
    last_done: date | None,
    calendar: WorkCalendar,
    hours_per_day: Decimal = Decimal("8"),
    links: Sequence[tuple[str, str]] = (),
) -> date:
    """Projected finish: re-run the schedule for unfinished work from today (never before
    approval), following the same links. With nothing left, the finish is the last completed
    day (or today)."""
    if not remaining:
        return last_done or today
    return build_schedule(
        remaining, max(today, approval_date), calendar, hours_per_day, links
    ).finish
