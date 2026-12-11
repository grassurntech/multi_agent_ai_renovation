"""The overview on the unit page, the date and leased forms, and the dashboard's statuses."""

import re
from datetime import date, timedelta

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from httpx import Response
from seed_units import add_baseline, add_line, add_task, add_unit
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Unit

TODAY = date(2026, 12, 11)
_CODE = re.compile(r'data-unit-code="([^"]+)"')


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("unit_view", "routes.unit_dates", "routes.dashboard", "routes.leasing"):
        name = f"reno_agents.web.{module}.local_today"
        monkeypatch.setattr(name, lambda settings: TODAY)


def _post(client: TestClient, path: str, **data: str) -> Response:
    return client.post(path, data={**data, "csrf_token": csrf(client)})


def _get(factory: sessionmaker[Session], unit_id: str) -> Unit:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit


def _late_unit(factory: sessionmaker[Session], pm_id: str, code: str = "OV-1", **fields) -> str:
    """In progress, planned to finish nine days ago with a day's work still to do."""
    unit_id = add_unit(
        factory, code, stage="in_progress", pm_user_id=pm_id, approved_on=date(2026, 11, 23),
        **fields,
    )  # fmt: skip
    line = add_line(factory, unit_id, total="1000.00")
    add_task(factory, unit_id, line, hours="8")
    add_baseline(
        factory, unit_id, budget="1000.00", start=date(2026, 11, 23),
        finish=TODAY - timedelta(days=9),
    )  # fmt: skip
    return unit_id


def _overview_of(html: str) -> str:
    start = html.index('id="sec-overview"')
    return html[start : html.index("</section>", start)]


def _card(html: str, name: str) -> str:
    start = html.index(f'data-status="{name}"')
    return html[start : html.index("</article>", start)]


# --- the unit page -------------------------------------------------------------------------------


def test_unit_page_starts_with_overview(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)

    page = client.get(f"/units/{unit_id}").text

    order = [
        page.index(mark)
        for mark in (
            'data-status="unit"',
            'data-status="timeline"',
            'data-status="budget"',
            'class="milestones"',
            'id="sec-media"',
        )
    ]
    assert order == sorted(order)
    assert "On track" in _card(page, "unit")
    timeline = _card(page, "timeline")
    assert 'class="status-level status-late"' in timeline and ">Late<" in timeline
    assert "9 days behind plan" in timeline
    budget = _card(page, "budget")
    assert "<dt>Committed</dt>" in budget
    assert "1,000.00" in budget


def test_over_budget_is_called_over_not_late(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)
    add_line(factory, unit_id, total="500.00", description="Extra work")

    budget = _card(client.get(f"/units/{unit_id}").text, "budget")

    assert 'class="status-level status-late"' in budget
    assert ">Over<" in budget


def test_screen_only_reason_says_no_email(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id, move_in_on=TODAY)

    timeline = _card(client.get(f"/units/{unit_id}").text, "timeline")

    items = re.findall(r"<li>(.*?)</li>", timeline, re.S)
    after_move_in = next(i for i in items if "Handover after move-in" in i)
    behind = next(i for i in items if "behind plan" in i)
    assert "On screen only, no email" in after_move_in
    assert "On screen only" not in behind


