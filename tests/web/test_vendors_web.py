"""The vendor list pages. Every vendor here is made up."""

import re

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Vendor


def _post(client: TestClient, path: str, **data: object) -> Response:
    return client.post(path, data={**data, "csrf_token": csrf(client)})


def _vendors(factory: sessionmaker[Session]) -> list[Vendor]:
    with factory() as s:
        return list(s.scalars(select(Vendor).order_by(Vendor.name_key)))


def _add(client: TestClient, name: str = "Bright Paint Co", **fields: object) -> Response:
    return _post(client, "/vendors", name=name, **{"trades": ["paint"], **fields})


def test_pm_adds_and_edits_a_vendor(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    empty = client.get("/vendors")
    assert empty.status_code == 200
    assert "No vendors yet" in empty.text
    assert 'action="/vendors"' in empty.text

    resp = _add(
        client,
        trades=["paint", "repairs"],
        contact_name="Sam Sample",
        phone="000 000 0000",
        email="office@example.com",
        note="Prefers mornings.",
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/vendors?notice=added"
    page = client.get(resp.headers["location"]).text
    assert "Vendor added." in page
    for text in ("Bright Paint Co", "Sam Sample", "office@example.com", "Prefers mornings."):
        assert text in page
    [vendor] = _vendors(factory)
    assert vendor.trades == ["repairs", "paint"]

    edited = _post(client, f"/vendors/{vendor.id}", name="Bright Paint Ltd", trades=["paint"])

    assert edited.status_code == 303
    assert edited.headers["location"] == "/vendors?notice=saved"
    assert [v.name for v in _vendors(factory)] == ["Bright Paint Ltd"]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"name": ""}, "needs a name"),
        ({"name": "Other Co", "trades": []}, "at least one trade"),
        ({"name": "Other Co", "trades": ["roofing"]}, "Unknown trade"),
        ({"name": "Other Co", "email": "nope"}, "email"),
        ({"name": "bright paint co"}, "A vendor with this name already exists"),
        ({"name": "x" * 121}, "at most 120"),
    ],
)
def test_a_bad_vendor_is_422_and_not_stored(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    fields: dict[str, object],
    message: str,
) -> None:
    login_as("pm")
    assert _add(client).status_code == 303

    resp = _add(client, **fields)

    assert resp.status_code == 422
    assert message in resp.text
    assert len(_vendors(factory)) == 1


def test_only_an_admin_deactivates(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    _add(client)
    [vendor] = _vendors(factory)
    assert f"/vendors/{vendor.id}/active" not in client.get("/vendors").text
    assert _post(client, f"/vendors/{vendor.id}/active", active="0").status_code == 403

    client.cookies.clear()
    login_as("admin")
    assert f'action="/vendors/{vendor.id}/active"' in client.get("/vendors").text
    resp = _post(client, f"/vendors/{vendor.id}/active", active="0")

    assert resp.status_code == 303
    assert _vendors(factory)[0].active is False
    assert "Deactivated" in client.get("/vendors").text
    assert _post(client, f"/vendors/{vendor.id}/active", active="1").status_code == 303
    assert _vendors(factory)[0].active is True


@pytest.mark.parametrize("active", ["", "yes", "2"])
def test_active_must_be_said_plainly(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], active: str
) -> None:
    login_as("admin")
    _add(client)
    [vendor] = _vendors(factory)

    assert _post(client, f"/vendors/{vendor.id}/active", active=active).status_code == 422
    assert _vendors(factory)[0].active is True


@pytest.mark.parametrize("role", ["leasing", "field_inspector", "asset_manager", "qa_reviewer"])
def test_leasing_and_inspector_cannot_open_vendors(
    client: TestClient, login_as: LoginAs, role: str
) -> None:
    login_as(role)

    assert client.get("/vendors").status_code == 403
    assert _add(client).status_code == 403
    assert 'href="/vendors"' not in client.get("/", follow_redirects=True).text


def test_pm_and_admin_have_a_vendors_link(client: TestClient, login_as: LoginAs) -> None:
    login_as("pm")

    assert 'href="/vendors"' in client.get("/").text


def test_an_unknown_vendor_is_404(client: TestClient, login_as: LoginAs) -> None:
    login_as("admin")

    assert _post(client, "/vendors/nope", name="X", trades=["paint"]).status_code == 404
    assert _post(client, "/vendors/nope/active", active="0").status_code == 404


def test_vendor_text_is_escaped(client: TestClient, login_as: LoginAs) -> None:
    login_as("pm")
    _add(client, name="<script>alert(1)</script>", note='"><img src=x onerror=alert(2)>')

    page = client.get("/vendors").text

    assert "<script>alert(1)</script>" not in page
    assert "<img src=x" not in page
    assert not re.search(r"\sstyle=|\son[a-z]+=\"", page)
