"""Quantities, line costs, tier totals and approval rules (design §3, §5.2).

The Planner picks the item and the measured quantity; this module does every number after that.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from reno_agents.calc.money import to_money
from reno_agents.domain.enums import Tier
from reno_agents.inventory.schema import InventoryItem, LaborRate

_HUNDRED = Decimal("100")
_ZERO = Decimal("0")
# A measured quantity above this (sq ft, linear ft, each) is a data error, not a unit.
MAX_MEASURED_QTY = Decimal("10000000")
# A single line estimate above this is a data error (the approval threshold default is 15,000).
MAX_ESTIMATE = Decimal("100000000")


def _check_measured(measured: Decimal) -> None:
    if not isinstance(measured, Decimal) or not measured.is_finite():
        raise ValueError("measured quantity must be a finite Decimal")
    if measured <= 0:
        raise ValueError("measured quantity must be greater than 0")
    if measured > MAX_MEASURED_QTY:
        raise ValueError(f"measured quantity cannot exceed {MAX_MEASURED_QTY}")


class MissingEstimate(Exception):
    """A "procurement needed" line has no PM cost estimate, so it cannot be costed."""


class MissingPrice(Exception):
    """A supply-and-install line has no price, so it cannot be costed."""


class MissingLaborRate(Exception):
    """An install-only line has no labor rate (a rate of 0 typed on purpose counts as one)."""


def _check_amount(amount: Decimal, name: str) -> Decimal:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
        raise ValueError(f"{name} must be a finite, non-negative Decimal")
    if amount > MAX_ESTIMATE:
        raise ValueError(f"{name} cannot exceed {MAX_ESTIMATE}")
    return amount


@dataclass(frozen=True)
class LineCost:
    purchase_qty: int | None  # None for a "procurement needed" line
    materials: Decimal
    labor: Decimal
    total: Decimal


def price_cost(price: Decimal) -> LineCost:
    """A supply-and-install line: one price for materials and labor, stored as materials."""
    materials = to_money(_check_amount(price, "price"))
    return LineCost(None, materials, to_money(_ZERO), materials)


def purchase_quantity(measured: Decimal, coverage_per_unit: Decimal, waste_pct: Decimal) -> int:
    """Purchase units = ceil(measured / coverage * (1 + waste/100)).

    Computed as ``measured * (100 + waste) / (coverage * 100)`` so an exact whole number is not
    nudged over it by a repeating decimal.
    """
    _check_measured(measured)
    if not coverage_per_unit.is_finite() or coverage_per_unit <= 0:
        raise ValueError("coverage_per_unit must be greater than 0")
    if not waste_pct.is_finite() or waste_pct < 0:
        raise ValueError("waste_pct cannot be negative")
    units = measured * (_HUNDRED + waste_pct) / (coverage_per_unit * _HUNDRED)
    return int(units.to_integral_value(rounding=ROUND_CEILING))


def line_cost(
    measured_qty: Decimal,
    item: InventoryItem | None,
    labor: LaborRate | None,
    estimate: Decimal | None = None,
) -> LineCost:
    """Materials + labor for one scope line.

    With an item: materials = purchase units x unit cost. Without one ("procurement needed"),
    the PM's ``estimate`` stands in for materials and is required.
    Labor = rate x measured quantity (rate is per unit of work), or 0 with no labor rate.
    """
    rate = labor.rate if labor is not None else None
    return line_cost_at_rate(measured_qty, item, rate, estimate=estimate)


def line_cost_at_rate(
    measured_qty: Decimal,
    item: InventoryItem | None,
    rate: Decimal | None,
    estimate: Decimal | None = None,
) -> LineCost:
    """``line_cost`` with the labor rate given as a number: the line's own, or the company's."""
    _check_measured(measured_qty)
    if rate is None:
        labor_cost = to_money(_ZERO)
    else:
        labor_cost = to_money(_check_amount(rate, "labor rate") * measured_qty)
    if item is None:
        if estimate is None:
            raise MissingEstimate("a procurement-needed line needs a PM cost estimate")
        materials = to_money(_check_amount(estimate, "estimate"))
        return LineCost(None, materials, labor_cost, to_money(materials + labor_cost))
    try:
        qty = purchase_quantity(measured_qty, item.coverage_per_unit, item.waste_pct)
        materials = to_money(item.unit_cost * qty)
        return LineCost(qty, materials, labor_cost, to_money(materials + labor_cost))
    except ArithmeticError as exc:  # backstop: values validated elsewhere keep this unreachable
        raise ValueError(f"line cost cannot be computed: {exc!r}") from None


def tier_totals(lines: Iterable[tuple[Tier, LineCost]]) -> dict[Tier, Decimal]:
    """Sum of line totals per tier; every tier is present, zero when it has no lines."""
    totals = {tier: _ZERO for tier in (Tier.HIGH, Tier.MEDIUM, Tier.LOW)}
    for tier, cost in lines:
        try:
            key = Tier(tier)
        except ValueError:
            raise ValueError(f"unknown tier {tier!r}") from None
        totals[key] += cost.total
    return {tier: to_money(value) for tier, value in totals.items()}


def needs_asset_manager_approval(total: Decimal, threshold: Decimal) -> bool:
    """Above the threshold needs the asset manager; exactly at it does not."""
    return total > threshold


def approval_limit(threshold: Decimal, budget: Decimal | None) -> Decimal:
    """The total a scope may reach without the asset manager. A unit's budget only tightens it."""
    return threshold if budget is None else min(threshold, budget)


def over_budget(total: Decimal, budget: Decimal | None) -> Decimal | None:
    """How much ``total`` is over the unit's budget, or None when it isn't (or there is none)."""
    if budget is None or total <= budget:
        return None
    return to_money(total - budget)


def change_request_needs_asset_manager(
    original_total: Decimal, new_total: Decimal, threshold: Decimal, pct: Decimal
) -> bool:
    """Re-approval if the new total is over the threshold, or the cumulative increase over the
    originally approved total is more than ``pct`` percent of it."""
    return new_total > threshold or (new_total - original_total) > original_total * pct / _HUNDRED