def test_a_draft_unit_shows_not_started(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = add_unit(factory, "OV-DRAFT", pm_user_id=pm.id)

    page = client.get(f"/units/{unit_id}").text

    assert "Not started" in _card(page, "timeline")
    assert "Not started" in _card(page, "budget")
    assert "Not set" in _overview_of(page)


def test_the_overview_partial_is_served(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)

    partial = client.get(f"/units/{unit_id}/_overview")

    assert partial.status_code == 200
    assert partial.text.lstrip().startswith('<section class="unit-section overview"')


# --- setting the dates ---------------------------------------------------------------------------


def test_pm_sets_ready_by_from_unit_page(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)
    assert f'action="/units/{unit_id}/ready-by"' in client.get(f"/units/{unit_id}").text

    resp = _post(client, f"/units/{unit_id}/ready-by", ready_by="2027-01-23")

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{unit_id}?notice=ready_by#sec-overview"
    assert _get(factory, unit_id).ready_by == date(2027, 1, 23)
    page = client.get(resp.headers["location"]).text
    assert "Ready-to-lease date saved." in page
    assert "2027-01-23" in _overview_of(page)


def test_an_empty_date_clears_it(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id, ready_by=date(2027, 1, 23))

    assert _post(client, f"/units/{unit_id}/ready-by", ready_by="").status_code == 303
    assert _get(factory, unit_id).ready_by is None


@pytest.mark.parametrize(
    ("path", "field", "named"),
    [
        ("ready-by", "ready_by", "Ready-to-lease date"),
        ("move-in", "move_in_on", "Move-in date"),
    ],
)
@pytest.mark.parametrize("bad", ["23/01/2027", "2027-02-30", "tomorrow", "20270123"])
def test_bad_date_is_422_naming_field(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    path: str,
    field: str,
    named: str,
    bad: str,
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)

    resp = _post(client, f"/units/{unit_id}/{path}", **{field: bad})

    assert resp.status_code == 422
    assert named in resp.text
    assert getattr(_get(factory, unit_id), field) is None


def test_a_ready_by_date_in_the_past_is_422(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)

    resp = _post(client, f"/units/{unit_id}/ready-by", ready_by="2026-12-10")

    assert resp.status_code == 422
    assert "in the past" in resp.text
    assert _get(factory, unit_id).ready_by is None


def test_pm_sets_move_in_from_unit_page(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)

    resp = _post(client, f"/units/{unit_id}/move-in", move_in_on="2027-02-01")

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{unit_id}?notice=move_in#sec-overview"
    assert _get(factory, unit_id).move_in_on == date(2027, 2, 1)


def test_another_pms_unit_is_404(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    make_user,
) -> None:
    other = make_user("pm")
    unit_id = _late_unit(factory, other.id)
    login_as("pm")

    assert _post(client, f"/units/{unit_id}/ready-by", ready_by="2027-01-23").status_code == 404
    assert _post(client, f"/units/{unit_id}/move-in", move_in_on="2027-01-23").status_code == 404
    assert _get(factory, unit_id).ready_by is None


def test_a_reader_who_is_not_the_pm_gets_no_forms(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], make_user
) -> None:
    unit_id = _late_unit(factory, make_user("pm").id)
    login_as("admin")

    page = client.get(f"/units/{unit_id}").text

    assert "/ready-by" not in page
    assert "/move-in" not in page
    assert _post(client, f"/units/{unit_id}/ready-by", ready_by="2027-01-23").status_code == 403


def test_work_complete_without_the_date_says_what_to_do(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id)

    resp = _post(client, f"/units/{unit_id}/complete")

    assert resp.status_code == 409
    assert "Set the ready-to-lease date first" in resp.text
    assert f'href="/units/{unit_id}#overview-dates-form"' in resp.text  # where to set it


