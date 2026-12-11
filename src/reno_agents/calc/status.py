"""The unit, timeline and budget status on a unit page (delivery and oversight §3).

There are no thresholds here: something is Late (or Over) for slip, overspend or a blocked task
only when ``calc.alerts.evaluate_unit`` escalated it, so the screen and the daily email agree.
The two date checks (ready-to-lease date, move-in date) are on screen only and send no email.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from reno_agents.calc.alerts import Escalation
from reno_agents.domain.enums import EscalationKind


class Level(StrEnum):
    NOT_STARTED = "not_started"
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    LATE = "late"  # shown as "Over" for the budget


_SEVERITY = (Level.NOT_STARTED, Level.ON_TRACK, Level.AT_RISK, Level.LATE)


@dataclass(frozen=True)
class Reason:
    text: str
    screen_only: bool = False  # True: on screen only, nobody is emailed


@dataclass(frozen=True)
class Status:
    level: Level
    reasons: tuple[Reason, ...] = ()


def unit_status(escalations: Sequence[Escalation], *, blocked: int) -> Status:
    """Late when a blocked task has been escalated; at risk while any task is blocked."""
    if _has(escalations, EscalationKind.BLOCKED):
        level = Level.LATE
    elif blocked > 0:
        level = Level.AT_RISK
    else:
        return Status(Level.ON_TRACK)
    count = "1 task blocked" if blocked == 1 else f"{blocked} tasks blocked"
    return Status(level, (Reason(count),))


def timeline_status(
    escalations: Sequence[Escalation],
    *,
    slip_days: int | None,
    handover: date | None,
    ready_by: date | None,
    move_in_on: date | None,
    ready: bool,
) -> Status:
    """The worst of slip against plan and the two date checks.

    ``slip_days`` is None before the work starts (or when no finish can be worked out). ``handover``
    is the day the unit would reach leasing; the date checks stop once it has (``ready``).
    """
    if slip_days is None:
        return Status(Level.NOT_STARTED)
    found: list[tuple[Level, Reason]] = []
    late = _has(escalations, EscalationKind.SLIP)
    if late or slip_days >= 1:
        level = Level.LATE if late else Level.AT_RISK
        found.append((level, Reason(f"{_days(slip_days)} behind plan")))
    if not ready and handover is not None:
        if ready_by is not None and handover > ready_by:
            text = f"{_days((handover - ready_by).days)} past the ready-to-lease date"
            found.append((Level.LATE, Reason(text, screen_only=True)))
        elif ready_by is not None and handover == ready_by:
            text = "Handover on the ready-to-lease date"
            found.append((Level.AT_RISK, Reason(text, screen_only=True)))
        if move_in_on is not None and handover >= move_in_on:
            found.append((Level.LATE, Reason("Handover after move-in", screen_only=True)))
    level = max((lv for lv, _ in found), key=_SEVERITY.index, default=Level.ON_TRACK)
    return Status(level, tuple(reason for _, reason in found))


def budget_status(
    escalations: Sequence[Escalation], *, approved: Decimal | None, projected: Decimal
) -> Status:
    """Projected spend against the approved budget; not started until there is one."""
    if approved is None:
        return Status(Level.NOT_STARTED)
    if _has(escalations, EscalationKind.OVERSPEND):
        level = Level.LATE
    elif projected > approved:
        level = Level.AT_RISK
    else:
        return Status(Level.ON_TRACK)
    return Status(level, (Reason(f"Projected spend {projected - approved:,.2f} over approved"),))


def _has(escalations: Sequence[Escalation], kind: EscalationKind) -> bool:
    return any(e.kind is kind for e in escalations)


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"
