"""Functional QA, user testing batch 4 PR 2: what the asset manager is told, and stale or
repeated submissions.

Tests marked ``BUG`` fail on commit 6375466 and should pass once fixed. Every name is made up.
"""

# ruff: noqa: F811  (the imported ``scene`` fixture is named again by each test that uses it)

import re

from conftest import csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_commissions_web import (  # noqa: F401  (fixtures and helpers)
    D,
    Scene,
    _give,
    _pin_today,
    _post,
    scene,
)

from reno_agents.db.models import Baseline, CostEntry


def _am(app: FastAPI, make_user) -> TestClient:
    am = make_user("asset_manager")
    client = TestClient(app, follow_redirects=False)
    assert login(client, am.email) == 303
    return client


def _decide(am: TestClient, approval_id: str | None, decision: str = "approve"):
    return am.post(
        f"/approvals/{approval_id}/decide",
        data={"decision": decision, "csrf_token": csrf(am)},
    )


def _revise(client: TestClient, scene: Scene, commission_id: str, quote):
    return _post(
        client,
        f"/units/{scene.unit_id}/commissions/{commission_id}/revise",
        {"quote": str(quote), "task_id": scene.tasks},
    )


def _latest_budget(scene: Scene):
    with scene.factory() as s:
        return max(s.scalars(select(Baseline)), key=lambda b: b.version).approved_budget


def test_BUG_inbox_states_the_amount_approval_will_really_add(
    app: FastAPI, client: TestClient, scene: Scene, make_user
) -> None:
    """A quote approved 300 over plan is revised up by another 100. The inbox says "Quote over
    plan by 400. Approving adds that to the approved budget", but approving adds 100."""
    plan = scene.planned_for_both
    _give(client, scene, str(plan + 300))
    am = _am(app, make_user)
    [first] = scene.commissions()
    assert _decide(am, first.approval_id).status_code == 303
    assert _revise(client, scene, first.id, plan + 400).status_code == 303
    pending = next(c for c in scene.commissions() if c.status == "pending")

    inbox = am.get("/approvals").text
    before = _latest_budget(scene)
    assert _decide(am, pending.approval_id).status_code == 303
    added = _latest_budget(scene) - before

    assert added == D("100")
    told = re.search(r"Quote over plan by \w+ ([\d,.]+)\. Approving adds that", inbox)
    assert told is None or D(told.group(1).replace(",", "")) == added, told.group(0)


def test_BUG_unit_page_does_not_call_the_plan_cost_the_previous_total(
    client: TestClient, scene: Scene
) -> None:
    """The approvals table prints "(was <plan cost>)" for a vendor quote: the quote never was
    that amount."""
    _give(client, scene, str(scene.planned_for_both + 100))

    page = client.get(f"/units/{scene.unit_id}").text
    section = page[page.index('id="sec-approvals"') :]
    section = section[: section.index("</section>")]

    assert "vendor quote" in section
    assert "(was " not in section


def test_a_stale_change_form_is_refused(client: TestClient, scene: Scene) -> None:
    _give(client, scene, "100")
    [first] = scene.commissions()
    assert _revise(client, scene, first.id, 90).status_code == 303

    stale = _revise(client, scene, first.id, 80)

    assert stale.status_code == 422
    assert "no longer open" in stale.text
    assert sorted(c.status for c in scene.commissions()) == ["committed", "superseded"]


def test_a_double_submitted_invoice_is_recorded_once(client: TestClient, scene: Scene) -> None:
    _give(client, scene, "100")
    [given] = scene.commissions()
    url = f"/units/{scene.unit_id}/commissions/{given.id}/invoices"
    form = {"invoice_ref": "BP-7", "total": "40"}

    assert _post(client, url, form).status_code == 303
    assert _post(client, url, form).status_code == 422

    with scene.factory() as s:
        assert sum(e.amount for e in s.scalars(select(CostEntry))) == D("40")


def test_no_vendor_chosen_is_422(client: TestClient, scene: Scene) -> None:
    resp = _post(
        client,
        f"/units/{scene.unit_id}/commissions",
        {"vendor_id": "", "quote": "10", "task_id": scene.tasks},
    )

    assert resp.status_code == 422
    assert "Choose a vendor" in resp.text
    assert scene.commissions() == []


def test_a_change_that_takes_another_commissions_task_is_409(
    client: TestClient, scene: Scene
) -> None:
    mine, theirs = scene.tasks
    assert _give(client, scene, "1", tasks=[mine]).status_code == 303
    first_id = scene.commissions()[0].id
    assert _give(client, scene, "1", tasks=[theirs]).status_code == 303

    resp = _revise(client, scene, first_id, 1)  # asks for both tasks

    assert resp.status_code == 409
    assert "Task already has a vendor" in resp.text
    assert [c.status for c in scene.commissions()] == ["committed", "committed"]