def test_the_refusal_offers_no_date_link_once_the_date_is_set(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _late_unit(factory, pm.id, ready_by=date(2027, 1, 23))

    resp = _post(client, f"/units/{unit_id}/complete")  # refused: no after photos yet

    assert resp.status_code == 409
    assert "#overview-dates-form" not in resp.text


# --- leasing -------------------------------------------------------------------------------------


def _ready(factory: sessionmaker[Session], code: str, **fields) -> str:
    return add_unit(factory, code, stage="ready_to_lease", completed_on=date(2026, 12, 1), **fields)


def test_leasing_tabs_and_mark_leased(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    first = _ready(factory, "LS-1")
    _ready(factory, "LS-2", leased_on=date(2026, 12, 2))
    login_as("leasing")

    ready = client.get("/leasing").text
    assert _CODE.findall(ready) == ["LS-1"]
    assert f'action="/leasing/{first}/leased"' in ready
    assert 'value="2026-12-11"' in ready  # the leased date starts as today

    resp = _post(
        client, f"/leasing/{first}/leased", leased_on="2026-12-11", move_in_on="2027-01-04"
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/leasing?notice=leased"
    unit = _get(factory, first)
    assert (unit.leased_on, unit.move_in_on) == (TODAY, date(2027, 1, 4))
    assert "Marked leased." in client.get(resp.headers["location"]).text
    assert _CODE.findall(client.get("/leasing").text) == []
    leased = client.get("/leasing?tab=leased").text
    assert _CODE.findall(leased) == ["LS-1", "LS-2"]
    assert f'action="/leasing/{first}/leased/undo"' in leased

    undo = _post(client, f"/leasing/{first}/leased/undo")

    assert undo.status_code == 303
    assert undo.headers["location"] == "/leasing?tab=leased&notice=undone"
    assert _get(factory, first).leased_on is None


def test_an_empty_leased_date_means_today(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _ready(factory, "LS-3")
    login_as("leasing")

    assert _post(client, f"/leasing/{unit_id}/leased", leased_on="").status_code == 303
    assert _get(factory, unit_id).leased_on == TODAY


def test_leasing_saves_a_move_in_date_without_leasing_the_unit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _ready(factory, "LS-4")
    login_as("leasing")

    resp = _post(client, f"/units/{unit_id}/move-in", move_in_on="2027-01-04", back="leasing")

    assert resp.status_code == 303
    assert resp.headers["location"] == "/leasing?notice=move_in"
    unit = _get(factory, unit_id)
    assert (unit.move_in_on, unit.leased_on) == (date(2027, 1, 4), None)


@pytest.mark.parametrize("field", ["leased_on", "move_in_on"])
def test_a_bad_leasing_date_is_422_and_nothing_is_saved(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], field: str
) -> None:
    unit_id = _ready(factory, "LS-5")
    login_as("leasing")

    resp = _post(client, f"/leasing/{unit_id}/leased", **{"leased_on": "2026-12-11", field: "soon"})

    assert resp.status_code == 422
    unit = _get(factory, unit_id)
    assert (unit.leased_on, unit.move_in_on) == (None, None)


def test_leasing_cannot_see_or_change_a_unit_that_is_not_ready(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "LS-WIP", stage="in_progress")
    login_as("leasing")

    assert _post(client, f"/units/{unit_id}/move-in", move_in_on="2027-01-04").status_code == 404
    assert _post(client, f"/leasing/{unit_id}/leased", leased_on="").status_code == 404
    assert _post(client, f"/leasing/{unit_id}/leased/undo").status_code == 404
    assert _post(client, "/leasing/no-such-unit/leased", leased_on="").status_code == 404


def test_a_pm_sees_leasing_without_the_forms(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    _ready(factory, "LS-PM", pm_user_id=pm.id)

    page = client.get("/leasing").text

    assert _CODE.findall(page) == ["LS-PM"]
    assert "/leased" not in page


def test_unknown_leasing_tab_is_422(client: TestClient, login_as: LoginAs) -> None:
    login_as("leasing")

    assert client.get("/leasing?tab=sold").status_code == 422


# --- dashboard -----------------------------------------------------------------------------------


def _row(html: str, code: str) -> str:
    start = html.index(f'<tr data-unit-code="{code}"')
    return html[start : html.index("</tr>", start)]


def test_dashboard_rows_show_three_labels(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    _late_unit(factory, pm.id, code="DB-LATE")
    add_unit(factory, "DB-DRAFT", pm_user_id=pm.id)

    page = client.get("/").text

    late = _row(page, "DB-LATE")
    labels = re.findall(r'<span class="status-chip status-([a-z-]+)">([^<]+)</span>', late)
    assert labels == [
        ("on-track", "Unit: On track"),
        ("late", "Timeline: Late"),
        ("on-track", "Budget: On track"),
    ]
    assert "status-chip" not in _row(page, "DB-DRAFT")  # nothing to judge before approval
