"""The approvals inbox and the asset manager's decisions (Task 10)."""

import re

import pytest
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    PlannedUnit,
    make_planned_unit,
    pending_change_request,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Baseline, PurchaseOrder, Unit, User

pytestmark = pytest.mark.usefixtures("pin_today")


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


def _approval(factory: sessionmaker[Session], unit_id: str, kind: str = "scope") -> Approval:
    with factory() as s:
        return s.scalars(
            select(Approval).where(Approval.unit_id == unit_id, Approval.kind == kind)
        ).one()


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def waiting(
    factory: sessionmaker[Session], web_settings: Settings, pm: User
) -> tuple[PlannedUnit, str]:
    """A unit whose scope (over the threshold) waits for the asset manager."""
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id)
    submit_through_service(factory, web_settings, planned, pm_id=pm.id, odd_estimate="20000")
    return planned, _approval(factory, planned.unit_id).id


@pytest.fixture
def am_client(app: FastAPI, login_as: LoginAs) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    login_as("asset_manager", on=c)
    return c


def test_am_approves_the_scope(
    am_client: TestClient, factory: sessionmaker[Session], waiting: tuple[PlannedUnit, str]
) -> None:
    planned, approval_id = waiting
    resp = post_form(
        am_client, f"/approvals/{approval_id}/decide", {"decision": "approve", "note": "ok"}
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/approvals"
    assert _stage(factory, planned.unit_id) == "approved"
    approval = _approval(factory, planned.unit_id)
    assert approval.decision == "approved"
    assert approval.note == "ok"
    with factory() as s:
        assert s.scalars(
            select(PurchaseOrder).where(PurchaseOrder.unit_id == planned.unit_id)
        ).all()


def test_am_rejects_the_scope_with_a_note(
    am_client: TestClient, factory: sessionmaker[Session], waiting: tuple[PlannedUnit, str]
) -> None:
    planned, approval_id = waiting
    resp = post_form(
        am_client, f"/approvals/{approval_id}/decide", {"decision": "reject", "note": "Too high"}
    )
    assert resp.status_code == 303
    assert _stage(factory, planned.unit_id) == "planned"
    approval = _approval(factory, planned.unit_id)
    assert (approval.decision, approval.note) == ("rejected", "Too high")


def test_am_cannot_approve_own_request_403(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    with TestClient(app, follow_redirects=False) as both:
        user = login_as("pm", "asset_manager", on=both)
        planned = make_planned_unit(factory, web_settings, pm_user_id=user.id)
        submit_through_service(factory, web_settings, planned, pm_id=user.id, odd_estimate="20000")
        approval_id = _approval(factory, planned.unit_id).id
        inbox = both.get("/approvals")
        assert inbox.status_code == 200
        assert approval_id not in inbox.text  # no decide form for their own request
        assert "own request" in inbox.text.lower() or "another asset manager" in inbox.text.lower()
        resp = post_form(both, f"/approvals/{approval_id}/decide", {"decision": "approve"})
    assert resp.status_code == 403
    assert _stage(factory, planned.unit_id) == "awaiting_am_approval"
    assert _approval(factory, planned.unit_id).decision == "pending"


def test_pm_cannot_decide_403(
    client: TestClient, factory: sessionmaker[Session], waiting: tuple[PlannedUnit, str]
) -> None:
    planned, approval_id = waiting
    resp = post_form(client, f"/approvals/{approval_id}/decide", {"decision": "approve"})
    assert resp.status_code == 403
    assert _stage(factory, planned.unit_id) == "awaiting_am_approval"


def test_deciding_twice_is_409_with_one_effect(
    am_client: TestClient,
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    waiting: tuple[PlannedUnit, str],
) -> None:
    planned, approval_id = waiting
    assert (
        post_form(
            am_client, f"/approvals/{approval_id}/decide", {"decision": "approve"}
        ).status_code
        == 303
    )
    with TestClient(app, follow_redirects=False) as second:
        login_as("asset_manager", on=second)
        resp = post_form(second, f"/approvals/{approval_id}/decide", {"decision": "reject"})
    assert resp.status_code == 409
    assert "already" in resp.text.lower()
    assert _stage(factory, planned.unit_id) == "approved"
    assert _approval(factory, planned.unit_id).decision == "approved"


def test_decision_must_be_approve_or_reject(
    am_client: TestClient, factory: sessionmaker[Session], waiting: tuple[PlannedUnit, str]
) -> None:
    planned, approval_id = waiting
    for bad in ("", "maybe", "APPROVE", "approve,reject"):
        resp = post_form(am_client, f"/approvals/{approval_id}/decide", {"decision": bad})
        assert resp.status_code == 422, bad
    assert _approval(factory, planned.unit_id).decision == "pending"


def test_note_is_limited(
    am_client: TestClient, factory: sessionmaker[Session], waiting: tuple[PlannedUnit, str]
) -> None:
    planned, approval_id = waiting
    resp = post_form(
        am_client, f"/approvals/{approval_id}/decide", {"decision": "reject", "note": "x" * 301}
    )
    assert resp.status_code == 422
    assert _approval(factory, planned.unit_id).decision == "pending"


def test_unknown_approval_is_404(am_client: TestClient) -> None:
    resp = post_form(am_client, "/approvals/no-such-id/decide", {"decision": "approve"})
    assert resp.status_code == 404


def test_am_decides_a_change_request(
    am_client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
) -> None:
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id)
    approval_id = pending_change_request(factory, web_settings, planned, pm_id=pm.id)
    inbox = am_client.get("/approvals")
    assert "change request" in inbox.text.lower()
    resp = post_form(
        am_client, f"/approvals/{approval_id}/decide", {"decision": "approve", "note": "fine"}
    )
    assert resp.status_code == 303
    with factory() as s:
        approval = s.get(Approval, approval_id)
        assert approval is not None and approval.decision == "approved"
        assert (
            len(s.scalars(select(Baseline).where(Baseline.unit_id == planned.unit_id)).all()) == 2
        )


def test_am_rejects_a_change_request(
    am_client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
) -> None:
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id)
    approval_id = pending_change_request(factory, web_settings, planned, pm_id=pm.id)
    resp = post_form(
        am_client, f"/approvals/{approval_id}/decide", {"decision": "reject", "note": "no"}
    )
    assert resp.status_code == 303
    with factory() as s:
        approval = s.get(Approval, approval_id)
        assert approval is not None and approval.decision == "rejected"
        assert (
            len(s.scalars(select(Baseline).where(Baseline.unit_id == planned.unit_id)).all()) == 1
        )
    assert _stage(factory, planned.unit_id) == "in_progress"


