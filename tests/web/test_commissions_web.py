"""Commissions on the tracking page, and vendor quotes in the approvals inbox."""

import re
from decimal import Decimal

import pytest
from conftest import LoginAs, csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from plan_support import PlannedUnit, sample_settings
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import TODAY, in_progress_unit

from reno_agents.db.models import Baseline, Commission, CommissionTask, CostEntry, Task, User
from reno_agents.services.commissions import task_plan_cost
from reno_agents.services.vendors import VendorInput, add_vendor

D = Decimal


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("routes.tracking", "routes.commissions", "routes.approvals", "unit_view"):
        monkeypatch.setattr(
            f"reno_agents.web.{module}.local_today", lambda settings: TODAY, raising=False
        )


class Scene:
    def __init__(
        self, factory: sessionmaker[Session], pm: User, planned: PlannedUnit, vendor_id: str
    ) -> None:
        self.factory = factory
        self.pm = pm
        self.unit_id = planned.unit_id
        self.vendor_id = vendor_id
        with factory() as s:
            tasks = list(s.scalars(select(Task).where(Task.unit_id == self.unit_id)))
            self.plan = {t.id: task_plan_cost(s, t) for t in tasks}
        # The two tasks with the most labor planned, in a stable order.
        self.tasks = sorted(self.plan, key=lambda i: (-self.plan[i], i))[:2]

    @property
    def planned_for_both(self) -> Decimal:
        return sum((self.plan[i] for i in self.tasks), D("0"))

    def commissions(self) -> list[Commission]:
        with self.factory() as s:
            return list(s.scalars(select(Commission).order_by(Commission.created_at)))


@pytest.fixture
def scene(factory: sessionmaker[Session], login_as: LoginAs) -> Scene:
    pm = login_as("pm")
    planned = in_progress_unit(factory, sample_settings(), pm_id=pm.id)
    with factory() as s:
        vendor = add_vendor(
            s, VendorInput("Bright Paint Co", ("paint",), "", "", "", ""), actor_id=pm.id
        )
        s.commit()
        vendor_id = vendor.id
    return Scene(factory, pm, planned, vendor_id)


def _post(client: TestClient, path: str, data: dict[str, object] | None = None) -> Response:
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)})


def _give(client: TestClient, scene: Scene, quote: str, tasks: list[str] | None = None) -> Response:
    return _post(
        client,
        f"/units/{scene.unit_id}/commissions",
        {"vendor_id": scene.vendor_id, "quote": quote, "task_id": tasks or scene.tasks},
    )


def _page(client: TestClient, scene: Scene) -> str:
    resp = client.get(f"/units/{scene.unit_id}/tracking")
    assert resp.status_code == 200
    return resp.text


def test_pm_commissions_two_tasks_from_tracking(client: TestClient, scene: Scene) -> None:
    page = _page(client, scene)
    assert page.count("No vendor") >= 2
    assert 'id="commission-form"' in page
    for task_id in scene.tasks:
        box = re.search(rf'<input[^>]*name="task_id"[^>]*value="{task_id}"[^>]*>', page)
        assert box and 'form="commission-form"' in box.group(0)

    resp = _give(client, scene, str(scene.planned_for_both))

    assert resp.status_code == 303
    assert resp.headers["location"] == (
        f"/units/{scene.unit_id}/tracking?notice=commissioned#h-vendors"
    )
    [given] = scene.commissions()
    assert (given.status, given.quote) == ("committed", scene.planned_for_both)
    with scene.factory() as s:
        assert set(s.scalars(select(CommissionTask.task_id))) == set(scene.tasks)
    page = client.get(resp.headers["location"]).text
    assert "Work given to the vendor." in page
    assert page.count("Vendor: Bright Paint Co") == 2
    for task_id in scene.tasks:  # no longer offered
        assert not re.search(
            rf'name="task_id"[^>]*value="{task_id}"[^>]*form="commission-form"', page
        )


def test_a_quote_over_plan_says_it_is_waiting(client: TestClient, scene: Scene) -> None:
    resp = _give(client, scene, str(scene.planned_for_both + 100))

    assert resp.headers["location"].endswith("?notice=quote_pending#h-vendors")
    page = client.get(resp.headers["location"]).text
    assert "sent to the asset manager" in page
    assert "waiting for approval" in page
    assert "Mark work complete</button>" not in page


def test_dollar_quote_is_read(client: TestClient, scene: Scene) -> None:
    assert _give(client, scene, "$2,400").status_code == 303
    assert scene.commissions()[0].quote == D("2400.00")


@pytest.mark.parametrize("quote", ["2.400,00", "-5", "1000000000000", "", "abc", "$"])
def test_a_bad_quote_is_422_naming_the_field(client: TestClient, scene: Scene, quote: str) -> None:
    resp = _give(client, scene, quote)

    assert resp.status_code == 422
    assert "Quote" in resp.text or "quote" in resp.text
    assert scene.commissions() == []


def test_no_task_ticked_is_422(client: TestClient, scene: Scene) -> None:
    resp = _post(
        client,
        f"/units/{scene.unit_id}/commissions",
        {"vendor_id": scene.vendor_id, "quote": "10"},
    )

    assert resp.status_code == 422
    assert "at least one task" in resp.text


def test_second_tab_commission_is_409(client: TestClient, scene: Scene) -> None:
    assert _give(client, scene, "1").status_code == 303

    again = _give(client, scene, "2", tasks=scene.tasks[:1])

    assert again.status_code == 409
    assert "Task already has a vendor" in again.text
    assert len(scene.commissions()) == 1


