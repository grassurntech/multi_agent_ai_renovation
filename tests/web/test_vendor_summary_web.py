"""The admin's vendor pages: ``GET /vendors/summary`` and ``GET /vendors/{id}/summary``."""

import re
from datetime import date
from decimal import Decimal

import pytest
from conftest import LoginAs
from fastapi.testclient import TestClient
from seed_units import add_baseline, add_line, add_task, add_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Task, User
from reno_agents.services.commissions import commission_tasks
from reno_agents.services.coordination import record_commission_invoice
from reno_agents.services.vendors import VendorInput, add_vendor

TODAY = date(2026, 12, 11)


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("reno_agents.web.routes.vendors.local_today", lambda settings: TODAY)


def _scene(factory: sessionmaker[Session], pm: User, *, late: bool = True) -> tuple[str, str]:
    """A unit in progress with two tasks, both given to one vendor; returns (unit id, vendor id).
    Their planned finish is the 1st of December, so they are late on the 11th."""
    unit_id = add_unit(factory, "VS-1", stage="in_progress", pm_user_id=pm.id)
    add_baseline(factory, unit_id)
    for description in ("Paint <b>walls</b>", "Paint trim"):
        line = add_line(factory, unit_id, description=description, total="500.00")
        add_task(
            factory,
            unit_id,
            line,
            trade="paint",
            status="blocked" if "trim" in description else "not_started",
        )
    with factory() as s:
        vendor = add_vendor(
            s, VendorInput("Bright Paint Co", ("paint",), "Sam Sample", "", "", ""), actor_id=pm.id
        )
        tasks = list(s.scalars(select(Task.id).where(Task.unit_id == unit_id)))
        given = commission_tasks(
            s, unit_id, vendor_id=vendor.id, task_ids=tasks, quote=Decimal("500"),
            actor_id=pm.id, today=TODAY,
        )  # fmt: skip
        record_commission_invoice(
            s, given.id, invoice_ref="BP-1", total=Decimal("700"), actor_id=pm.id
        )
        s.commit()
        return unit_id, vendor.id


def test_summary_admin_only(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    _, vendor_id = _scene(factory, pm)

    assert client.get("/vendors/summary").status_code == 403
    assert client.get(f"/vendors/{vendor_id}/summary").status_code == 403


@pytest.mark.parametrize("role", ["asset_manager", "leasing", "field_inspector", "qa_reviewer"])
def test_other_roles_are_refused(client: TestClient, login_as: LoginAs, role: str) -> None:
    login_as(role)

    assert client.get("/vendors/summary").status_code == 403


def test_admin_sees_every_vendor_with_the_figures(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], make_user
) -> None:
    pm = make_user("pm")
    _scene(factory, pm)
    with factory() as s:
        add_vendor(s, VendorInput("Quiet Flooring", ("flooring",), "", "", "", ""), actor_id=pm.id)
        s.commit()
    login_as("admin")

    page = client.get("/vendors/summary").text

    row = re.search(r"<tr[^>]*>(?:(?!</tr>).)*Bright Paint Co.*?</tr>", page, re.S)
    assert row
    cells = [
        re.sub(r"<[^>]+>", "", c).strip()
        for c in re.findall(r"<td[^>]*>(.*?)</td>", row.group(0), re.S)
    ]
    # units open, open tasks, late, blocked, committed, invoiced, over quote (with their words)
    assert cells[1:8] == ["1", "2", "2 late", "1 blocked", "500.00", "700.00", "200.00 over"]
    assert page.index("Bright Paint Co") < page.index("Quiet Flooring")  # the one with late tasks
    assert 'href="/vendors"' in page


def test_the_vendor_page_lists_its_work_by_unit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], make_user
) -> None:
    pm = make_user("pm")
    unit_id, vendor_id = _scene(factory, pm)
    login_as("admin")

    page = client.get(f"/vendors/{vendor_id}/summary").text

    assert f'href="/units/{unit_id}"' in page and "VS-1" in page
    assert "Bright Paint Co" in page and "Sam Sample" in page
    assert "committed" in page and "500.00" in page and "200.00 over quote" in page
    assert "Paint trim" in page and "blocked" in page
    assert "Paint <b>walls</b>" not in page and "Paint &lt;b&gt;walls&lt;/b&gt;" in page


def test_an_unknown_vendor_is_404(client: TestClient, login_as: LoginAs) -> None:
    login_as("admin")

    assert client.get("/vendors/no-such-vendor/summary").status_code == 404


def test_the_vendor_list_links_to_the_summary_for_admins_only(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    login_as("admin")
    assert 'href="/vendors/summary"' in client.get("/vendors").text

    client.cookies.clear()
    login_as("pm")
    assert "/vendors/summary" not in client.get("/vendors").text


def test_with_no_vendors_it_says_so(client: TestClient, login_as: LoginAs) -> None:
    login_as("admin")

    assert "No vendors yet" in client.get("/vendors/summary").text
