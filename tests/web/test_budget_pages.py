"""The unit budget on the upload and plan pages, and over-budget approvals (batch 3)."""

from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    PlannedUnit,
    make_planned_unit,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    submit_through_service,
)
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Unit, User
from reno_agents.services.planning import set_budget

pytestmark = pytest.mark.usefixtures("pin_today")

LOCKED = "After the scope has been submitted, the budget can only be lowered."


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


def _budget(factory: sessionmaker[Session], unit_id: str) -> Decimal | None:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.budget


def test_pm_sets_budget_on_upload_page(
    client: TestClient, factory: sessionmaker[Session], pm: User
) -> None:
    with factory() as s:
        unit = Unit(code="U-NEW", label="Fresh unit", pm_user_id=pm.id)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    page = client.get(f"/upload?unit_id={unit_id}")
    assert page.status_code == 200
    assert f'action="/units/{unit_id}/budget"' in page.text

    resp = post_form(client, f"/units/{unit_id}/budget", {"budget": "9000", "back": "upload"})

    assert resp.status_code == 303, resp.text[:300]
    assert resp.headers["location"] == f"/upload?unit_id={unit_id}"
    assert _budget(factory, unit_id) == Decimal("9000")
    assert 'value="9000.00"' in client.get(f"/upload?unit_id={unit_id}").text


def test_budget_dollar_commas_parsed_and_blank_clears(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    path = f"/units/{planned.unit_id}/budget"
    resp = post_form(client, path, {"budget": " $12,000 ", "back": "elsewhere"})
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{planned.unit_id}/plan"
    assert _budget(factory, planned.unit_id) == Decimal("12000")

    assert post_form(client, path, {"budget": "  ", "back": "plan"}).status_code == 303
    assert _budget(factory, planned.unit_id) is None


@pytest.mark.parametrize("bad", ["12000.5.5", "-4", "0", "lots", "1e9", "9" * 40])
@pytest.mark.parametrize("back", ["plan", "upload"])
def test_budget_garbage_is_422(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    back: str,
    bad: str,
) -> None:
    resp = post_form(client, f"/units/{planned.unit_id}/budget", {"budget": bad, "back": back})
    assert resp.status_code == 422, resp.text[:300]
    assert "budget-error" in resp.text
    assert _budget(factory, planned.unit_id) is None


def test_budget_tightens_the_limit_shown_on_the_plan(
    client: TestClient, planned: PlannedUnit
) -> None:
    path = f"/units/{planned.unit_id}/budget"
    assert post_form(client, path, {"budget": "1000", "back": "plan"}).status_code == 303
    page = client.get(f"/units/{planned.unit_id}/plan").text
    assert "Over the USD 1,000.00 limit" in page


def test_budget_raise_after_submit_shows_locked_message(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    with factory() as s:
        set_budget(s, planned.unit_id, Decimal("1000"), actor_id=pm.id)
        s.commit()
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    with factory() as s:  # the asset manager sent it back
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.stage = "planned"
        s.commit()

    resp = post_form(client, f"/units/{planned.unit_id}/budget", {"budget": "2000", "back": "plan"})

    assert resp.status_code == 422, resp.text[:300]
    assert LOCKED in resp.text
    assert _budget(factory, planned.unit_id) == Decimal("1000")


def test_inbox_and_plan_page_show_over_budget_by(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    with factory() as s:
        set_budget(s, planned.unit_id, Decimal("3000"), actor_id=pm.id)
        s.commit()
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)  # 3,172.00
    with TestClient(app, follow_redirects=False) as am_client:
        login_as("asset_manager", on=am_client)
        for path in ("/approvals", f"/units/{planned.unit_id}/plan"):
            page = am_client.get(path)
            assert page.status_code == 200
            assert "Over budget by USD 172.00." in page.text, path
        assert (
            f'action="/units/{planned.unit_id}/budget"'
            in am_client.get(f"/units/{planned.unit_id}/plan").text
        )