def test_another_units_task_or_commission_is_404(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    other = in_progress_unit(factory, sample_settings(), pm_id=scene.pm.id, code="U-TRACK-9")
    with factory() as s:
        theirs = s.scalars(select(Task.id).where(Task.unit_id == other.unit_id)).first()
    assert theirs is not None
    assert _give(client, scene, "1", tasks=[theirs]).status_code == 404

    assert _give(client, scene, "1").status_code == 303
    [given] = scene.commissions()
    base = f"/units/{other.unit_id}/commissions/{given.id}"
    assert _post(client, f"{base}/cancel").status_code == 404
    assert _post(client, f"{base}/revise", {"quote": "2", "task_id": [theirs]}).status_code == 404
    assert _post(client, f"{base}/invoices", {"invoice_ref": "A", "total": "1"}).status_code == 404
    assert [c.status for c in scene.commissions()] == ["committed"]


def test_am_sees_vendor_quote_in_inbox_and_approves(
    app: FastAPI, client: TestClient, scene: Scene, make_user
) -> None:
    _give(client, scene, str(scene.planned_for_both + 100))
    am = make_user("asset_manager")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, am.email) == 303

        inbox = c.get("/approvals").text

        assert "Vendor quote" in inbox
        assert "Bright Paint Co" in inbox
        assert re.search(r"Quote over plan by \w+ 100\.00", inbox)
        assert "first approved at" not in inbox
        [given] = scene.commissions()
        resp = c.post(
            f"/approvals/{given.approval_id}/decide",
            data={"decision": "approve", "csrf_token": csrf(c)},
        )
        assert resp.status_code == 303
        again = c.post(
            f"/approvals/{given.approval_id}/decide",
            data={"decision": "reject", "csrf_token": csrf(c)},
        )
        assert again.status_code == 409
    [given] = scene.commissions()
    assert (given.status, given.budget_raise) == ("committed", D("100.00"))
    with scene.factory() as s:
        versions = sorted(s.scalars(select(Baseline.version)))
    assert versions == [1, 2]


def test_am_sends_a_quote_back(app: FastAPI, client: TestClient, scene: Scene, make_user) -> None:
    _give(client, scene, str(scene.planned_for_both + 100))
    am = make_user("asset_manager")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, am.email) == 303
        [given] = scene.commissions()
        resp = c.post(
            f"/approvals/{given.approval_id}/decide",
            data={"decision": "reject", "csrf_token": csrf(c)},
        )
    assert resp.status_code == 303
    assert [c_.status for c_ in scene.commissions()] == ["rejected"]
    assert "rejected" in _page(client, scene)


def test_pm_changes_the_quote_and_cancels(client: TestClient, scene: Scene) -> None:
    _give(client, scene, str(scene.planned_for_both))
    [first] = scene.commissions()
    page = _page(client, scene)
    assert f'action="/units/{scene.unit_id}/commissions/{first.id}/revise"' in page

    resp = _post(
        client,
        f"/units/{scene.unit_id}/commissions/{first.id}/revise",
        {"quote": "1", "task_id": scene.tasks},
    )

    assert resp.status_code == 303
    old, new = scene.commissions()
    assert (old.status, new.status, new.quote) == ("superseded", "committed", D("1.00"))

    cancelled = _post(client, f"/units/{scene.unit_id}/commissions/{new.id}/cancel")

    assert cancelled.status_code == 303
    assert cancelled.headers["location"].endswith("?notice=commission_cancelled#h-vendors")
    assert [c.status for c in scene.commissions()] == ["superseded", "cancelled"]
    assert "No vendor" in _page(client, scene)


def test_pm_records_an_invoice_and_sees_it_over_the_quote(client: TestClient, scene: Scene) -> None:
    _give(client, scene, "100")
    [given] = scene.commissions()

    resp = _post(
        client,
        f"/units/{scene.unit_id}/commissions/{given.id}/invoices",
        {"invoice_ref": "BP-1", "total": "130.50"},
    )

    assert resp.status_code == 303
    assert resp.headers["location"].endswith("?notice=vendor_invoice#h-vendors")
    with scene.factory() as s:
        entries = list(s.scalars(select(CostEntry).where(CostEntry.commission_id == given.id)))
    assert sum(e.amount for e in entries) == D("130.50")
    assert "30.50 over quote" in _page(client, scene)
    unit_page = client.get(f"/units/{scene.unit_id}").text
    assert re.search(r"Invoiced \w+ 30\.50 over quote", unit_page)


@pytest.mark.parametrize("total", ["", "0", "-1", "ten"])
def test_a_bad_invoice_total_is_422(client: TestClient, scene: Scene, total: str) -> None:
    _give(client, scene, "100")
    [given] = scene.commissions()

    resp = _post(
        client,
        f"/units/{scene.unit_id}/commissions/{given.id}/invoices",
        {"invoice_ref": "BP-1", "total": total},
    )

    assert resp.status_code == 422
    assert "Invoice total" in resp.text  # the field is named, whichever rule refused it
    with scene.factory() as s:
        assert list(s.scalars(select(CostEntry))) == []


def test_a_reader_sees_vendors_on_tasks_but_no_forms(
    app: FastAPI, client: TestClient, scene: Scene, make_user
) -> None:
    _give(client, scene, "100")
    admin = make_user("admin")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, admin.email) == 303
        page = c.get(f"/units/{scene.unit_id}/tracking").text

    assert "Vendor: Bright Paint Co" in page
    assert "/commissions" not in page


def test_the_audit_log_names_the_vendor_not_ids(client: TestClient, scene: Scene) -> None:
    _give(client, scene, "100")

    audit = client.get(f"/units/{scene.unit_id}/_audit").text

    assert "Bright Paint Co: quote 100.00" in audit
    for task_id in scene.tasks:
        assert task_id not in audit
