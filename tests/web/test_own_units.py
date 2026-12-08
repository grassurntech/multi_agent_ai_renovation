"""Lists and figures cover only your units (design: unit-assignment)."""

import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

import pytest
from assign_support import assign, put
from conftest import LoginAs, login
from fastapi.testclient import TestClient
from qa_support import make_qa_unit
from seed_units import add_approval, add_baseline, add_line, add_unit
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import PurchaseOrder, User
from reno_agents.timeutil import local_today

MakeUser = Callable[..., User]
Factory = sessionmaker[Session]

_STAGE_COUNT = re.compile(r'data-stage="([a-z_]+)" data-count="(\d+)"')
_ROW_CODE = re.compile(r'data-unit-code="([^"]+)"')
_FIGURE = re.compile(r"<dt>([^<]+)</dt><dd[^>]*>([^<]+)</dd>")
EMPTY = "No units are assigned to you yet."


def _seed(factory: Factory, settings: Settings, code: str, pm: User, budget: str) -> None:
    """One in-progress unit of ``pm``'s with a budget, an approval and a draft PO, and one unit
    of theirs in QA review with a pending report."""
    unit = add_unit(factory, f"{code}-1", stage="in_progress", pm_user_id=pm.id)
    add_baseline(factory, unit, budget=budget, finish=local_today(settings) + timedelta(days=20))
    add_line(factory, unit, total=budget, status="approved")
    add_approval(factory, unit)
    with factory() as s:
        s.add(PurchaseOrder(unit_id=unit, supplier="S", status="draft", total=Decimal("1")))
        s.commit()
    make_qa_unit(factory, pm_user_id=pm.id, code=f"{code}-2")


def _page(client: TestClient, user: User, url: str = "/") -> str:
    with TestClient(client.app, follow_redirects=False) as c:
        assert login(c, user.email) == 303
        resp = c.get(url)
    assert resp.status_code == 200, (url, resp.status_code)
    return resp.text


def _counts(html: str) -> dict[str, int]:
    return {stage: int(n) for stage, n in _STAGE_COUNT.findall(html) if int(n)}


def _figures(html: str) -> dict[str, str]:
    return dict(_FIGURE.findall(html))


def _pm_choices(html: str) -> str:
    return html.split('<select id="f-pm"', 1)[1].split("</select>", 1)[0]


def test_each_pm_sees_only_their_own_units_and_figures(
    client: TestClient, factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    pm_a = make_user("pm", email="pm-a@example.com")
    pm_b = make_user("pm", email="pm-b@example.com")
    _seed(factory, web_settings, "AA", pm_a, "1000.00")
    _seed(factory, web_settings, "BB", pm_b, "5000.00")
    add_unit(factory, "CC-1", stage="draft")  # nobody's

    page = _page(client, pm_a)
    assert _ROW_CODE.findall(page) == ["AA-1", "AA-2"]
    assert _counts(page) == {"in_progress": 1, "qa_review": 1}
    figures = _figures(page)
    assert figures["Approved"] == "1,000.00"
    assert (figures["Approvals"], figures["Draft POs"], figures["QA reviews"]) == ("1", "1", "1")
    assert "pm-a" in _pm_choices(page) and "pm-b" not in _pm_choices(page)
    assert "BB-" not in page and "CC-1" not in page

    page = _page(client, make_user("admin"))
    assert _ROW_CODE.findall(page) == ["AA-1", "AA-2", "BB-1", "BB-2", "CC-1"]
    figures = _figures(page)
    assert figures["Approved"] == "6,000.00"
    assert (figures["Approvals"], figures["Draft POs"], figures["QA reviews"]) == ("2", "2", "2")


@pytest.mark.parametrize("role", ["field_inspector", "pm", "asset_manager", "qa_reviewer"])
def test_someone_with_no_units_is_told_so_and_every_nav_page_opens(
    client: TestClient, factory: Factory, make_user: MakeUser, role: str
) -> None:
    add_unit(factory, "NOBODY-1", stage="draft")
    user = make_user(role)
    page = _page(client, user)
    assert EMPTY in page and _ROW_CODE.findall(page) == [] and "NOBODY-1" not in page
    assert _counts(page) == {}
    for url in re.findall(r'<a href="(/[a-z/]*)"', page.split("<main", 1)[0]):
        assert "NOBODY-1" not in _page(client, user, url), url


def test_a_filter_that_matches_nothing_still_says_so(
    client: TestClient, factory: Factory, make_user: MakeUser
) -> None:
    pm = make_user("pm")
    add_unit(factory, "F-1", stage="draft", pm_user_id=pm.id)
    page = _page(client, pm, "/?stage=planned")
    assert "No units match." in page and EMPTY not in page
    admin_page = _page(client, make_user("admin"), "/?stage=planned")
    assert "No units match." in admin_page and EMPTY not in admin_page


def test_the_upload_picker_lists_only_units_you_work_on(
    client: TestClient, factory: Factory, make_user: MakeUser
) -> None:
    both = make_user("pm", "qa_reviewer", "admin")
    mine = add_unit(factory, "PICK-MINE", pm_user_id=both.id)
    reviewing = add_unit(factory, "PICK-REVIEW")
    put(factory, reviewing, qa=both)
    add_unit(factory, "PICK-OTHER")
    page = _page(client, both, "/upload")
    assert f"/upload?unit_id={mine}" in page or "PICK-MINE" in page
    assert "PICK-REVIEW" not in page and "PICK-OTHER" not in page


def test_leasing_page_scope_by_role(
    client: TestClient, factory: Factory, make_user: MakeUser, login_as: LoginAs
) -> None:
    pm = make_user("pm")
    add_unit(factory, "LEASE-MINE", stage="ready_to_lease", pm_user_id=pm.id)
    add_unit(factory, "LEASE-OTHER", stage="ready_to_lease")
    asset = make_user("asset_manager")
    theirs = add_unit(factory, "LEASE-AM", stage="ready_to_lease")
    assign(factory, theirs, asset)

    def codes(user: User) -> list[str]:
        return sorted(set(re.findall(r"LEASE-[A-Z]+", _page(client, user, "/leasing"))))

    everything = ["LEASE-AM", "LEASE-MINE", "LEASE-OTHER"]
    assert codes(make_user("leasing")) == everything
    assert codes(make_user("admin")) == everything
    assert codes(pm) == ["LEASE-MINE"]
    assert codes(asset) == ["LEASE-AM"]
    assert codes(make_user("pm", "leasing")) == everything
