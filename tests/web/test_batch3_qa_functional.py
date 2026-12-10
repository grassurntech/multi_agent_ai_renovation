"""Independent QA of user-testing batch 3 (the plan page): regression tests for bugs found.

Each test states the behaviour the batch 3 design asks for, so it fails until the bug is fixed.
"""

import hashlib
import re
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs, csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    TODAY,
    PlannedUnit,
    make_planned_unit,
    page_tokens,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    reference,
    start_work,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Issue, Media, ScopeLine, Unit, User
from reno_agents.domain.enums import Severity
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services.assessment import edit_issue
from reno_agents.services.coordination import mark_work_complete
from reno_agents.services.planning import ScopeSelection, run_planning, submit_scope
from reno_agents.services.scope_edit import line_history

pytestmark = pytest.mark.usefixtures("pin_today")


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


def _line(factory: sessionmaker[Session], line_id: str) -> ScopeLine:
    with factory() as s:
        line = s.get(ScopeLine, line_id)
        assert line is not None
        return line


def _path(unit_id: str, line_id: str) -> str:
    return f"/units/{unit_id}/plan/lines/{line_id}"


def _after_photo(factory: sessionmaker[Session], unit_id: str, room: str) -> None:
    with factory() as s:
        s.add(
            Media(
                unit_id=unit_id,
                phase="after",
                room=room,
                kind="photo",
                mime="image/jpeg",
                storage_key=f"k-{room}",
                sha256=hashlib.sha256(room.encode()).hexdigest(),
                bytes=1,
            )
        )
        s.commit()


# --- 1. a line's edited room must drive the after-photo check ----------------------------------


def test_completion_asks_for_after_media_in_the_room_the_pm_moved_the_line_to(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
) -> None:
    """Batch 3 lets the PM change a line's room. QA batches lines by ``line.room``, so the
    completion check has to require the after photo in that same room."""
    line_id = planned.lines["paint"]
    fields = panel_fields(factory, line_id, room="Bath 1")
    assert post_form(client, _path(planned.unit_id, line_id), fields).status_code == 303
    assert _line(factory, line_id).room == "Bath 1"

    with factory() as s:
        submit_scope(
            s,
            planned.unit_id,
            ScopeSelection(frozenset({line_id}), {}, {}),
            actor_id=pm.id,
            settings=web_settings,
            ref=reference(web_settings),
            today=TODAY,
        )
        s.commit()
    start_work(factory, planned, pm_id=pm.id)

    # Only the room the issue was first seen in has an after photo; the work is in Bath 1.
    _after_photo(factory, planned.unit_id, "Kitchen")
    with factory() as s, pytest.raises(GuardFailed, match="Bath 1"):
        mark_work_complete(s, planned.unit_id, pm_id=pm.id, today=TODAY)


# --- 2. the tier floor survives an edited line and a re-plan ------------------------------------


def test_a_safety_line_kept_by_a_replan_is_not_submitted_below_high(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
) -> None:
    """Design anti-goal: "a safety or whole-system line ends up below High"."""
    line_id = planned.lines["dish"]  # tier low
    fields = panel_fields(factory, line_id, description="Dishwasher with exposed wiring")
    assert post_form(client, _path(planned.unit_id, line_id), fields).status_code == 303
    issue_id = _line(factory, line_id).issue_id
    assert issue_id

    with factory() as s:  # the inspector raises the issue to a safety hazard
        edit_issue(s, issue_id, actor_id=pm.id, severity=Severity.SAFETY)
        s.commit()
    with factory() as s:
        # every issue of the fixture has this line or its siblings; touch the other issue too,
        # so the re-plan needs no model
        for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == planned.unit_id)):
            line.edited_at = line.created_at
        s.commit()
        run_planning(
            s, planned.unit_id, settings=web_settings, ref=reference(web_settings), today=TODAY
        )
        s.commit()

    included = frozenset({line_id})
    with factory() as s:
        try:
            submit_scope(
                s,
                planned.unit_id,
                ScopeSelection(included, {}, {}),
                actor_id=pm.id,
                settings=web_settings,
                ref=reference(web_settings),
                today=TODAY,
            )
        except ValueError:
            return  # refusing the submit is also correct
        s.commit()
    line = _line(factory, line_id)
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None and issue.severity == "safety"
    assert line.tier == "high", f"a safety line was approved in the {line.tier} tier"


# --- 3. an asset manager can't approve figures they never saw -----------------------------------


def test_deciding_from_an_inbox_older_than_another_managers_edit_is_refused(
    app: FastAPI,
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
    login_as: LoginAs,
    make_user,
) -> None:
    """Design: an awaiting scope "still never changes under them by anyone else"."""
    submit_through_service(factory, web_settings, planned, pm_id=pm.id, odd_estimate="20000")
    with factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one()
        approval_id = approval.id
        seen_total = approval.total

    first = login_as("asset_manager")
    inbox = client.get("/approvals")
    assert f"{seen_total:,.2f}" in inbox.text
    first_form = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', inbox.text))

    second = make_user("asset_manager")
    with TestClient(app, follow_redirects=False) as other:
        assert login(other, second.email) == 303
        line_id = planned.lines["odd"]
        fields = panel_fields(factory, line_id, estimate="900000", included="yes")
        assert post_form(other, _path(planned.unit_id, line_id), fields).status_code == 303

    resp = client.post(
        f"/approvals/{approval_id}/decide",
        data={**first_form, "decision": "approve", "note": "", "csrf_token": csrf(client)},
    )
    with factory() as s:
        approval = s.get(Approval, approval_id)
        assert approval is not None
        assert approval.decision == "pending", (
            f"{first.email} saw {seen_total} and approved {approval.total} "
            f"(HTTP {resp.status_code})"
        )


