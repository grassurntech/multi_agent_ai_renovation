"""Adversarial re-check of the fixes in 01a0dc8: the ``note_shown`` marker."""

from typing import Any

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Activity, Unit

OLD = "cabinets stay"


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.mark.parametrize(
    ("fields", "status", "stored"),
    [
        ({}, 303, OLD),
        ({"note": ""}, 303, OLD),
        ({"note_shown": ""}, 303, OLD),
        ({"note_shown": "1"}, 303, ""),
        ({"note": "", "note_shown": "1"}, 303, ""),
        ({"note": "  \r\n ", "note_shown": "1"}, 303, ""),
        ({"note": "  \r\n "}, 303, ""),  # not empty on arrival: the typed blank replaces it
        ({"note": "floors"}, 303, "floors"),
        ({"note_shown": "yes"}, 422, OLD),
        ({"note": "x" * 501, "note_shown": "1"}, 422, OLD),
    ],
)
def test_note_shown_decides_between_keeping_and_clearing(
    fields: dict[str, Any],
    status: int,
    stored: str,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    with factory() as s:
        unit = Unit(code="U-RC-1", label="Re-check", stage="assessed", ignore_note=OLD)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    login_as("pm")
    resp = client.post(f"/units/{unit_id}/ignore", data={**fields, "csrf_token": csrf(client)})
    assert resp.status_code == status
    with factory() as s:
        row = s.get(Unit, unit_id)
        assert row is not None and row.ignore_note == stored
        logged = s.scalars(select(Activity).where(Activity.unit_id == unit_id)).all()
        if status == 303:
            assert logged[0].detail.get("written_note", "") == stored
            assert "note" not in logged[0].detail
        else:
            assert not logged
