"""Purchase order pages: sign, delivery date and the PDF (Task 10)."""

import re
from datetime import timedelta

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pdf_text import pdf_text
from plan_support import (
    TODAY,
    PlannedUnit,
    make_planned_unit,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Activity, PoLine, PurchaseOrder, ScopeLine, Task, Unit, User

pytestmark = pytest.mark.usefixtures("pin_today")


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def approved(
    factory: sessionmaker[Session], web_settings: Settings, pm: User
) -> tuple[PlannedUnit, list[str]]:
    """An approved unit and the ids of its draft POs (one per supplier)."""
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id)
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    with factory() as s:
        ids = [
            po.id
            for po in s.scalars(
                select(PurchaseOrder)
                .where(PurchaseOrder.unit_id == planned.unit_id)
                .order_by(PurchaseOrder.supplier)
            )
        ]
    assert len(ids) >= 2
    return planned, ids


def _po(factory: sessionmaker[Session], po_id: str) -> PurchaseOrder:
    with factory() as s:
        po = s.get(PurchaseOrder, po_id)
        assert po is not None
        return po


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


def test_po_page_shows_supplier_lines_and_status(
    client: TestClient, approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    resp = client.get(f"/units/{planned.unit_id}/pos/{po_ids[0]}")
    assert resp.status_code == 200
    html = resp.text
    assert "Acme Supply" in html
    assert "draft" in html.lower()
    assert re.search(r"PNT-0\d\d|FLR-0\d\d|APL-0\d\d", html)
    assert f"/units/{planned.unit_id}/pos/{po_ids[0]}/pdf" in html
    assert f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign" in html


def test_pm_signs_the_po(
    client: TestClient,
    factory: sessionmaker[Session],
    approved: tuple[PlannedUnit, list[str]],
    pm: User,
) -> None:
    planned, po_ids = approved
    delivery = TODAY + timedelta(days=5)
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign",
        {"expected_delivery": delivery.isoformat()},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{planned.unit_id}/pos/{po_ids[0]}"
    po = _po(factory, po_ids[0])
    assert (po.status, po.signed_by, po.expected_delivery) == ("issued", pm.id, delivery)
    assert _stage(factory, planned.unit_id) == "in_progress"
    with factory() as s:  # the delivery date reaches the tasks of the PO's lines
        line_ids = set(s.scalars(select(PoLine.scope_line_id).where(PoLine.po_id == po_ids[0])))
        tasks = s.scalars(select(Task).where(Task.scope_line_id.in_(line_ids))).all()
        assert tasks and all(t.materials_ready == delivery for t in tasks)


def test_sign_without_a_delivery_date(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    resp = post_form(client, f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign", {})
    assert resp.status_code == 303
    assert _po(factory, po_ids[0]).expected_delivery is None


def test_only_unit_pm_signs_po_403(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    approved: tuple[PlannedUnit, list[str]],
) -> None:
    planned, po_ids = approved
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):  # neither is this unit's PM
        with TestClient(app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = post_form(other, f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign", {})
        assert resp.status_code == status, roles
    assert _po(factory, po_ids[0]).status == "draft"
    assert _stage(factory, planned.unit_id) == "approved"


def test_asset_manager_can_read_but_not_sign(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    approved: tuple[PlannedUnit, list[str]],
) -> None:
    planned, po_ids = approved
    with TestClient(app, follow_redirects=False) as am:
        login_as("asset_manager", on=am)
        page = am.get(f"/units/{planned.unit_id}/pos/{po_ids[0]}")
        assert page.status_code == 200
        assert "/sign" not in page.text
        assert (
            post_form(am, f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign", {}).status_code == 403
        )
        assert am.get(f"/units/{planned.unit_id}/pos/{po_ids[0]}/pdf").status_code == 200
    assert _po(factory, po_ids[0]).status == "draft"


def test_signing_twice_is_409_with_one_effect(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    url = f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign"
    assert post_form(client, url, {}).status_code == 303
    first = _po(factory, po_ids[0])
    again = post_form(client, url, {"expected_delivery": (TODAY + timedelta(days=9)).isoformat()})
    assert again.status_code == 409
    assert "reload" in again.text.lower()
    second = _po(factory, po_ids[0])
    assert (second.signed_at, second.expected_delivery) == (
        first.signed_at,
        first.expected_delivery,
    )


def test_po_of_another_unit_is_404(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    approved: tuple[PlannedUnit, list[str]],
    pm: User,
) -> None:
    planned, po_ids = approved
    other = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code="U-PLAN-2")
    for suffix in ("", "/pdf"):
        assert client.get(f"/units/{other.unit_id}/pos/{po_ids[0]}{suffix}").status_code == 404
    for action in ("sign", "delivery"):
        resp = post_form(client, f"/units/{other.unit_id}/pos/{po_ids[0]}/{action}", {})
        assert resp.status_code == 404
    assert _po(factory, po_ids[0]).status == "draft"
    assert client.get(f"/units/{planned.unit_id}/pos/no-such-po").status_code == 404


def test_delivery_date_on_an_issued_po(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    base = f"/units/{planned.unit_id}/pos/{po_ids[0]}"
    assert post_form(client, f"{base}/sign", {}).status_code == 303
    when = TODAY + timedelta(days=12)
    resp = post_form(client, f"{base}/delivery", {"expected_delivery": when.isoformat()})
    assert resp.status_code == 303
    assert _po(factory, po_ids[0]).expected_delivery == when
    with factory() as s:
        acts = s.scalars(select(Activity).where(Activity.unit_id == planned.unit_id)).all()
        assert any(a.action == "po_delivery_set" for a in acts)


def test_delivery_date_on_a_draft_po_is_refused(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/pos/{po_ids[0]}/delivery",
        {"expected_delivery": (TODAY + timedelta(days=3)).isoformat()},
    )
    assert resp.status_code in (409, 422)
    assert _po(factory, po_ids[0]).expected_delivery is None


@pytest.mark.parametrize(
    "raw",
    ["", "tomorrow", "2026-13-01", "01/12/2026", "9999-12-31", "0001-01-01", "2026-12-01T00:00"],
)
def test_bad_or_absurd_delivery_dates_are_422(
    client: TestClient,
    factory: sessionmaker[Session],
    approved: tuple[PlannedUnit, list[str]],
    raw: str,
) -> None:
    planned, po_ids = approved
    base = f"/units/{planned.unit_id}/pos/{po_ids[0]}"
    assert post_form(client, f"{base}/sign", {}).status_code == 303
    resp = post_form(client, f"{base}/delivery", {"expected_delivery": raw})
    assert resp.status_code == 422
    assert _po(factory, po_ids[0]).expected_delivery is None


def test_a_bad_date_at_signing_changes_nothing(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign",
        {"expected_delivery": "9999-12-31"},
    )
    assert resp.status_code == 422
    assert _po(factory, po_ids[0]).status == "draft"
    assert _stage(factory, planned.unit_id) == "approved"


def test_only_the_unit_pm_sets_the_delivery_date_403(
    app: FastAPI,
    login_as: LoginAs,
    client: TestClient,
    factory: sessionmaker[Session],
    approved: tuple[PlannedUnit, list[str]],
) -> None:
    planned, po_ids = approved
    base = f"/units/{planned.unit_id}/pos/{po_ids[0]}"
    assert post_form(client, f"{base}/sign", {}).status_code == 303
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):
        with TestClient(app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = post_form(other, f"{base}/delivery", {"expected_delivery": TODAY.isoformat()})
        assert resp.status_code == status, roles
    assert _po(factory, po_ids[0]).expected_delivery is None


def test_pdf_endpoint(client: TestClient, approved: tuple[PlannedUnit, list[str]]) -> None:
    planned, po_ids = approved
    resp = client.get(f"/units/{planned.unit_id}/pos/{po_ids[0]}/pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.content.startswith(b"%PDF-")
    assert "filename=" in resp.headers["content-disposition"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    text = pdf_text(resp.content)
    assert "Draft — not issued" in text
    assert "GRASSURN TECH" in text


def test_issued_pdf_has_no_watermark(
    client: TestClient, approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    base = f"/units/{planned.unit_id}/pos/{po_ids[0]}"
    post_form(client, f"{base}/sign", {})
    text = pdf_text(client.get(f"{base}/pdf").content)
    assert "Draft — not issued" not in text
    assert "Issued" in text


def test_po_page_escapes_hostile_text(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    hostile = "<script>alert(1)</script>"
    with factory() as s:
        po = s.get(PurchaseOrder, po_ids[0])
        assert po is not None
        po.supplier = hostile
        for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == planned.unit_id)):
            ln.description = hostile
        s.commit()
    html = client.get(f"/units/{planned.unit_id}/pos/{po_ids[0]}").text
    assert hostile not in html
    assert "&lt;script&gt;" in html
    pdf = client.get(f"/units/{planned.unit_id}/pos/{po_ids[0]}/pdf").content
    assert hostile in pdf_text(pdf)


def test_sign_needs_csrf(client: TestClient, approved: tuple[PlannedUnit, list[str]]) -> None:
    planned, po_ids = approved
    resp = client.post(f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign", data={})
    assert resp.status_code == 403


def test_signing_in_a_unit_not_in_approved_or_progress_is_refused(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.stage = "complete"
        s.commit()
    resp = post_form(client, f"/units/{planned.unit_id}/pos/{po_ids[0]}/sign", {})
    assert resp.status_code in (409, 422)
    assert _po(factory, po_ids[0]).status == "draft"


def test_delivery_date_outside_approved_or_in_progress_is_409(
    client: TestClient, factory: sessionmaker[Session], approved: tuple[PlannedUnit, list[str]]
) -> None:
    planned, po_ids = approved
    base = f"/units/{planned.unit_id}/pos/{po_ids[0]}"
    assert post_form(client, f"{base}/sign", {}).status_code == 303
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.stage = "ready_to_lease"
        s.commit()
    resp = post_form(client, f"{base}/delivery", {"expected_delivery": TODAY.isoformat()})
    assert resp.status_code == 409
    assert _po(factory, po_ids[0]).expected_delivery is None
