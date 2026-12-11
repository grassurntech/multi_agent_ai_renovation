"""The leasing view (Phase 3 Task 8): ``GET /leasing``."""

import re

import pytest
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from seed_units import add_media, add_unit
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.domain.enums import Stage

_CODE = re.compile(r'data-unit-code="([^"]+)"')


def test_leasing_sees_only_ready_units(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    for stage in Stage:
        add_unit(factory, f"L-{stage.value}", stage=stage.value)
    add_unit(factory, "L-AAA-READY", stage="ready_to_lease")
    login_as("leasing")
    page = client.get("/leasing")
    assert page.status_code == 200
    assert _CODE.findall(page.text) == ["L-AAA-READY", "L-ready_to_lease"]


@pytest.mark.parametrize("role", ["pm", "asset_manager", "admin"])
def test_other_roles_can_open_the_leasing_view(
    client: TestClient, login_as: LoginAs, role: str
) -> None:
    login_as(role)
    assert client.get("/leasing").status_code == 200


@pytest.mark.parametrize("role", ["field_inspector", "qa_reviewer"])
def test_field_and_qa_roles_cannot(client: TestClient, login_as: LoginAs, role: str) -> None:
    login_as(role)
    assert client.get("/leasing").status_code == 403


def test_leasing_only_marks_leased_and_escapes_text(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(
        factory,
        "L-HOSTILE",
        stage="ready_to_lease",
        label="<script>alert(1)</script>",
        bedrooms=2,
        sq_ft=750,
    )
    login_as("leasing")
    page = client.get("/leasing").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    # Besides the header's sign-out, the one thing leasing can do here is mark the unit leased
    # (with its move-in date).
    assert re.findall(r'<form[^>]* action="([^"]+)"', page) == [
        "/logout",
        f"/leasing/{unit_id}/leased",
    ]
    assert "750" in page  # the facts a leasing agent needs


def test_leasing_shows_after_photos_for_ready_units(
    client: TestClient,
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    store = app.state.store
    unit_id = add_unit(factory, "L-PHOTO", stage="ready_to_lease")
    after = add_media(factory, store, unit_id, phase="after", room="Kitchen")
    before = add_media(factory, store, unit_id, phase="before", room="Kitchen")
    login_as("leasing")
    page = client.get("/leasing").text
    assert f"/units/{unit_id}/media/{after}/thumb" in page
    assert before not in page  # only the finished work is shown


def test_leasing_with_no_ready_units_says_so(client: TestClient, login_as: LoginAs) -> None:
    login_as("leasing")
    assert "No units are ready to lease" in client.get("/leasing").text
