"""QA (functional) tests for unit assignment (design: docs/design-docs/unit-assignment.md).

The ``auto`` tests pin a defect: an automatically approved plan or change stores the PM who
submitted it in ``approvals.decided_by``, so the asset-manager rule counts it. The design says
"A plan that was approved automatically does not count."

The link, name and SQL-variable tests pin smaller defects. The rest cover paths the author's
tests left out: several roles with no matching slot, and the flow after an admin assigns people
to a unit already in review.
"""

import re
import sqlite3
from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from assign_support import put
from conftest import csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    TODAY,
    make_planned_unit,
    reference,
    sample_settings,
    start_work,
    submit_through_service,
)
from qa_support import seed_qa
from seed_units import add_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Job, Unit, User
from reno_agents.services.access import can_see
from reno_agents.services.assignment import set_people
from reno_agents.services.coordination import ChangeLine, submit_change_request
from reno_agents.services.daily import portfolio_facts

MakeUser = Callable[..., User]
Factory = sessionmaker[Session]


def _approvals(factory: Factory, unit_id: str) -> list[tuple[str, str, str | None]]:
    with factory() as s:
        rows = s.scalars(select(Approval).where(Approval.unit_id == unit_id))
        return [(a.kind, a.decision, a.decided_by) for a in rows]


def _replace_pm(factory: Factory, unit_id: str, admin: User, old: User, new: User) -> None:
    with factory() as s:
        set_people(s, unit_id, actor_id=admin.id, changes={"pm": (old.id, new.id)})
        s.commit()


def _sees(factory: Factory, user: User, unit_id: str) -> bool:
    with factory() as s:
        stored = s.get(User, user.id)
        assert stored is not None
        return can_see(s, stored, unit_id)


