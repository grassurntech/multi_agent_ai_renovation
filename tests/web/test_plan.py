"""The plan page: tiers, live total, scope submission and the stale-submit conflict (Task 10)."""

import re
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from plan_support import (
    TODAY,
    PlannedUnit,
    full_form,
    make_planned_unit,
    page_tokens,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.calc.costing import line_cost
from reno_agents.config import Settings
from reno_agents.db.models import Approval, PurchaseOrder, ScopeLine, StageEvent, Unit, User
from reno_agents.reference import load_reference
from reno_agents.web import templating

STATIC = templating.STATIC_DIR

pytestmark = pytest.mark.usefixtures("pin_today")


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


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


# --- the page ---------------------------------------------------------------------------------


def test_plan_page_shows_tiers_side_by_side_with_controls(
    client: TestClient, planned: PlannedUnit
) -> None:
    resp = client.get(f"/units/{planned.unit_id}/plan")
    assert resp.status_code == 200
    html = resp.text
    for tier in ("High", "Medium", "Low"):
        assert re.search(rf"<h2[^>]*>\s*{tier}\b", html), tier
    # an include checkbox per line, checked for every included line, not for the spare
    for name, line_id in planned.lines.items():
        box = re.search(rf'<input[^>]*name="include"[^>]*value="{line_id}"[^>]*>', html)
        assert box, name
        assert ("checked" in box.group(0)) == (name != "spare"), name
    # the line's item list offers the primary and the fallbacks with grade and lead time
    select_ = re.search(
        rf'<select[^>]*id="edit-{planned.lines["paint"]}-sku".*?</select>', html, re.S
    )
    assert select_
    options = select_.group(0)
    assert "PNT-002" in options and "PNT-001" in options and "PNT-003" in options
    assert "better" in options and "best" in options and "2 days" in options
    assert re.search(r"<option[^>]*value=\"PNT-002\"[^>]*selected", options)
    # only the procurement line's estimate is marked as missing while it is empty
    assert re.search(rf'class="input estimate-input"[^>]*id="edit-{planned.lines["odd"]}-', html)
    assert not re.search(
        rf'class="input estimate-input"[^>]*id="edit-{planned.lines["paint"]}-', html
    )
    # the plan form itself sends only the checkboxes
    assert 'name="swap_' not in html and 'name="estimate_' not in html
    # the form carries the stale-check fields and the live-total hook
    assert 'name="stage_seen" value="planned"' in html
    assert f'hx-post="/units/{planned.unit_id}/plan/_total"' in html


def test_plan_page_escapes_hostile_text(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    hostile = '<script>alert(1)</script><img src=x onerror="alert(2)">'
    with factory() as s:
        line = s.get(ScopeLine, planned.lines["paint"])
        assert line is not None
        line.description = hostile
        line.room = '"><b>x</b>'
        s.commit()
    html = client.get(f"/units/{planned.unit_id}/plan").text
    assert hostile not in html
    assert "&lt;script&gt;" in html
    assert "<b>x</b>" not in html


def test_plan_page_for_unknown_unit_is_404(client: TestClient, pm: User) -> None:
    assert client.get("/units/no-such-unit/plan").status_code == 404


def test_unit_without_a_plan_says_so(
    client: TestClient, factory: sessionmaker[Session], pm: User
) -> None:
    with factory() as s:
        unit = Unit(code="U-EMPTY", label="No plan yet", pm_user_id=pm.id)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    resp = client.get(f"/units/{unit_id}/plan")
    assert resp.status_code == 200
    assert "no plan yet" in resp.text.lower()
    assert "stage_seen" not in resp.text


def test_asset_manager_sees_the_plan_read_only(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    with TestClient(app, follow_redirects=False) as am_client:
        login_as("asset_manager", on=am_client)
        resp = am_client.get(f"/units/{planned.unit_id}/plan")
        assert resp.status_code == 200
        assert "stage_seen" not in resp.text
        assert 'name="include"' not in resp.text
        assert "601.00" in resp.text


def test_another_pm_gets_not_found_and_an_admin_pm_gets_no_form(
    app: FastAPI, login_as: LoginAs, planned: PlannedUnit
) -> None:
    for roles, status in ((("pm",), 404), (("pm", "admin"), 200)):
        with TestClient(app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = other.get(f"/units/{planned.unit_id}/plan")
        assert resp.status_code == status, roles
        assert "stage_seen" not in resp.text, roles


# --- the live total ---------------------------------------------------------------------------


def test_plan_total_matches_code_price(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
) -> None:
    ref = load_reference(web_settings)
    paint_id, odd_id = planned.lines["paint"], planned.lines["odd"]
    # in the panels: paint swapped to PNT-003 (best), the procurement line estimated at 250.50
    _save_line(client, factory, planned, paint_id, sku="PNT-003")
    _save_line(client, factory, planned, odd_id, estimate="250.50")

    data: dict[str, object] = {"include": [paint_id, planned.lines["floor"], odd_id]}
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", data)
    assert resp.status_code == 200

    best = next(i for i in ref.catalog.active(TODAY) if i.sku == "PNT-003")
    paint = line_cost(Decimal("420"), best, ref.labor["L-PNT-WALL"])
    floor = line_cost(
        Decimal("200"), next(i for i in ref.catalog.active(TODAY) if i.sku == "FLR-002"),
        ref.labor["L-FLR-LVP"],
    )  # fmt: skip
    odd = line_cost(Decimal("1"), None, None, estimate=Decimal("250.50"))
    expected = paint.total + floor.total + odd.total
    assert f"{expected:,.2f}" in resp.text
    # a total-only fragment, not a whole page
    assert "<html" not in resp.text


def _save_line(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    line_id: str,
    **changes: str,
) -> None:
    fields = panel_fields(factory, line_id, **changes)
    resp = post_form(client, f"/units/{planned.unit_id}/plan/lines/{line_id}", fields)
    assert resp.status_code == 303, resp.text[:300]


def test_total_with_a_default_selection_is_the_stored_sum(
    client: TestClient, planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
    assert resp.status_code == 200
    assert "3,172.00" in resp.text


def test_total_warns_when_an_included_procurement_line_has_no_estimate(
    client: TestClient, planned: PlannedUnit
) -> None:
    data: dict[str, object] = {"include": [planned.lines["paint"], planned.lines["odd"]]}
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", data)
    assert resp.status_code == 200
    assert "estimate" in resp.text.lower()


def test_total_shows_when_the_asset_manager_is_needed(
    client: TestClient, planned: PlannedUnit
) -> None:
    form = full_form(client, planned, odd_estimate="20000")
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
    assert "asset manager" in resp.text.lower()
    low = post_form(client, f"/units/{planned.unit_id}/plan/_total", full_form(client, planned))
    assert "asset manager" not in low.text.lower()


# --- choices are saved as the PM makes them ----------------------------------------------------


def _autosave(client: TestClient, planned: PlannedUnit, form: dict[str, object]) -> Response:
    return post_form(client, f"/units/{planned.unit_id}/plan/_total", form)


def _stored(factory: sessionmaker[Session], planned: PlannedUnit) -> dict[str, tuple[object, ...]]:
    with factory() as s:
        rows = s.scalars(select(ScopeLine).where(ScopeLine.unit_id == planned.unit_id))
        return {r.id: (r.included, r.primary_sku, r.pm_estimate, r.total) for r in rows}


def test_choices_survive_leaving_the_page(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint, trim, odd = (planned.lines[n] for n in ("paint", "trim", "odd"))
    form = {**full_form(client, planned, odd_estimate="250.50"), "include": [paint, odd]}
    resp = _autosave(client, planned, form)
    assert resp.status_code == 200
    assert "Choices saved" in resp.text

    client.get(f"/units/{planned.unit_id}")  # leave the page...
    html = client.get(f"/units/{planned.unit_id}/plan").text  # ...and come back
    assert f'id="inc-{trim}" name="include" value="{trim}">' in html  # not checked
    assert f'id="inc-{paint}" name="include" value="{paint}" checked>' in html
    assert 'value="250.50"' in html
    assert "Choices saved" not in html  # only the answer to a save says so
    assert _stage(factory, planned.unit_id) == "planned"
    with factory() as s:
        assert s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).all() == []


@pytest.mark.parametrize("absent", ["stage_seen", "lines_seen", "choices_seen"])
def test_total_without_the_stale_check_fields_saves_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, absent: str
) -> None:
    form = full_form(client, planned, odd_estimate="250.50")
    form["include"] = [planned.lines["paint"]]
    del form[absent]
    before = _stored(factory, planned)

    resp = _autosave(client, planned, form)

    assert resp.status_code == 200
    assert "Choices saved" not in resp.text
    assert _stored(factory, planned) == before


def test_stale_draft_is_409_and_writes_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    stale = {**full_form(client, planned), "include": [planned.lines["trim"]]}
    submitted = post_form(
        client, f"/units/{planned.unit_id}/plan/submit", full_form(client, planned)
    )
    assert submitted.status_code == 303
    before = _stored(factory, planned)

    resp = _autosave(client, planned, stale)

    assert resp.status_code == 409
    assert "this unit changed" in resp.text.lower()
    assert _stored(factory, planned) == before


def test_draft_after_the_planner_replaced_the_lines_is_409(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    stale = full_form(client, planned)
    with factory() as s:  # a re-plan: new line ids, same stage
        for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == planned.unit_id)):
            line.id = line.id[:-4] + "ffff"
        s.commit()
    before = _stored(factory, planned)

    assert _autosave(client, planned, stale).status_code == 409
    assert _stored(factory, planned) == before


@pytest.mark.parametrize("bad", ["12.", "abc", "-5", "10.123", "１２", "1e3"])
def test_a_bad_estimate_saves_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, bad: str
) -> None:
    odd = planned.lines["odd"]
    _save_line(client, factory, planned, odd, estimate="500")
    before = _stored(factory, planned)

    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{odd}",
        panel_fields(factory, odd, estimate=bad),
    )

    assert resp.status_code == 422
    assert "Enter an amount" in resp.text
    assert _stored(factory, planned) == before


def test_draft_with_an_unknown_line_id_saves_nothing_and_does_not_echo_it(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    form["include"] = ["X" * 5000]
    before = _stored(factory, planned)

    resp = _autosave(client, planned, form)

    assert resp.status_code == 200
    assert "alert-error" in resp.text
    assert "XXXXX" not in resp.text
    assert _stored(factory, planned) == before


@pytest.mark.parametrize(
    ("roles", "status"),
    [(("asset_manager",), 403), (("pm",), 404), (("pm", "admin"), 403)],
)
def test_draft_by_someone_else_is_refused(
    app: FastAPI,
    login_as: LoginAs,
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    roles: tuple[str, ...],
    status: int,
) -> None:
    form = {**full_form(client, planned), "include": [planned.lines["trim"]]}
    before = _stored(factory, planned)
    with TestClient(app, follow_redirects=False) as other:
        login_as(*roles, on=other)
        resp = _autosave(other, planned, form)
    assert resp.status_code == status
    assert _stored(factory, planned) == before


def test_cleared_estimate_is_highlighted_and_blocks_submit(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    odd = planned.lines["odd"]
    assert _autosave(client, planned, full_form(client, planned)).status_code == 200
    assert 'value="500.00"' in client.get(f"/units/{planned.unit_id}/plan").text

    cleared = _autosave(client, planned, full_form(client, planned, odd_estimate=""))
    assert cleared.status_code == 200
    assert "2,672.00" in cleared.text  # the dropped 500 is not still counted

    html = client.get(f"/units/{planned.unit_id}/plan").text
    field = re.search(rf'<input[^>]*id="edit-{odd}-estimate"[^>]*>', html, re.S)
    assert field and 'value=""' in field.group(0)
    assert f'href="#line-{odd}"' in html
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/submit",
        full_form(client, planned, odd_estimate=""),
    )
    assert resp.status_code == 422
    assert "Add a materials estimate" in resp.text
    assert _stage(factory, planned.unit_id) == "planned"


_NEXT_TOKEN = re.compile(
    r'name="choices_seen" value="([0-9a-f.]{33})" id="choices-seen"[^>]*hx-swap-oob="true"'
)


def test_a_second_tab_cannot_overwrite_saved_choices(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint, odd = planned.lines["paint"], planned.lines["odd"]
    first_tab = {**full_form(client, planned), "include": [paint, odd]}
    second_tab = {**full_form(client, planned), "include": [paint]}  # loaded before the save
    assert _autosave(client, planned, first_tab).status_code == 200
    before = _stored(factory, planned)

    resp = _autosave(client, planned, second_tab)

    assert resp.status_code == 409
    assert "this unit changed" in resp.text.lower()
    assert "Choices saved" not in resp.text
    assert not _NEXT_TOKEN.search(resp.text)  # no fresh token for the page that is behind
    assert _stored(factory, planned) == before


def test_each_save_hands_the_page_the_token_for_the_next_one(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint, trim, odd = (planned.lines[n] for n in ("paint", "trim", "odd"))
    html = client.get(f"/units/{planned.unit_id}/plan").text
    assert html.count('id="choices-seen"') == 1 and "hx-swap-oob" not in html
    form = full_form(client, planned)

    first = _autosave(client, planned, form)
    token = _NEXT_TOKEN.search(first.text)
    assert token
    form["choices_seen"] = token.group(1)  # what htmx puts back into the same page
    form["include"] = [paint, odd]
    second = _autosave(client, planned, form)

    assert second.status_code == 200 and "Choices saved" in second.text
    assert _stored(factory, planned)[trim][0] is False
    latest = _NEXT_TOKEN.search(second.text)
    assert latest
    assert page_tokens(client, planned.unit_id)["choices_seen"] == latest.group(1)


# --- submit -----------------------------------------------------------------------------------


def test_submit_under_threshold_approves_and_drafts_pos(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", full_form(client, planned))
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{planned.unit_id}/plan"
    assert _stage(factory, planned.unit_id) == "approved"
    with factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one()
        assert approval.decision == "auto"
        assert approval.total == Decimal("3172.00")
        pos = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == planned.unit_id)).all()
        assert pos and all(po.status == "draft" for po in pos)
    page = client.get(f"/units/{planned.unit_id}/plan")
    assert "approved" in page.text.lower()
    assert f"/units/{planned.unit_id}/pos/" in page.text


def test_submit_over_threshold_goes_to_inbox(
    app: FastAPI,
    login_as: LoginAs,
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    form = full_form(client, planned, odd_estimate="20000")
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)
    assert resp.status_code == 303
    assert _stage(factory, planned.unit_id) == "awaiting_am_approval"
    with factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one()
        assert approval.decision == "pending"
        assert approval.total == Decimal("22672.00")
    with TestClient(app, follow_redirects=False) as am_client:
        login_as("asset_manager", on=am_client)
        inbox = am_client.get("/approvals")
    assert inbox.status_code == 200
    assert "22,672.00" in inbox.text
    assert f"/units/{planned.unit_id}/plan" in inbox.text
    page = client.get(f"/units/{planned.unit_id}/plan")
    assert "waiting for the asset manager" in page.text.lower()
    assert "stage_seen" not in page.text  # no editing while it waits


def test_stale_submit_is_409(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    """Two tabs: the first submits; the second, still showing the old stage, is refused."""
    stale = full_form(client, planned)
    first = post_form(client, f"/units/{planned.unit_id}/plan/submit", full_form(client, planned))
    assert first.status_code == 303
    second = post_form(client, f"/units/{planned.unit_id}/plan/submit", stale)
    assert second.status_code == 409
    assert "this unit changed" in second.text.lower()
    assert "reload" in second.text.lower()
    with factory() as s:  # one effect only
        assert (
            len(s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).all()) == 1
        )
        events = s.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == planned.unit_id, StageEvent.event == "scope_submitted"
            )
        ).all()
        assert len(events) == 1


def test_submit_over_choices_saved_since_the_page_read_them_is_409(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    behind = full_form(client, planned)
    newer = {**full_form(client, planned), "include": [planned.lines["paint"]]}
    assert "Choices saved" in _autosave(client, planned, newer).text
    saved = _stored(factory, planned)

    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", behind)

    assert resp.status_code == 409
    assert "this unit changed" in resp.text.lower()
    assert _stored(factory, planned) == saved
    assert _stage(factory, planned.unit_id) == "planned"


def test_submit_goes_through_when_the_pages_own_save_landed_unseen(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    """A save is stored but its answer never reaches the page: Submit carries the old
    ``choices_seen`` with exactly the stored choices, so nothing is overwritten."""
    paint, odd = planned.lines["paint"], planned.lines["odd"]
    form = full_form(client, planned, odd_estimate="250.5")
    form["include"] = [paint, odd]
    assert "Choices saved" in _autosave(client, planned, form).text

    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)

    assert resp.status_code == 303
    assert _stage(factory, planned.unit_id) != "planned"


def test_submit_without_the_saved_choices_token_is_refused(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    del form["choices_seen"]

    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)

    assert resp.status_code == 422
    assert _stage(factory, planned.unit_id) == "planned"


def test_only_a_plan_page_that_can_submit_loads_the_script_that_holds_submit(
    client: TestClient, login_as: LoginAs, planned: PlannedUnit
) -> None:
    assert "/static/plan.js" in client.get(f"/units/{planned.unit_id}/plan").text
    login_as("asset_manager")
    assert "/static/plan.js" not in client.get(f"/units/{planned.unit_id}/plan").text


def test_the_script_holds_submit_while_a_save_is_on_its_way(client: TestClient) -> None:
    """What it holds is driven in test_plan_hold_js.py; this pins that it is what's served."""
    js = client.get("/static/plan.js").text
    assert "form.htmx-request" in js and '"htmx:confirm"' in js and "preventDefault()" in js


def test_submit_after_the_planner_replaced_the_lines_is_409(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    stale = full_form(client, planned)
    with factory() as s:  # a re-plan: new line ids, same stage
        for line in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == planned.unit_id)):
            line.id = line.id[:-4] + "ffff"
        s.commit()
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", stale)
    assert resp.status_code == 409
    assert "this unit changed" in resp.text.lower()
    assert _stage(factory, planned.unit_id) == "planned"


def test_submit_without_the_stale_check_fields_is_422(
    client: TestClient, planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    del form["stage_seen"]
    assert post_form(client, f"/units/{planned.unit_id}/plan/submit", form).status_code == 422


def test_only_the_units_pm_submits(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    client: TestClient,
) -> None:
    form = full_form(client, planned)
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):
        with TestClient(app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = post_form(other, f"/units/{planned.unit_id}/plan/submit", form)
        assert resp.status_code == status, roles
    assert _stage(factory, planned.unit_id) == "planned"


def test_asset_manager_cannot_submit_403(
    app: FastAPI, login_as: LoginAs, planned: PlannedUnit, client: TestClient
) -> None:
    form = full_form(client, planned)
    with TestClient(app, follow_redirects=False) as am:
        login_as("asset_manager", on=am)
        assert post_form(am, f"/units/{planned.unit_id}/plan/submit", form).status_code == 403


def test_submit_with_a_missing_estimate_is_422(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = full_form(client, planned, odd_estimate="")
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)
    assert resp.status_code == 422
    assert "estimate" in resp.text.lower()
    assert _stage(factory, planned.unit_id) == "planned"


def test_submit_with_an_empty_scope_is_422(client: TestClient, planned: PlannedUnit) -> None:
    form = full_form(client, planned)
    form["include"] = []
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)
    assert resp.status_code == 422
    assert "scope is empty" in resp.text


def test_submit_ignores_item_and_estimate_fields_the_form_no_longer_has(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    """Items and estimates change only through a line's panel, which records old and new."""
    paint, odd = planned.lines["paint"], planned.lines["odd"]
    form = {**full_form(client, planned), f"swap_{paint}": "PNT-003", f"estimate_{odd}": "1"}

    assert post_form(client, f"/units/{planned.unit_id}/plan/submit", form).status_code == 303

    stored = _stored(factory, planned)
    assert stored[paint][1] == "PNT-002"
    assert stored[odd][2] == Decimal("500")


def test_an_item_swapped_in_the_panel_is_priced_in_code_and_submitted(
    client: TestClient, factory: sessionmaker[Session], web_settings: Settings, planned: PlannedUnit
) -> None:
    _save_line(client, factory, planned, planned.lines["paint"], sku="PNT-003")
    form = full_form(client, planned)
    assert post_form(client, f"/units/{planned.unit_id}/plan/submit", form).status_code == 303
    ref = load_reference(web_settings)
    best = next(i for i in ref.catalog.active(TODAY) if i.sku == "PNT-003")
    expected = line_cost(Decimal("420"), best, ref.labor["L-PNT-WALL"])
    with factory() as s:
        line = s.get(ScopeLine, planned.lines["paint"])
        assert line is not None
        assert line.primary_sku == "PNT-003"
        assert line.total == expected.total


def test_submit_with_another_units_line_id_is_422(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
) -> None:
    other = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code="U-PLAN-2")
    form = full_form(client, planned)
    form["include"] = [other.lines["paint"]]
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)
    assert resp.status_code == 422
    assert _stage(factory, planned.unit_id) == "planned"
    assert _stage(factory, other.unit_id) == "planned"