# --- 4. "over budget by" follows the budget the asset manager set -------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="open Low (batch 3 QA): the banner keeps the budget captured at submission",
)
def test_over_budget_banner_goes_when_the_asset_manager_raises_the_budget(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
    login_as: LoginAs,
) -> None:
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.budget = Decimal("1000.00")
        s.commit()
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)  # 3172.00
    login_as("asset_manager")
    assert "Over budget by USD 2,172.00" in client.get("/approvals").text
    resp = post_form(
        client, f"/units/{planned.unit_id}/budget", {"budget": "50000", "back": "plan"}
    )
    assert resp.status_code == 303
    assert "Over budget by" not in client.get("/approvals").text
    assert "Over budget by" not in client.get(f"/units/{planned.unit_id}/plan").text


# --- 5. a refused panel save must not remove the line's include checkbox ------------------------


def test_refused_htmx_save_does_not_replace_the_card_and_its_include_checkbox(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    """The edit form targets ``#line-<id>`` with ``outerHTML``, and the page swaps 4xx answers.
    The card holds the line's ``include`` checkbox, so an answer without it (or without a
    retarget) deletes the checkbox, and the next Submit leaves the line out."""
    line_id = planned.lines["floor"]
    stale = panel_fields(factory, line_id, description="Replace the floor", line_seen="stale")
    resp = client.post(
        _path(planned.unit_id, line_id),
        data={**stale, "csrf_token": csrf(client)},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 409
    keeps_card = (
        resp.headers.get("HX-Reswap") == "none"
        or "HX-Retarget" in resp.headers
        or f'name="include" value="{line_id}"' in resp.text
    )
    assert keeps_card, f"htmx would replace the whole card with: {resp.text.strip()!r}"


# --- 6. saving one line must not make an out-of-date page current --------------------------------


def test_stale_tab_stays_stale_after_it_saves_an_unrelated_line(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    """Review Focus 1: an older tab is refused and nothing is overwritten. The panel save's
    answer hands the page a fresh ``choices_seen`` although its checkboxes are still old."""
    base = {n: planned.lines[n] for n in ("paint", "trim", "dish", "floor")}
    total_path = f"/units/{planned.unit_id}/plan/_total"
    resp = post_form(  # a known stored selection: the four priced lines
        client,
        total_path,
        {**page_tokens(client, planned.unit_id), "include": list(base.values())},
    )
    assert resp.status_code == 200
    tab_a = page_tokens(client, planned.unit_id)
    tab_a_ticked = list(base.values())

    # Tab B takes the floor out of the scope.
    without_floor = [v for n, v in base.items() if n != "floor"]
    resp = post_form(
        client, total_path, {**page_tokens(client, planned.unit_id), "include": without_floor}
    )
    assert resp.status_code == 200
    assert _line(factory, base["floor"]).included is False

    # Tab A (floor still ticked) saves a different line in place.
    saved = client.post(
        _path(planned.unit_id, base["dish"]),
        data={
            **panel_fields(factory, base["dish"], description="New dishwasher"),
            "choices_seen": tab_a["choices_seen"],  # the old tab sends its own, now behind
            "csrf_token": csrf(client),
        },
        headers={"HX-Request": "true"},
    )
    assert saved.status_code in (200, 204, 409)
    fresh = re.search(r'name="choices_seen" value="([^"]*)"', saved.text)
    if fresh:  # htmx swaps it into tab A's form
        tab_a["choices_seen"] = fresh.group(1)

    resp = post_form(
        client, f"/units/{planned.unit_id}/plan/submit", {**tab_a, "include": tab_a_ticked}
    )
    assert resp.status_code == 409, (
        f"the old tab submitted (HTTP {resp.status_code}) and put the floor back: "
        f"included={_line(factory, base['floor']).included}"
    )


# --- 7. an issue edit must not silently overwrite a room a person chose -------------------------


def test_changing_an_issues_room_does_not_silently_overwrite_a_hand_picked_line_room(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    pm: User,
) -> None:
    """Design anti-goal: "a person's edit is lost without a trace"."""
    line_id = planned.lines["paint"]
    fields = panel_fields(factory, line_id, room="Bath 1")
    assert post_form(client, _path(planned.unit_id, line_id), fields).status_code == 303
    issue_id = _line(factory, line_id).issue_id
    assert issue_id
    with factory() as s:
        edit_issue(s, issue_id, actor_id=pm.id, room="Bedroom 1")
        s.commit()
    with factory() as s:
        traced = [
            row.detail["changes"]["room"]
            for row in line_history(s, line_id)
            if "room" in row.detail.get("changes", {})
        ]
    now = _line(factory, line_id).room
    assert now == "Bath 1" or any(new == now for _, new in traced), (
        f"the PM's room 'Bath 1' became {now!r}; the line's history only has {traced}"
    )


# --- 8. an approved scope from before the migration is not "missing a price" --------------------


def test_an_approved_scope_from_before_the_migration_is_not_reported_as_unpriced(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
) -> None:
    """Migration 0007 leaves ``labor_rate`` NULL, so an old line with no task has no rate."""
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    with factory() as s:  # as the migration leaves a no-task line approved under the old rules
        line = s.get(ScopeLine, planned.lines["odd"])
        assert line is not None and line.status == "approved"
        line.labor_rate = None
        s.commit()
    page = client.get(f"/units/{planned.unit_id}/plan")
    assert page.status_code == 200
    assert "still needs a price" not in page.text
