"""Reference data every agent service needs: the approved catalog, labor rates and tier rules.

Loaded once per process (the worker builds it at start-up) and passed around read-only.
"""

from dataclasses import dataclass

from reno_agents.config import Settings
from reno_agents.domain.tiers import TierRules, load_tier_rules
from reno_agents.inventory.catalog import Catalog
from reno_agents.inventory.loader import load_inventory, load_labor_rates
from reno_agents.inventory.schema import LaborRate, RowError


@dataclass(frozen=True)
class Reference:
    catalog: Catalog
    labor: dict[str, LaborRate]  # keyed by task_code
    tier_rules: TierRules


class ReferenceError(Exception):
    """The inventory or labor CSV has row errors. Nothing is loaded.

    Shadows the builtin ``ReferenceError`` inside this module only; the name is fixed by the plan.
    """

    def __init__(self, inventory_errors: list[RowError], labor_errors: list[RowError]) -> None:
        self.inventory_errors = list(inventory_errors)
        self.labor_errors = list(labor_errors)
        lines = [_describe("inventory", e) for e in self.inventory_errors]
        lines += [_describe("labor rates", e) for e in self.labor_errors]
        super().__init__("reference data has errors:\n" + "\n".join(lines))

    @property
    def errors(self) -> list[RowError]:
        """Every row error, inventory first."""
        return self.inventory_errors + self.labor_errors


def _describe(source: str, e: RowError) -> str:
    where = f"{source} row {e.row}" + (f", {e.field}" if e.field else "")
    return f"  {where}: {e.message}"


def load_reference(settings: Settings) -> Reference:
    """Load the CSVs and tier rules named in ``settings`` (relative paths join ``base_dir``).

    Raises ``ReferenceError`` if either CSV has any row error (both files are always checked, so
    one report lists every problem). A bad tier rules file raises ``ValueError`` from
    ``load_tier_rules``; a missing file raises ``OSError``.
    """
    inventory = load_inventory(
        settings.resolve(settings.inventory_csv).read_text(encoding="utf-8"),
        currency=settings.currency,
    )
    labor = load_labor_rates(
        settings.resolve(settings.labor_csv).read_text(encoding="utf-8"), currency=settings.currency
    )
    if inventory.errors or labor.errors:
        raise ReferenceError(inventory.errors, labor.errors)
    return Reference(
        catalog=Catalog(inventory.items),
        labor={rate.task_code: rate for rate in labor.items},
        tier_rules=load_tier_rules(settings.resolve(settings.tier_rules_path)),
    )