def test_submit_on_an_unknown_unit_is_404(client: TestClient, pm: User) -> None:
    resp = post_form(
        client,
        "/units/nope/plan/submit",
        {"stage_seen": "planned", "lines_seen": "x", "choices_seen": "x"},
    )
    assert resp.status_code == 404


def test_submit_needs_csrf(client: TestClient, planned: PlannedUnit) -> None:
    form = full_form(client, planned)
    resp = client.post(f"/units/{planned.unit_id}/plan/submit", data=form)  # type: ignore[arg-type]
    assert resp.status_code == 403


def test_rejected_plan_shows_the_note_and_can_be_resubmitted(
    app: FastAPI,
    login_as: LoginAs,
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    post_form(
        client,
        f"/units/{planned.unit_id}/plan/submit",
        full_form(client, planned, odd_estimate="20000"),
    )
    with factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one()
        approval_id = approval.id
    with TestClient(app, follow_redirects=False) as am:
        login_as("asset_manager", on=am)
        resp = post_form(
            am, f"/approvals/{approval_id}/decide", {"decision": "reject", "note": "Too pricey <b>"}
        )
        assert resp.status_code == 303
    page = client.get(f"/units/{planned.unit_id}/plan")
    assert "Too pricey &lt;b&gt;" in page.text
    assert _stage(factory, planned.unit_id) == "planned"
    again = post_form(client, f"/units/{planned.unit_id}/plan/submit", full_form(client, planned))
    assert again.status_code == 303
    assert _stage(factory, planned.unit_id) == "approved"


def test_tokens_helper_reads_both_fields(client: TestClient, planned: PlannedUnit) -> None:
    tokens = page_tokens(client, planned.unit_id)
    assert tokens["stage_seen"] == "planned"
    assert re.fullmatch(r"[0-9a-f]{16}", tokens["lines_seen"])


def test_stale_tab_after_a_rejection_and_reopen_is_409(
    app: FastAPI,
    login_as: LoginAs,
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    """A tab opened before the first submit must not resubmit after the asset manager's no."""
    stale = full_form(client, planned, odd_estimate="20000")  # stage "planned", no approval yet
    post_form(
        client,
        f"/units/{planned.unit_id}/plan/submit",
        full_form(client, planned, odd_estimate="20000"),
    )
    with factory() as s:
        approval_id = (
            s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one().id
        )
    with TestClient(app, follow_redirects=False) as am:
        login_as("asset_manager", on=am)
        post_form(am, f"/approvals/{approval_id}/decide", {"decision": "reject", "note": "no"})
    assert _stage(factory, planned.unit_id) == "planned"  # same stage as the stale tab saw
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", stale)
    assert resp.status_code == 409
    assert _stage(factory, planned.unit_id) == "planned"


def test_unknown_selected_line_ids_are_refused_without_echoing_them(
    client: TestClient, planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    form["include"] = [*form["include"], "X" * 5000]  # type: ignore[list-item]
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", form)
    assert resp.status_code == 422
    assert "XXXXX" not in resp.text


def test_total_of_an_empty_selection_says_to_include_a_line(
    client: TestClient, planned: PlannedUnit
) -> None:
    empty = post_form(client, f"/units/{planned.unit_id}/plan/_total", {})
    assert "at least one line" in empty.text.lower()
    assert "approved when you submit" not in empty.text


def test_total_of_only_an_unpriced_line_asks_for_the_estimate(
    client: TestClient, planned: PlannedUnit
) -> None:
    resp = post_form(
        client, f"/units/{planned.unit_id}/plan/_total", {"include": [planned.lines["odd"]]}
    )
    assert "estimate" in resp.text.lower()
    assert "greater than 0" not in resp.text


# --- included lines that still need a price ---------------------------------------------------


def test_total_links_each_line_missing_a_price(client: TestClient, planned: PlannedUnit) -> None:
    form = full_form(client, planned, odd_estimate="")
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
    assert resp.status_code == 200
    assert f'href="#line-{planned.lines["odd"]}"' in resp.text
    assert "Living: " in resp.text  # the link says which line
    assert f'href="#line-{planned.lines["paint"]}"' not in resp.text


def test_total_with_every_price_links_nothing(client: TestClient, planned: PlannedUnit) -> None:
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", full_form(client, planned))
    assert 'href="#line-' not in resp.text


def test_plan_lines_carry_anchor_and_procurement_class(
    client: TestClient, planned: PlannedUnit
) -> None:
    html = client.get(f"/units/{planned.unit_id}/plan").text
    assert f'id="line-{planned.lines["odd"]}"' in html
    assert 'class="plan-line is-procurement' in html
    assert html.count("is-procurement") == 1
    assert 'class="input estimate-input"' in html


def test_plan_css_outlines_an_included_line_with_an_empty_estimate() -> None:
    css = (STATIC / "plan.css").read_text(encoding="utf-8")
    selector = (
        '.plan-line.is-procurement:has(input[name="include"]:checked)'
        ":has(.estimate-input:placeholder-shown)"
    )
    assert selector in css
    assert 'content: "Needs a price"' in css


# --- the list view, grouping and sorting -------------------------------------------------------


def _plan_html(client: TestClient, planned: PlannedUnit, query: str = "") -> str:
    resp = client.get(f"/units/{planned.unit_id}/plan{query}")
    assert resp.status_code == 200, resp.text[:300]
    return resp.text


def _panel_form_tags(html: str) -> list[str]:
    tags = re.findall(r'<form id="edit-[^"]+"[^>]*>', html)
    assert tags
    return tags


def test_list_view_renders_rows_and_group_headers(client: TestClient, planned: PlannedUnit) -> None:
    html = _plan_html(client, planned, "?view=list&group=room")

    assert '<table class="data-table plan-table">' in html and 'class="tier-grid"' not in html
    for line_id in planned.lines.values():
        assert f'<tr id="line-{line_id}"' in html
        assert f'id="edit-{line_id}-description"' in html  # its edit panel, in the row below
    headings = re.findall(r'<th scope="rowgroup"[^>]*>\s*([^<]+?)\s*<span', html)
    assert "Kitchen" in headings
    assert re.search(r'id="group-sum-kitchen">\d+ lines? · [\d,]+\.\d\d<', html)
    for column in ("Included", "Tier", "Room", "Description", "Quantity", "Supply", "Total"):
        assert f">{column}</th>" in html, column


def test_controls_work_without_js_via_query(client: TestClient, planned: PlannedUnit) -> None:
    url = f"/units/{planned.unit_id}/plan"
    fresh = client.get(url)
    assert "plan_view" not in fresh.headers.get("set-cookie", "")
    assert re.search(rf'<form class="plan-controls" method="get" action="{url}"', fresh.text)
    assert re.search(r'name="view" value="tiers" checked', fresh.text)

    chosen = client.get(f"{url}?view=list&group=room&sort=total")

    cookie = chosen.headers["set-cookie"].lower()
    assert "plan_view=list.room.total" in cookie
    for part in ("path=/units", "samesite=lax", "httponly", "max-age=31536000"):
        assert part in cookie, part
    assert re.search(r'name="view" value="list" checked', chosen.text)
    assert re.search(r'name="group" value="room" checked', chosen.text)
    assert re.search(r'<option value="total" selected', chosen.text)
    # remembered: the bare address shows the same view
    again = _plan_html(client, planned)
    assert '<table class="data-table plan-table">' in again
    # nonsense in the address changes nothing and breaks nothing
    junk = _plan_html(client, planned, "?view=%3Cscript%3E&group=&sort=zzz")
    assert (
        '<table class="data-table plan-table">' in junk
        and "<script>" not in junk.split("</head>")[1]
    )


def test_list_view_include_checkbox_still_autosaves(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    html = _plan_html(client, planned, "?view=list&group=tier")
    assert 'hx-trigger="change target:[name=include]"' in html
    assert 'name="view" value="list"' in html
    form = full_form(client, planned)
    trim = planned.lines["trim"]
    ticked = [i for i in form["include"] if i != trim]  # type: ignore[attr-defined]

    resp = _autosave(client, planned, {**form, "include": ticked, "view": "list", "group": "tier"})

    assert resp.status_code == 200, resp.text[:300]
    assert "Choices saved" in resp.text
    with factory() as s:
        assert s.get(ScopeLine, trim).included is False  # type: ignore[union-attr]
    # the headings the list shows are brought up to date, and no tier column it doesn't show
    assert re.search(r'id="group-sum-high" hx-swap-oob="true">', resp.text)
    assert "tier-sub-" not in resp.text


def test_edit_panel_from_list_row_saves(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    html = _plan_html(client, planned, "?view=list")
    # A saved row can move or change its group's total, so the whole page is reloaded.
    assert not any("hx-post" in tag for tag in _panel_form_tags(html))
    paint = planned.lines["paint"]

    _save_line(client, factory, planned, paint, description="Two coats, eggshell")

    assert re.search(
        rf'<tr id="line-{paint}".*?Two coats, eggshell.*?</tr>', _plan_html(client, planned), re.S
    )


def test_tiers_view_grouped_by_room_has_room_headings_in_each_column(
    client: TestClient, planned: PlannedUnit
) -> None:
    html = _plan_html(client, planned, "?view=tiers&group=room")

    assert 'class="tier-grid"' in html
    assert re.search(r'id="group-sum-(high|medium|low)-kitchen"', html)
    assert not any("hx-post" in tag for tag in _panel_form_tags(html))
    form = full_form(client, planned)
    resp = _autosave(client, planned, {**form, "view": "tiers", "group": "room"})
    assert re.search(r'id="group-sum-(high|medium|low)-kitchen" hx-swap-oob="true">', resp.text)
    assert 'id="tier-sub-high"' in resp.text


def test_default_view_still_saves_a_line_in_place(client: TestClient, planned: PlannedUnit) -> None:
    html = _plan_html(client, planned)
    assert all("hx-post" in tag for tag in _panel_form_tags(html))
    assert "group-sum-" not in html


def test_sorting_by_total_orders_the_rows(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    _save_line(
        client, factory, planned, planned.lines["trim"], supply="supply_install", si_price="9000"
    )

    html = _plan_html(client, planned, "?view=list&group=tier&sort=total")

    rows = re.findall(r'<tr id="line-([^"]+)"', html)
    with factory() as s:
        trim = s.get(ScopeLine, planned.lines["trim"])
        assert trim is not None
        same_tier = {
            r.id: r.total for r in s.scalars(select(ScopeLine).where(ScopeLine.tier == trim.tier))
        }
    ordered = [same_tier[i] for i in rows if i in same_tier]
    assert ordered == sorted(ordered, reverse=True) and rows[rows.index(trim.id)] == trim.id
    assert "price 9,000.00" in html


# --- the budget bar ----------------------------------------------------------------------------


def _bar(html: str) -> str:
    found = re.search(r'<div id="budget-bar".*?</div>', html, re.S)
    assert found
    return found.group(0)


def test_bar_has_no_style_attribute(client: TestClient, planned: PlannedUnit) -> None:
    bar = _bar(_plan_html(client, planned))

    assert "style=" not in bar  # the CSP forbids it: the geometry is in SVG attributes
    assert 'viewBox="0 0 1000 24"' in bar and 'role="img"' in bar
    label = re.search(r'aria-label="([^"]+)"', bar)
    assert label and re.fullmatch(
        r"USD [\d,.]+ included · company limit USD 15,000\.00", label.group(1)
    )
    assert f">{label.group(1)}</p>" in bar  # the same words are written out below it
    assert "is-over" not in bar


@pytest.mark.parametrize("query", ["", "?view=list"])
def test_bar_turns_over_when_the_total_passes_the_budget(
    client: TestClient, planned: PlannedUnit, query: str
) -> None:
    saved = post_form(client, f"/units/{planned.unit_id}/budget", {"budget": "1000"})
    assert saved.status_code == 303

    bar = _bar(_plan_html(client, planned, query))

    assert 'class="budget is-over"' in bar
    assert "budget USD 1,000.00" in bar and "Over the budget" in bar


def test_a_tick_brings_the_bar_up_to_date(client: TestClient, planned: PlannedUnit) -> None:
    form = full_form(client, planned)

    resp = _autosave(client, planned, {**form, "include": [planned.lines["paint"]]})

    assert re.search(r'<div id="budget-bar" class="budget" hx-swap-oob="true">', resp.text)
    unsaved = post_form(
        client, f"/units/{planned.unit_id}/plan/_total", {"include": [planned.lines["paint"]]}
    )
    assert "budget-bar" not in unsaved.text  # pricing alone changes nothing on the page
