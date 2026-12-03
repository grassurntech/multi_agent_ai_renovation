"""The Planner agent: turns a unit's issues into scope lines (design §5.2).

It is tool-free and makes one structured-output call. It sees substitution groups and labor task
codes, never SKUs, prices or suppliers. It picks a group, a task code, a tier and a measured
quantity per line; ``services.planning`` reconciles that answer against the database and the
catalog, then picks the items and computes every cost in code.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from google.adk.agents import LlmAgent
from google.genai import types
from pydantic import BaseModel, Field

from reno_agents.agents.runtime import SAFETY_PREAMBLE, build_model
from reno_agents.calc.costing import MAX_MEASURED_QTY
from reno_agents.db.models import Issue
from reno_agents.domain.enums import Grade, Tier, grade_rank
from reno_agents.domain.errors import RunTooLarge
from reno_agents.domain.tiers import rules_as_prompt_text
from reno_agents.reference import Reference

PLANNER_MAX_CHARS = 200_000  # the whole request: a unit's issues are capped well below this


class PlannerLineOut(BaseModel):
    issue_id: str
    description: str = Field(max_length=300)
    tier: Tier
    substitution_group: str | None
    procurement_note: str | None  # what is needed when no group fits
    task_code: str | None
    # No ``gt=0`` (it becomes ``exclusiveMinimum``, which google-genai refuses to send to Gemini):
    # ``services.planning`` skips a non-positive quantity and the issue gets a placeholder line.
    measured_qty: Decimal = Field(le=MAX_MEASURED_QTY, allow_inf_nan=False)
    qty_unit: str


class PlannerOutput(BaseModel):
    lines: list[PlannerLineOut]


# Plain text with no curly braces: ADK fills {name} placeholders in string instructions.
PLANNER_INSTRUCTION = (
    SAFETY_PREAMBLE
    + "\n\n"
    + "You are the renovation Planner for one rental unit. The message lists the tier rules, the "
    "approved substitution groups (lines starting GROUP), the labor tasks (lines starting TASK) "
    "and the unit's issues (lines starting ISSUE).\n"
    "Write scope lines that fix the issues:\n"
    "- Give every issue at least one line. Use more than one line only when the fix needs "
    "different materials or trades.\n"
    "- issue_id: the ISSUE id exactly as written.\n"
    "- description: a short plain description of the work, at most 300 characters.\n"
    "- tier: high, medium or low, following the tier rules by the impact of the issue.\n"
    "- substitution_group: the GROUP name that fits the material needed, exactly as written. If "
    "no listed group fits, use null and say in procurement_note what has to be bought. Never "
    "invent a group, a product or a brand.\n"
    "- task_code: the TASK code for the labor, exactly as written, or null if no task fits.\n"
    "- measured_qty: the quantity of work, greater than 0, measured in the group's coverage unit "
    "(for example square feet of wall to paint, or 1 for one dishwasher). Use the issue's "
    "quantity when it is given.\n"
    "- qty_unit: the unit of measured_qty, written like the group's coverage unit (sq_ft, "
    "linear_ft, each).\n"
    "Do not give prices, costs, SKUs or suppliers: code chooses the items and computes every "
    "number from the approved inventory."
)


def build_planner_agent(model: str) -> LlmAgent:
    return LlmAgent(
        name="planner",
        model=build_model(model),
        instruction=PLANNER_INSTRUCTION,
        output_schema=PlannerOutput,
        output_key="plan",
    )


def _one_line(text: str) -> str:
    """Keep untrusted text on one message line: no line breaks or column separators."""
    cleaned = "".join(" " if not ch.isprintable() else ch for ch in text).replace("|", "/")
    return " ".join(cleaned.split())


def _qty(value: Decimal) -> str:
    return format(value.normalize(), "f")


def planner_message(issues: Sequence[Issue], ref: Reference, today: date) -> list[types.Part]:
    """The Planner's text-only message: tier rules, groups, labor tasks and the issues.

    Groups and tasks carry names and units only, never SKUs, prices or suppliers.
    """
    group_lines = []
    for name, items in sorted(ref.catalog.groups(today).items(), key=lambda kv: kv[0].casefold()):
        first = items[0]
        grades = sorted({i.grade for i in items}, key=grade_rank)
        group_lines.append(
            f"GROUP {name} | {first.category} | {first.subcategory} | {first.coverage_unit} | "
            + ", ".join(Grade(g).value for g in grades)
        )
    task_lines = [
        f"TASK {code} | {rate.trade} | {rate.unit} | {rate.task_name}"
        for code, rate in sorted(ref.labor.items())
    ]
    issue_lines = []
    for issue in issues:
        qty = issue.confirmed_quantity
        if qty is None:
            qty = issue.est_quantity
        qty_text = (
            f"{_qty(qty)} {_one_line(issue.quantity_unit or '')}".strip()
            if qty is not None
            else "unknown"
        )
        issue_lines.append(
            f"ISSUE {issue.id} | {_one_line(issue.room)} | {_one_line(issue.category)} | "
            f"{_one_line(issue.severity)} | {qty_text} | {_one_line(issue.description)}"
        )
    sections = [
        "TIER RULES\n" + rules_as_prompt_text(ref.tier_rules),
        "SUBSTITUTION GROUPS (name | category | subcategory | coverage unit | grades)\n"
        + "\n".join(group_lines),
        "LABOR TASKS (code | trade | unit | task)\n" + "\n".join(task_lines),
        "ISSUES (id | room | category | severity | quantity | description)\n"
        + ("\n".join(issue_lines) if issue_lines else "none"),
    ]
    size = sum(len(section) for section in sections)
    if size > PLANNER_MAX_CHARS:
        raise RunTooLarge(
            f"the planner request would be {size:,} characters, over the {PLANNER_MAX_CHARS:,} "
            "limit (the unit's issues and the reference lists together): remove issues that no "
            "longer apply, or ask an admin about the reference size"
        )
    return [types.Part(text=section) for section in sections]