def test_an_automatically_approved_plan_does_not_keep_its_former_pm_on_the_unit(
    app: FastAPI, factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    admin, new_pm = make_user("admin"), make_user("pm")
    former = make_user("pm", "asset_manager")
    planned = make_planned_unit(factory, web_settings, pm_user_id=former.id)
    submit_through_service(factory, web_settings, planned, pm_id=former.id)
    assert [(k, d) for k, d, _ in _approvals(factory, planned.unit_id)] == [("scope", "auto")]

    _replace_pm(factory, planned.unit_id, admin, former, new_pm)

    with TestClient(app, follow_redirects=False) as client:
        assert login(client, former.email) == 303
        opened = {
            path: client.get(f"/units/{planned.unit_id}{path}").status_code
            for path in ("", "/plan", "/tracking")
        }
    assert opened == {"": 404, "/plan": 404, "/tracking": 404}
    assert not _sees(factory, former, planned.unit_id)


def test_an_automatically_approved_change_does_not_keep_its_former_pm_on_the_unit(
    factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    admin, first, new_pm = make_user("admin"), make_user("pm"), make_user("pm")
    former = make_user("pm", "asset_manager")
    planned = make_planned_unit(factory, web_settings, pm_user_id=first.id)
    submit_through_service(factory, web_settings, planned, pm_id=first.id)
    start_work(factory, planned, pm_id=first.id)
    _replace_pm(factory, planned.unit_id, admin, first, former)
    line = ChangeLine(
        issue_id=None,
        description="Touch up one more wall",
        substitution_group="PAINT-INT-WALL",
        task_code="L-PNT-WALL",
        measured_qty=Decimal("10"),
        qty_unit="sq_ft",
        tier="low",
        estimate=None,
        room="Kitchen",
    )
    with factory() as s:
        approval = submit_change_request(
            s,
            planned.unit_id,
            [line],
            actor_id=former.id,
            settings=web_settings,
            ref=reference(web_settings),
            today=TODAY,
        )
        assert approval.decision == "auto"
        s.commit()

    _replace_pm(factory, planned.unit_id, admin, former, new_pm)

    assert not _sees(factory, former, planned.unit_id)


# --- several roles, no matching slot ------------------------------------------------------------

EVERY_ROLE = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "leasing", "admin")
WORKER_OR_PM_POSTS = (
    "assess",
    "plan",
    "ignore",
    "issues/add",
    "plan/submit",
    "start",
    "complete",
    "invoices",
    "changes",
    "qa/rerun",
)


@pytest.mark.parametrize("action", WORKER_OR_PM_POSTS)
def test_every_role_without_a_slot_still_cannot_act(
    app: FastAPI, factory: Factory, make_user: MakeUser, action: str
) -> None:
    """Admin sees the unit; holding every other role too gives no slot, so nothing may be done."""
    user = make_user(*EVERY_ROLE)
    unit_id = add_unit(factory, "NOSLOT-1", stage="assessed", pm_user_id=make_user("pm").id)
    with TestClient(app, follow_redirects=False) as client:
        assert login(client, user.email) == 303
        data = {"csrf_token": csrf(client)}
        if action == "issues/add":
            data |= {
                "room": "Kitchen",
                "category": "paint",
                "description": "x",
                "severity": "minor",
            }
        if action == "plan/submit":
            data |= {"stage_seen": "assessed", "lines_seen": "x", "choices_seen": "x"}
        resp = client.post(f"/units/{unit_id}/{action}", data=data)
    assert resp.status_code == 403, (action, resp.status_code)


# --- right after the upgrade --------------------------------------------------------------------


def test_a_unit_in_review_with_nobody_moves_on_once_an_admin_assigns(
    app: FastAPI,
    factory: Factory,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("reno_agents.web.routes.qa.local_today", lambda settings: date(2026, 12, 1))
    admin, reviewer = make_user("admin"), make_user("qa_reviewer")
    unit_id = add_unit(factory, "UPG-1")
    world = seed_qa(factory, unit_id, pm_user_id=None, result="passed", report_flags=())
    with TestClient(app, follow_redirects=False) as client:
        assert login(client, reviewer.email) == 303
        assert client.get(f"/units/{unit_id}/qa").status_code == 404
        put(factory, unit_id)  # nothing assigned yet
        with factory() as s:
            set_people(s, unit_id, actor_id=admin.id, changes={"qa": (None, reviewer.id)})
            s.commit()
        assert client.get(f"/units/{unit_id}/qa").status_code == 200
        resp = client.post(
            f"/units/{unit_id}/qa/decide",
            data={
                "csrf_token": csrf(client),
                "report_id": world.report_id,
                "decision": "pass",
                "note": "Checked on site",
            },
        )
    assert resp.status_code == 303, resp.text[:300]
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None and unit.stage == "ready_to_lease"


# --- links and lists --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "roles", [("pm", "qa_reviewer"), ("pm", "admin"), ("qa_reviewer",)], ids="+".join
)
def test_the_job_block_offers_no_link_that_is_refused(
    app: FastAPI, factory: Factory, make_user: MakeUser, roles: tuple[str, ...]
) -> None:
    """A finished assessor run links to the issues page, which now needs the unit's inspector
    or PM. Someone else who may open the unit must not be sent there."""
    viewer = make_user(*roles)
    unit_id = add_unit(factory, "LINK-1", stage="assessed", pm_user_id=make_user("pm").id)
    if "qa_reviewer" in roles:
        put(factory, unit_id, qa=viewer)
    with factory() as s:
        for kind in ("assess_unit", "plan_unit"):
            s.add(Job(kind=kind, unit_id=unit_id, status="done", payload={}))
        s.commit()
    with TestClient(app, follow_redirects=False) as client:
        assert login(client, viewer.email) == 303
        block = client.get(f"/units/{unit_id}/_jobs")
        assert block.status_code == 200
        for href in re.findall(r'href="([^"]+)"', block.text):
            assert client.get(href).status_code == 200, href


@pytest.mark.parametrize(
    ("slot", "role", "pages"),
    [
        ("inspector", "field_inspector", ["issues"]),
        ("pm", "pm", ["issues", "plan"]),
        (None, "admin", ["plan"]),
    ],
)
def test_the_job_block_links_the_pages_the_viewer_may_open(
    app: FastAPI,
    factory: Factory,
    make_user: MakeUser,
    slot: str | None,
    role: str,
    pages: list[str],
) -> None:
    viewer = make_user(role)
    unit_id = add_unit(factory, "LINK-2", stage="assessed")
    if slot:
        put(factory, unit_id, **{slot: viewer})
    with factory() as s:
        for kind in ("assess_unit", "plan_unit"):
            s.add(Job(kind=kind, unit_id=unit_id, status="done", payload={}))
        s.commit()
    with TestClient(app, follow_redirects=False) as client:
        assert login(client, viewer.email) == 303
        block = client.get(f"/units/{unit_id}/_jobs").text
    hrefs = re.findall(r'href="([^"]+)"', block)
    assert sorted(hrefs) == [f"/units/{unit_id}/{page}" for page in pages]


def test_two_people_with_one_name_can_be_told_apart_in_the_people_box(
    app: FastAPI, factory: Factory, make_user: MakeUser
) -> None:
    admin = make_user("admin")
    twins = [make_user("qa_reviewer"), make_user("qa_reviewer")]
    with factory() as s:
        for twin in twins:
            stored = s.get(User, twin.id)
            assert stored is not None
            stored.display_name = "Sam Lee"
        s.commit()
    unit_id = add_unit(factory, "TWIN-1")
    with TestClient(app, follow_redirects=False) as client:
        assert login(client, admin.email) == 303
        page = client.get(f"/units/{unit_id}").text
    texts = [
        re.search(rf'<option value="{twin.id}"[^>]*>(.*?)</option>', page, re.S).group(1)  # type: ignore[union-attr]
        for twin in twins
    ]
    assert texts[0] != texts[1], texts


def test_dashboard_figures_do_not_need_one_sql_variable_per_unit(session: Session) -> None:
    """``portfolio_facts(units=...)`` binds every unit id; SQLite stops at 32,766 variables, so an
    admin's dashboard would fail for good past that. The limit is lowered here to show it."""
    session.add_all(Unit(code=f"V{i:03d}", label="x", stage="ready_to_lease") for i in range(60))
    session.flush()
    units = list(session.scalars(select(Unit)))
    raw = session.connection().connection.dbapi_connection
    assert raw is not None
    before = raw.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 50)
    try:
        portfolio_facts(session, TODAY, sample_settings(), units)
    finally:
        raw.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, before)
