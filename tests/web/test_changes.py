"""Change requests over HTTP (Task 12): the PM's form. The decision stays in Task 10's inbox.

A change request adds scope to a unit in progress. Small ones are applied at once ("auto"); one
over the approval threshold or the cumulative limit waits for the asset manager.
"""

from collections.abc import Callable
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi.testclient import TestClient
from plan_support import post_form
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import PlannedUnit, in_progress_unit, pin_tracking_today

from reno_agents.config import Settings
from reno_agents.db.models import Approval, ScopeLine, Unit, User

pytestmark = pytest.mark.usefixtures("pin_tracking_today")
_ = pin_tracking_today


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def live(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], web_settings: Settings
) -> tuple[User, PlannedUnit]:
    pm = login_as("pm")
    return pm, in_progress_unit(factory, web_settings, pm_id=pm.id)


def _form(**over: str) -> dict[str, str]:
    form = {
        "issue_id": "",
        "room": "Kitchen",
        "description": "Water damage behind the sink wall",
        "group": "",
        "task_code": "",
        "qty": "1",
        "qty_unit": "each",
        "tier": "high",
        "estimate": "100",
        "supply": "install",
        "si_price": "",
        "labor_rate": "0",  # there is no labor task, so the rate is typed
    }
    form.update(over)
    return form


def _change_lines(factory: sessionmaker[Session], unit_id: str) -> list[ScopeLine]:
    with factory() as s:
        return list(
            s.scalars(
                select(ScopeLine).where(
                    ScopeLine.unit_id == unit_id, ScopeLine.is_change_request.is_(True)
                )
            )
        )


def _approvals(factory: sessionmaker[Session], unit_id: str) -> list[Approval]:
    with factory() as s:
        return list(
            s.scalars(
                select(Approval).where(
                    Approval.unit_id == unit_id, Approval.kind == "change_request"
                )
            )
        )


