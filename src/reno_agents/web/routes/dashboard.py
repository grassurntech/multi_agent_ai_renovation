"""The portfolio dashboard: ``GET /``.

It covers the units the user may open (every unit for an admin). Counts by stage, the in-progress
budget and the pending decisions come from the daily run's own figures
(``daily.portfolio_facts``), computed over those units, so an admin's page and the morning email
never disagree. The latest daily summary, a team-wide report, is read and shown for admins only,
as escaped preformatted text. Units are filtered by stage, PM and at-risk, sorted in Python by
code (TD-008) and paged 50 at a time. Admins can also filter for units that need people. From
approval on, each row shows the unit page's three statuses.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse, Response

from reno_agents.calc.status import Status
from reno_agents.config import Settings
from reno_agents.db.models import DailySummary, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.access import visible_units
from reno_agents.services.assignment import missing_people
from reno_agents.services.daily import portfolio_facts
from reno_agents.services.overview import unit_overview
from reno_agents.services.planning import clean_text
from reno_agents.timeutil import local_today
from reno_agents.web.deps import DB, has_role, require_roles
from reno_agents.web.paging import MAX_PAGE, make_pager, page_slice
from reno_agents.web.templating import render
from reno_agents.web.unit_view import StatusLabel, money, stage_title, status_label, user_names

router = APIRouter()

# Every role may open the dashboard except one that holds only "leasing": those users are sent to
# the leasing view. ``require_roles`` lists the roles that may open either page.
UNIT_ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "admin")
UNASSIGNED = "none"
# The stages with an approved plan to judge a unit against.
_WITH_STATUSES = (
    Stage.APPROVED,
    Stage.IN_PROGRESS,
    Stage.COMPLETE,
    Stage.QA_REVIEW,
    Stage.READY_TO_LEASE,
)


@dataclass(frozen=True)
class UnitRow:
    id: str
    code: str
    label: str
    stage: str
    stage_label: str
    pm_name: str | None
    risks: list[str]
    needs_people: bool
    statuses: tuple[Status, Status, Status] | None  # unit, timeline, budget

    @property
    def chips(self) -> list[tuple[str, StatusLabel]]:
        if self.statuses is None:
            return []
        unit, timeline, budget = self.statuses
        return [
            ("Unit", status_label(unit)),
            ("Timeline", status_label(timeline)),
            ("Budget", status_label(budget, budget=True)),
        ]


def _statuses(
    s: Session, unit: Unit, today: date, settings: Settings
) -> tuple[Status, Status, Status] | None:
    if unit.stage not in _WITH_STATUSES:
        return None
    overview = unit_overview(s, unit, today=today, settings=settings)
    return overview.unit, overview.timeline, overview.budget


@router.get("/")
def dashboard(
    request: Request,
    stage: str = Query(default="", max_length=40),
    pm: str = Query(default="", max_length=64),
    at_risk: bool = False,
    needs: bool = False,
    page: int = Query(default=1, ge=1, le=MAX_PAGE),
    user: User = Depends(require_roles(*UNIT_ROLES, "leasing")),
    s: Session = DB,
) -> Response:
    if not any(has_role(user, role) for role in UNIT_ROLES):
        return RedirectResponse("/leasing", status_code=303)
    if stage and stage not in {st.value for st in Stage}:
        raise ValueError("Unknown stage filter")
    settings = request.app.state.settings
    units = visible_units(s, user)
    today = local_today(settings)
    facts = portfolio_facts(s, today, settings, units)
    risks = {u["code"]: list(u["reasons"]) for u in facts["at_risk_units"]}
    admin = has_role(user, "admin")
    short: set[str] = set()  # ids of the units that need people: an admin's job to fill
    if admin:
        users = {u.id: u for u in s.scalars(select(User))}
        short = {u.id for u in units if missing_people(u, users)}
    needs = needs and admin

    shown = [
        u
        for u in units
        if (not stage or u.stage == stage)
        and (not pm or (u.pm_user_id is None if pm == UNASSIGNED else u.pm_user_id == pm))
        and (
            not at_risk
            or (u.stage == Stage.IN_PROGRESS and (clean_text(u.code) or "(no code)") in risks)
        )
        and (not needs or u.id in short)
    ]
    chunk = page_slice(shown, page)
    names = user_names(s, {u.pm_user_id for u in units})
    rows = [
        UnitRow(
            id=u.id,
            code=u.code,
            label=u.label,
            stage=u.stage,
            stage_label=stage_title(u.stage),
            pm_name=names.get(u.pm_user_id) if u.pm_user_id else None,
            risks=risks.get(clean_text(u.code) or "(no code)", [])
            if u.stage == "in_progress"
            else [],
            needs_people=u.id in short,
            statuses=_statuses(s, u, today, settings),
        )
        for u in chunk
    ]
    pm_options = sorted(
        ((uid, name) for uid, name in names.items()), key=lambda option: (option[1], option[0])
    )

    counts = facts["units_by_stage"]
    budget = facts["in_progress_budget"]
    summary = None
    if admin:
        summary = s.scalars(
            select(DailySummary).order_by(DailySummary.run_date.desc()).limit(1)
        ).first()
    wanted = (
        ("stage", stage),
        ("pm", pm),
        ("at_risk", "1" if at_risk else ""),
        ("needs", "1" if needs else ""),
    )
    filters = {k: v for k, v in wanted if v}
    return render(
        request,
        "dashboard/index.html",
        {
            "stage_counts": [
                (st.value, stage_title(st.value), counts.get(st.value, 0)) for st in Stage
            ],
            "budget": {k: money(Decimal(v)) for k, v in budget.items()},
            "pending": facts["decisions_pending"],
            "completed_yesterday": facts["completed_yesterday"],
            "at_risk_count": len(facts["at_risk_units"]),
            "admin": admin,
            "summary": {"run_date": summary.run_date.isoformat(), "body": summary.body}
            if summary
            else None,
            "rows": rows,
            "empty_text": "No units match."
            if units or admin
            else "No units are assigned to you yet.",
            "pager": make_pager("/", filters, page, len(shown)),
            "filters": {"stage": stage, "pm": pm, "at_risk": at_risk, "needs": needs},
            "stages": [(st.value, stage_title(st.value)) for st in Stage],
            "pm_options": pm_options,
            "unassigned": UNASSIGNED,
        },
    )
