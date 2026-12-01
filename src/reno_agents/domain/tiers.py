"""Editable tier rules (``config/tier_rules.toml``) and the severity floor."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from reno_agents.domain.enums import Severity, Tier

# Higher number = higher impact.
_IMPACT = {Tier.LOW: 0, Tier.MEDIUM: 1, Tier.HIGH: 2}

# Non-negotiable: these severities are always high tier. The TOML can only raise other floors.
_HARD_FLOOR: Mapping[Severity, Tier] = MappingProxyType(
    {Severity.SYSTEM_LEVEL: Tier.HIGH, Severity.SAFETY: Tier.HIGH}
)


@dataclass(frozen=True)
class TierRule:
    tier: Tier
    description: str
    examples: tuple[str, ...]


@dataclass(frozen=True)
class TierRules:
    rules: Mapping[Tier, TierRule]
    severity_floor: Mapping[Severity, Tier]

    def __post_init__(self) -> None:
        # Immutable after load: callers cannot pop or lower a floor on a shared instance.
        object.__setattr__(self, "rules", MappingProxyType(dict(self.rules)))
        object.__setattr__(self, "severity_floor", MappingProxyType(dict(self.severity_floor)))


def _enum(kind: type[Tier] | type[Severity], value: Any, where: str) -> Any:
    try:
        return kind(value)
    except ValueError:
        allowed = ", ".join(m.value for m in kind)
        raise ValueError(f"{where}: {value!r} is not one of {allowed}") from None


def load_tier_rules(path: Path) -> TierRules:
    """Read and validate a tier rules TOML file. Raises ``ValueError`` on any problem."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))  # TOMLDecodeError is a ValueError
    tiers_raw = data.get("tiers")
    if not isinstance(tiers_raw, dict):
        raise ValueError("tier rules need a [tiers] table")

    rules: dict[Tier, TierRule] = {}
    for name, body in tiers_raw.items():
        tier = _enum(Tier, name, "tiers")
        if not isinstance(body, dict):
            raise ValueError(f"tiers.{name} must be a table")
        description = body.get("description")
        examples = body.get("examples", [])
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"tiers.{name}.description must be non-empty text")
        if not isinstance(examples, list) or not all(isinstance(e, str) for e in examples):
            raise ValueError(f"tiers.{name}.examples must be a list of text")
        rules[tier] = TierRule(tier, description.strip(), tuple(examples))
    missing = [t.value for t in Tier if t not in rules]
    if missing:
        raise ValueError(f"tier rules are missing tiers: {', '.join(missing)}")

    floor_raw = data.get("severity_floor", {})
    if not isinstance(floor_raw, dict):
        raise ValueError("[severity_floor] must be a table")
    floor = {
        _enum(Severity, sev, "severity_floor"): _enum(Tier, tier, f"severity_floor.{sev}")
        for sev, tier in floor_raw.items()
    }
    for severity, hard in _HARD_FLOOR.items():
        current = floor.get(severity)
        if current is None or _IMPACT[current] < _IMPACT[hard]:
            floor[severity] = hard
    return TierRules(rules, floor)


def _normalise(kind: type[Tier] | type[Severity], value: Any, where: str) -> Any:
    # Model output may vary in case, spaces or hyphens ("System-Level"); anything that is still
    # not a known member is refused, so a safety issue can never skip its floor. Only exact
    # members and exact ``str`` are accepted: a str subclass can lie about its own text.
    if isinstance(value, kind):
        return value
    if type(value) is not str:
        raise ValueError(f"{where}: {value!r} is not one of {', '.join(m.value for m in kind)}")
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    return _enum(kind, key, where)


def apply_floor(proposed: Tier | str, severity: Severity | str, rules: TierRules) -> Tier:
    """Raise ``proposed`` to the severity's floor if it is below it; never lower it.

    The safety and system-level floors are fixed in code; ``rules`` can only raise others.
    Raises ``ValueError`` for an unknown tier or severity, or a malformed floor table, rather
    than skipping the floor.
    """
    tier: Tier = _normalise(Tier, proposed, "tier")
    sev: Severity = _normalise(Severity, severity, "severity")
    table = rules.severity_floor
    if not all(type(k) is Severity and type(v) is Tier for k, v in table.items()):
        raise ValueError("severity_floor must map Severity members to Tier members")
    floor = max(
        (f for f in (_HARD_FLOOR.get(sev), table.get(sev)) if f is not None),
        key=_IMPACT.__getitem__,
        default=None,
    )
    if floor is None or _IMPACT[tier] >= _IMPACT[floor]:
        return tier
    return floor


def rules_as_prompt_text(rules: TierRules) -> str:
    """Plain-text tier rules for the Planner prompt."""
    lines = ["Each scope line goes in exactly one tier, by the impact of the issue it fixes."]
    for tier in (Tier.HIGH, Tier.MEDIUM, Tier.LOW):
        rule = rules.rules[tier]
        lines.append(f"{tier.value.capitalize()}: {rule.description}")
        if rule.examples:
            lines.append(f"  Examples: {', '.join(rule.examples)}.")
    for severity, tier in rules.severity_floor.items():
        label = severity.value.replace("_", "-")
        lines.append(f"Issues of severity {label} are always at least {tier.value} tier.")
    return "\n".join(lines)
