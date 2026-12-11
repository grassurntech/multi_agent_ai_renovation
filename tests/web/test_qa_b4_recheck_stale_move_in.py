"""QA re-check of e3952a3: a leasing page opened while a unit had no move-in date must not remove
a date saved since. FastAPI turns the empty ``move_in_was`` into None, which reads as "not sent".
"""

from datetime import date

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from seed_units import add_unit
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Unit

PM_DATE = date(2027, 2, 1)


@pytest.mark.parametrize("leased_on", [None, date(2026, 12, 2)], ids=["ready-tab", "leased-tab"])
def test_an_untouched_blank_field_on_a_stale_page_keeps_the_newer_date(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    leased_on: date | None,
) -> None:
    unit_id = add_unit(
        factory,
        "STALE-1",
        stage="ready_to_lease",
        completed_on=date(2026, 12, 1),
        leased_on=leased_on,
    )
    login_as("leasing")
    page = client.get("/leasing?tab=leased" if leased_on else "/leasing").text
    assert 'name="move_in_was" value=""' in page  # what the browser will send back

    with factory() as s:  # someone else saves a date while the page stays open
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.move_in_on = PM_DATE
        s.commit()
    resp = client.post(
        f"/units/{unit_id}/move-in",
        data={"move_in_on": "", "move_in_was": "", "back": "leasing", "csrf_token": csrf(client)},
    )

    assert resp.status_code == 303
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        assert unit.move_in_on == PM_DATE