def test_inbox_shows_each_role_only_its_items(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    with (
        TestClient(app, follow_redirects=False) as pm1,
        TestClient(app, follow_redirects=False) as pm2,
        TestClient(app, follow_redirects=False) as am,
        TestClient(app, follow_redirects=False) as both,
        TestClient(app, follow_redirects=False) as inspector,
    ):
        u1 = login_as("pm", on=pm1)
        u2 = login_as("pm", on=pm2)
        login_as("asset_manager", on=am)
        login_as("pm", "asset_manager", on=both)
        login_as("field_inspector", on=inspector)

        # pm1: approved unit with draft POs. pm2: approved unit with draft POs of its own.
        mine = make_planned_unit(factory, web_settings, pm_user_id=u1.id, code="U-MINE")
        submit_through_service(factory, web_settings, mine, pm_id=u1.id)
        theirs = make_planned_unit(factory, web_settings, pm_user_id=u2.id, code="U-THEIRS")
        submit_through_service(factory, web_settings, theirs, pm_id=u2.id)
        # pm1 also has a scope waiting for the asset manager.
        waiting = make_planned_unit(factory, web_settings, pm_user_id=u1.id, code="U-WAITING")
        submit_through_service(factory, web_settings, waiting, pm_id=u1.id, odd_estimate="20000")

        def po_links(html: str, unit_id: str) -> list[str]:
            return re.findall(rf"/units/{unit_id}/pos/[0-9a-f-]+", html)

        pm1_page = pm1.get("/approvals").text
        assert po_links(pm1_page, mine.unit_id)
        assert not po_links(pm1_page, theirs.unit_id)
        assert "/decide" not in pm1_page  # a PM sees no approval forms
        assert "U-WAITING" not in pm1_page

        pm2_page = pm2.get("/approvals").text
        assert po_links(pm2_page, theirs.unit_id) and not po_links(pm2_page, mine.unit_id)

        am_page = am.get("/approvals").text
        assert "U-WAITING" in am_page and "/decide" in am_page
        assert not po_links(am_page, mine.unit_id)
        assert not po_links(am_page, theirs.unit_id)

        both_page = both.get("/approvals").text
        assert "U-WAITING" in both_page  # asset manager section
        assert not po_links(both_page, mine.unit_id)  # not their unit

        assert inspector.get("/approvals").status_code == 403


def test_inbox_hostile_text_is_escaped(
    am_client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
) -> None:
    planned = make_planned_unit(
        factory, web_settings, pm_user_id=pm.id, label="<img src=x onerror=alert(1)>"
    )
    submit_through_service(factory, web_settings, planned, pm_id=pm.id, odd_estimate="20000")
    html = am_client.get("/approvals").text
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html


def test_empty_inbox_says_so(am_client: TestClient) -> None:
    resp = am_client.get("/approvals")
    assert resp.status_code == 200
    assert "nothing waiting" in resp.text.lower()


def test_decide_needs_csrf(am_client: TestClient, waiting: tuple[PlannedUnit, str]) -> None:
    _, approval_id = waiting
    resp = am_client.post(f"/approvals/{approval_id}/decide", data={"decision": "approve"})
    assert resp.status_code == 403


def test_deciding_a_change_request_twice_is_409_with_one_effect(
    am_client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
) -> None:
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id)
    approval_id = pending_change_request(factory, web_settings, planned, pm_id=pm.id)
    url = f"/approvals/{approval_id}/decide"
    assert post_form(am_client, url, {"decision": "approve"}).status_code == 303
    assert post_form(am_client, url, {"decision": "approve"}).status_code == 409
    with factory() as s:
        assert (
            len(s.scalars(select(Baseline).where(Baseline.unit_id == planned.unit_id)).all()) == 2
        )