def test_form_shows_the_group_and_task_pickers_and_rooms(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = client.get(f"/units/{planned.unit_id}/changes/new")
    assert resp.status_code == 200
    html = resp.text
    assert 'value="PAINT-INT-WALL"' in html  # a substitution group
    assert 'value="L-PNT-WALL"' in html  # a labor task code
    for room in ("Kitchen", "Bath 1", "Living", "Other"):
        assert f'value="{room}"' in html
    assert f'action="/units/{planned.unit_id}/changes"' in html
    assert 'name="csrf_token"' in html


def test_form_lists_the_units_open_issues(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    html = client.get(f"/units/{planned.unit_id}/changes/new").text
    assert "problem in the Kitchen" in html  # the test issues' descriptions


def test_small_change_request_is_applied_at_once(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form())
    assert resp.status_code == 303, resp.text[:400]
    assert resp.headers["location"].startswith(f"/units/{planned.unit_id}/tracking")
    (approval,) = _approvals(factory, planned.unit_id)
    assert approval.decision == "auto" and approval.requested_by == pm.id
    (line,) = _change_lines(factory, planned.unit_id)
    assert line.room == "Kitchen" and line.status == "approved"


def test_large_change_request_waits_for_the_asset_manager_inbox(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(estimate="9000"))
    assert resp.status_code == 303
    (approval,) = _approvals(factory, planned.unit_id)
    assert approval.decision == "pending"
    assert "asset manager" in client.get(resp.headers["location"]).text.lower()


def test_second_pending_change_request_is_refused(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    assert (
        post_form(client, f"/units/{planned.unit_id}/changes", _form(estimate="9000")).status_code
        == 303
    )
    again = post_form(client, f"/units/{planned.unit_id}/changes", _form(estimate="9000"))
    assert again.status_code == 422
    assert len(_approvals(factory, planned.unit_id)) == 1


def test_change_request_without_room_refused(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(room="", issue_id=""))
    assert resp.status_code == 422
    assert "room" in resp.text.lower()
    assert _approvals(factory, planned.unit_id) == []
    assert _change_lines(factory, planned.unit_id) == []


def test_change_request_for_an_issue_does_not_need_a_room(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    from reno_agents.db.models import Issue

    _pm, planned = live
    with factory() as s:
        issue_id = s.scalars(select(Issue.id).where(Issue.unit_id == planned.unit_id)).first()
    assert issue_id is not None
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(room="", issue_id=issue_id))
    assert resp.status_code == 303, resp.text[:400]
    (line,) = _change_lines(factory, planned.unit_id)
    assert line.issue_id == issue_id


def test_change_request_naming_an_issue_of_another_unit_is_refused(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    from reno_agents.db.models import Issue

    pm, planned = live
    other = in_progress_unit(factory, web_settings, pm_id=pm.id, code="U-TRACK-OTHER")
    with factory() as s:
        foreign = s.scalars(select(Issue.id).where(Issue.unit_id == other.unit_id)).first()
    assert foreign is not None
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(issue_id=foreign))
    assert resp.status_code in (404, 422)
    assert _change_lines(factory, planned.unit_id) == []


@pytest.mark.parametrize(
    "over",
    [
        {"description": ""},
        {"description": "x" * 400},
        {"qty": ""},
        {"qty": "-1"},
        {"qty": "0"},
        {"qty": "many"},
        {"qty_unit": ""},
        {"tier": "huge"},
        {"estimate": ""},  # no group, so an estimate is required
        {"estimate": "abc"},
        {"estimate": "-5"},
        {"group": "NO-SUCH-GROUP"},
        {"task_code": "NO-SUCH-TASK"},
        {"room": "Kitchen‮<script>"},
    ],
)
def test_change_request_bad_input_is_422_and_writes_nothing(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    over: dict[str, str],
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(**over))
    assert resp.status_code == 422, over
    assert "<script>" not in resp.text
    assert _approvals(factory, planned.unit_id) == []


def test_change_request_with_a_group_prices_from_the_catalog_and_refuses_an_estimate(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    priced = _form(
        group="PAINT-INT-WALL", task_code="L-PNT-WALL", qty="100", qty_unit="sq_ft", estimate=""
    )
    resp = post_form(client, f"/units/{planned.unit_id}/changes", priced)
    assert resp.status_code == 303, resp.text[:400]
    (line,) = _change_lines(factory, planned.unit_id)
    assert line.primary_sku is not None and line.procurement_needed is False
    refused = post_form(client, f"/units/{planned.unit_id}/changes", priced | {"estimate": "50"})
    assert refused.status_code == 422


def test_form_keeps_what_was_typed_and_escapes_it_on_error(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/changes",
        _form(description="<b>bold</b> leak", qty="many"),
    )
    assert resp.status_code == 422
    assert "&lt;b&gt;bold&lt;/b&gt; leak" in resp.text
    assert "<b>bold</b>" not in resp.text


def test_change_request_by_a_non_pm_is_403_on_form_and_post(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    for roles, status in (
        (("field_inspector",), 403),
        (("asset_manager",), 403),
        (("pm",), 404),  # another PM's unit looks like no unit
        (("pm", "admin"), 403),
    ):
        c = TestClient(client.app, follow_redirects=False)
        with c:
            login_as(*roles, on=c)
            assert c.get(f"/units/{planned.unit_id}/changes/new").status_code == status, roles
            resp = post_form(c, f"/units/{planned.unit_id}/changes", _form())
            assert resp.status_code == status, roles
    assert _approvals(factory, planned.unit_id) == []


def test_change_request_when_unit_is_not_in_progress_is_409(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.stage = "complete"
        s.commit()
    assert client.get(f"/units/{planned.unit_id}/changes/new").status_code == 409
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form())
    assert resp.status_code == 409
    assert _approvals(factory, planned.unit_id) == []


def test_change_form_unknown_unit_is_404(client: TestClient, login_as: LoginAs) -> None:
    login_as("pm")
    assert client.get("/units/none/changes/new").status_code == 404


# --- review round 1 -----------------------------------------------------------------------------


def test_units_of_measure_come_from_the_catalog_and_labor_rates(web_settings: Settings) -> None:
    from plan_support import reference

    from reno_agents.inventory.catalog import Catalog
    from reno_agents.reference import Reference
    from reno_agents.web.routes.changes import _units_of_measure

    ref = reference(web_settings)
    item = ref.catalog.active(__import__("datetime").date(2026, 12, 1))[0]
    odd = item.model_copy(update={"coverage_unit": "Sq Yd"})
    shifted = Reference(catalog=Catalog([odd]), labor=ref.labor, tier_rules=ref.tier_rules)
    assert "sq_yd" in _units_of_measure(shifted)


def test_overlong_description_shows_the_form_again_with_what_was_typed(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/changes",
        _form(description="y" * 301, room="Bath 1"),
    )
    assert resp.status_code == 422
    assert 'id="ch-desc-err"' in resp.text
    assert "y" * 301 in resp.text  # what was typed is kept (escaped), not lost
    assert 'option value="Bath 1" selected' in resp.text


def test_missing_room_shows_the_field_error(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(room="", issue_id=""))
    assert resp.status_code == 422
    assert 'id="ch-room-err"' in resp.text and "Choose a room" in resp.text


def test_a_very_long_description_still_shows_the_form_with_the_field_error(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = post_form(
        client, f"/units/{planned.unit_id}/changes", _form(description="z" * 5000, room="Bath 1")
    )
    assert resp.status_code == 422
    assert 'id="ch-desc-err"' in resp.text
    assert "z" * 5000 not in resp.text  # only a clipped copy is shown back


def test_change_request_form_supply_install(
    client: TestClient, factory: sessionmaker[Session], live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    page = client.get(f"/units/{planned.unit_id}/changes/new").text
    for name in ("supply", "si_price", "labor_rate"):
        assert f'name="{name}"' in page

    resp = post_form(
        client,
        f"/units/{planned.unit_id}/changes",
        _form(supply="supply_install", si_price="$1,250", estimate="", labor_rate=""),
    )

    assert resp.status_code == 303, resp.text[:600]
    [line] = _change_lines(factory, planned.unit_id)
    assert (line.supply_install, line.total) == (True, Decimal("1250"))


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"supply": "supply_install", "si_price": "", "estimate": ""}, "supply and install price"),
        ({"supply": "supply_install", "si_price": "1.2.3", "estimate": ""}, "Enter an amount"),
        ({"labor_rate": ""}, "labor rate"),
        ({"labor_rate": "-1"}, "Enter an amount"),
        ({"supply": "something"}, "Choose how"),
    ],
)
def test_change_request_form_names_the_missing_price(
    client: TestClient,
    factory: sessionmaker[Session],
    live: tuple[User, PlannedUnit],
    over: dict[str, str],
    message: str,
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/changes", _form(**over))
    assert resp.status_code == 422, resp.text[:600]
    assert message in resp.text
    assert _change_lines(factory, planned.unit_id) == []
