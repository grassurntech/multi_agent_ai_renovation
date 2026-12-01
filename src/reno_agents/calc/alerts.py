"""Escalation rules and dedup (design §5.3).

A unit is escalated to its PM when its projected finish slips more than ``slip_alert_days``
calendar days past plan, projected spend exceeds the approved budget by more than
``overspend_alert_pct``, or a task has been blocked more than ``blocked_alert_days`` days.
The same escalation is re-sent only when it gets worse, so PMs do not learn to ignore alerts:

- slip / overspend are keyed per unit and re-sent when the magnitude grows. When an approved
  change request re-baselines the plan, the caller clears the unit's sent slip/overspend entries.
- blocked is keyed per blocking episode (task id + date it became blocked) and sent once per
  episode: a task blocked again later is a new escalation, a task still blocked is not re-sent.
- spend against a zero approved budget has no percentage; it is an overspend keyed
  ``"zero_budget"`` whose magnitude is the projected spend, re-sent when the spend grows.

Unit and task ids are compared trimmed and case-folded, so ``"U1 "`` and ``"u1"`` dedup together.
The overspend check is exact (``Fraction``), so it never depends on the caller's Decimal context.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from math import ceil

from reno_agents.domain.enums import EscalationKind

UNIT_KEY = "unit"
ZERO_BUDGET_KEY = "zero_budget"
# Money inputs beyond this many digits either side of the point are refused: exact arithmetic on
# them would be slow, and no real budget comes close (DB columns hold 12 integer digits).
_MAX_DIGITS = 60


@dataclass(frozen=True)
class Escalation:
    unit_id: str
    kind: EscalationKind
    key: str  # "unit" for slip / overspend; "<task id>@<blocked since>" for blocked
    magnitude: Decimal  # days for slip / blocked, percent over budget for overspend
    message: str


def evaluate_unit(
    unit_id: str,
    *,
    today: date,
    planned_finish: date,
    projected_finish: date,
    approved_budget: Decimal,
    projected_spend: Decimal,
    blocked_since: Mapping[str, date],
    slip_alert_days: int = 7,
    overspend_alert_pct: Decimal = Decimal("10"),
    blocked_alert_days: int = 2,
) -> list[Escalation]:
    """Every escalation that applies to one unit right now (before dedup)."""
    for name, value in (("approved_budget", approved_budget), ("projected_spend", projected_spend)):
        if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
            raise ValueError(f"{name} must be a finite, non-negative Decimal")
        if value and (value.adjusted() > _MAX_DIGITS or value.as_tuple().exponent < -_MAX_DIGITS):  # type: ignore[operator]
            raise ValueError(f"{name} is out of range")
    if not isinstance(overspend_alert_pct, Decimal) or not overspend_alert_pct.is_finite():
        raise ValueError("overspend_alert_pct must be a finite Decimal")
    unit_id = norm_id(unit_id)
    out: list[Escalation] = []

    slip = (projected_finish - planned_finish).days
    if slip > slip_alert_days:
        out.append(
            Escalation(
                unit_id,
                EscalationKind.SLIP,
                UNIT_KEY,
                Decimal(slip),
                f"Projected finish {projected_finish.isoformat()} is {slip} days past the "
                f"planned {planned_finish.isoformat()}.",
            )
        )

    if approved_budget > 0:
        over_pct = (
            (Fraction(projected_spend) - Fraction(approved_budget))
            * 100
            / Fraction(approved_budget)
        )
        if over_pct > Fraction(overspend_alert_pct):
            # Shown rounded up to a tenth, so an alert for "more than 10%" never reads 10.0%.
            shown = Decimal(f"{ceil(over_pct * 10)}E-1")
            out.append(
                Escalation(
                    unit_id,
                    EscalationKind.OVERSPEND,
                    UNIT_KEY,
                    shown,
                    f"Projected spend {projected_spend} is {shown}% over the approved budget "
                    f"{approved_budget}.",
                )
            )
    elif projected_spend > 0:
        out.append(
            Escalation(
                unit_id,
                EscalationKind.OVERSPEND,
                ZERO_BUDGET_KEY,
                projected_spend,
                f"Projected spend {projected_spend} against an approved budget of 0.",
            )
        )

    blocked = _norm_blocked(blocked_since)
    for task_id in sorted(blocked):
        days = (today - blocked[task_id]).days
        if days > blocked_alert_days:
            out.append(
                Escalation(
                    unit_id,
                    EscalationKind.BLOCKED,
                    f"{task_id}@{blocked[task_id].isoformat()}",
                    Decimal(days),
                    f"Task {task_id} has been blocked for {days} days.",
                )
            )
    return out


def filter_new(
    candidates: Iterable[Escalation],
    last_sent: Mapping[tuple[str, EscalationKind, str], Decimal],
) -> list[Escalation]:
    """Keep escalations never sent before; re-send slip / overspend only when worse."""
    sent: dict[tuple[str, EscalationKind, str], Decimal] = {}
    for (unit_id, kind, key), magnitude in last_sent.items():
        k = (norm_id(unit_id), EscalationKind(kind), norm_id(key))
        sent[k] = max(magnitude, sent.get(k, magnitude))
    out = []
    for e in candidates:
        previous = sent.get((norm_id(e.unit_id), e.kind, norm_id(e.key)))
        if previous is None or (e.kind is not EscalationKind.BLOCKED and e.magnitude > previous):
            out.append(e)
    return out


def norm_id(value: str) -> str:
    """An id as compared for dedup: trimmed and case-folded."""
    if not isinstance(value, str):
        raise ValueError(f"ids must be strings, got {type(value).__name__}")
    return value.strip().casefold()


def _norm_blocked(blocked_since: Mapping[str, date]) -> dict[str, date]:
    """Normalised task ids; two spellings of one task keep the earlier blocked date."""
    out: dict[str, date] = {}
    for task_id, since in blocked_since.items():
        key = norm_id(task_id)
        out[key] = min(since, out.get(key, since))
    return out
