"""Create a unit (Task 9): ``GET /units/new`` and ``POST /units``."""

import pytest
from conftest import LoginAs, csrf
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Activity, Unit
from reno_agents.web.app import include_routes


def _units(factory: sessionmaker[Session]) -> list[Unit]:
    with factory() as s:
        return list(s.scalars(select(Unit).order_by(Unit.code)))


def test_new_unit_form_is_served_not_shadowed_by_a_unit_id_route(
    app: FastAPI, client: TestClient, login_as: LoginAs
) -> None:
    """Task 8 serves ``GET /units/{unit_id}``; ``/units/new`` must still reach this form."""
    shadow = APIRouter()

    @shadow.get("/units/{unit_id}")
    def unit_page(unit_id: str) -> dict[str, str]:  # stands in for Task 8's route
        return {"unit": unit_id}

    app.include_router(shadow)  # registered after every module, like ``units`` after ``new_unit``
    login_as("pm")
    page = client.get("/units/new")
    assert page.status_code == 200 and "New unit" in page.text
    assert client.get("/units/abc").json() == {"unit": "abc"}


def test_new_unit_module_is_included_before_units() -> None:
    names = include_routes(FastAPI())
    assert "reno_agents.web.routes.new_unit" in names
    assert names.index("reno_agents.web.routes.new_unit") < sorted(
        names + ["reno_agents.web.routes.units"]
    ).index("reno_agents.web.routes.units")
    assert "reno_agents.web.routes.new_unit" < "reno_agents.web.routes.units"


def test_pm_creates_a_unit_they_manage(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    resp = client.post(
        "/units",
        data={"code": "A-101", "label": "Unit 101, second floor", "csrf_token": csrf(client)},
    )
    units = _units(factory)
    assert len(units) == 1
    unit = units[0]
    assert (unit.code, unit.label, unit.stage, unit.pm_user_id) == (
        "A-101", "Unit 101, second floor", "draft", pm.id,
    )  # fmt: skip
    assert resp.status_code == 303 and resp.headers["location"] == f"/units/{unit.id}"
    with factory() as s:
        assert [a.action for a in s.scalars(select(Activity))] == ["unit_created"]


def test_admin_creates_a_unit_and_names_its_pm(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], make_user: object
) -> None:
    pm = login_as("pm")
    with TestClient(client.app, follow_redirects=False) as admin_client:
        login_as("admin", on=admin_client)
        page = admin_client.get("/units/new")
        assert pm.email in page.text or pm.display_name in page.text  # offered as the PM
        resp = admin_client.post(
            "/units",
            data={
                "code": "B-7",
                "label": "Unit B7",
                "pm_user_id": pm.id,
                "csrf_token": csrf(admin_client),
            },
        )
    assert resp.status_code == 303
    assert _units(factory)[0].pm_user_id == pm.id


def test_admin_cannot_name_a_non_pm_as_the_pm(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    inspector = login_as("field_inspector")
    with TestClient(client.app, follow_redirects=False) as admin_client:
        login_as("admin", on=admin_client)
        resp = admin_client.post(
            "/units",
            data={"code": "B-8", "label": "Unit B8", "pm_user_id": inspector.id,
                  "csrf_token": csrf(admin_client)},
        )  # fmt: skip
    assert resp.status_code == 422
    assert _units(factory) == []


def test_duplicate_code_is_refused_with_the_form_kept(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    token = csrf(client)
    client.post("/units", data={"code": "A-1", "label": "First", "csrf_token": token})
    resp = client.post("/units", data={"code": "A-1", "label": "Second try", "csrf_token": token})
    assert resp.status_code == 422
    assert "already" in resp.text and "Second try" in resp.text
    assert len(_units(factory)) == 1


@pytest.mark.parametrize(
    "code,label",
    [("", "Label"), ("A-1", ""), ("  ", "Label"), ("A\n1", "Label"), ("A-1", "Line\r\nbreak"),
     ("x" * 41, "Label"), ("A-1", "y" * 121), ("<b>", "Label")],
)  # fmt: skip
def test_bad_input_is_422(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], code: str, label: str
) -> None:
    login_as("pm")
    resp = client.post("/units", data={"code": code, "label": label, "csrf_token": csrf(client)})
    assert resp.status_code == 422
    assert _units(factory) == []


def test_label_text_is_escaped_when_the_form_comes_back(
    client: TestClient, login_as: LoginAs
) -> None:
    login_as("pm")
    resp = client.post(
        "/units", data={"code": "", "label": "<script>1</script>", "csrf_token": csrf(client)}
    )
    assert "<script>1" not in resp.text


def test_other_roles_cannot_create_units(client: TestClient, login_as: LoginAs) -> None:
    login_as("field_inspector")
    assert client.get("/units/new").status_code == 403
    resp = client.post("/units", data={"code": "Z", "label": "Z", "csrf_token": csrf(client)})
    assert resp.status_code == 403