def test_pm_inbox_lists_signable_pos_only(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    with TestClient(app, follow_redirects=False) as pm:
        user = login_as("pm", on=pm)
        mine = make_planned_unit(factory, web_settings, pm_user_id=user.id, code="U-MINE")
        submit_through_service(factory, web_settings, mine, pm_id=user.id)
        no_pm = make_planned_unit(factory, web_settings, pm_user_id=user.id, code="U-NOPM")
        submit_through_service(factory, web_settings, no_pm, pm_id=user.id)
        with factory() as s:
            emptied = s.get(Unit, no_pm.unit_id)
            assert emptied is not None
            emptied.pm_user_id = None
            s.commit()
        done = make_planned_unit(factory, web_settings, pm_user_id=user.id, code="U-DONE")
        submit_through_service(factory, web_settings, done, pm_id=user.id)
        with factory() as s:
            unit = s.get(Unit, done.unit_id)
            assert unit is not None
            unit.stage = "ready_to_lease"
            s.commit()
        html = pm.get("/approvals").text
    assert f"/units/{mine.unit_id}/pos/" in html
    assert f"/units/{no_pm.unit_id}/pos/" not in html  # nobody can sign it until a PM is named
    assert f"/units/{done.unit_id}/pos/" not in html  # nothing to sign any more
