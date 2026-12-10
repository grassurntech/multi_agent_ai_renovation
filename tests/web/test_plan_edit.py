"""Editing, adding and deleting plan lines from the plan page (user testing batch 3)."""

import re
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from plan_support import (
    PlannedUnit,
    make_planned_unit,
    page_tokens,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Activity, Approval, ScopeLine, Unit, User
from reno_agents.services.scope_edit import line_version
from reno_agents.web.routes.plan import STALE_MESSAGE

pytestmark = pytest.mark.usefixtures("pin_today")

HTMX = {"HX-Request": "true"}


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


def _line(factory: sessionmaker[Session], line_id: str) -> ScopeLine:
    with factory() as s:
        line = s.get(ScopeLine, line_id)
        assert line is not None
        return line


def _path(unit_id: str, line_id: str) -> str:
    return f"/units/{unit_id}/plan/lines/{line_id}"


def _htmx_post(client: TestClient, path: str, data: dict[str, str]) -> Response:
    """POST as htmx does. A panel save also carries the page's ``choices_seen``: the current
    one unless ``data`` brings its own."""
    unit_id = path.split("/")[2]
    if "/plan/lines/" in path and "choices_seen" not in data:
        data = {**data, "choices_seen": page_tokens(client, unit_id)["choices_seen"]}
    return client.post(path, data={**data, "csrf_token": csrf(client)}, headers=HTMX)


def _actions(factory: sessionmaker[Session], unit_id: str) -> list[str]:
    with factory() as s:
        rows = s.scalars(select(Activity).where(Activity.unit_id == unit_id))
        return [row.action for row in rows if row.action.startswith("scope_line")]


NEW_LINE = {
    "description": "Deep clean the oven",
    "room": "Kitchen",
    "tier": "low",
    "task_code": "",
    "quantity": "1",
    "qty_unit": "each",
    "supply": "supply_install",
    "sku": "",
    "estimate": "",
    "labor_rate": "",
    "si_price": "120",
    "included": "yes",
    "issue_id": "",
}


# --- editing -----------------------------------------------------------------------------------


def test_pm_edits_line_and_total_updates(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    resp = post_form(
        client,
        _path(planned.unit_id, paint),
        panel_fields(factory, paint, supply="supply_install", si_price="900"),
    )
    assert resp.status_code == 303, resp.text[:300]
    line = _line(factory, paint)
    assert (line.supply_install, line.total, line.included) == (True, Decimal("900"), True)
    page = client.get(f"/units/{planned.unit_id}/plan").text
    # 3172.00 with an estimate of 500: here paint is 900 instead of 601, and "odd" has none yet
    assert "2,971.00" in page
    assert _actions(factory, planned.unit_id) == ["scope_line_edited"]


def test_no_js_edit_redirects_to_line_anchor(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    resp = post_form(
        client, _path(planned.unit_id, paint), panel_fields(factory, paint, description="Two coats")
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{planned.unit_id}/plan#line-{paint}"


def test_htmx_edit_returns_line_and_oob_total_and_choices_seen(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    resp = _htmx_post(
        client, _path(planned.unit_id, paint), panel_fields(factory, paint, description="Two coats")
    )
    assert resp.status_code == 200, resp.text[:300]
    html = resp.text
    assert "<html" not in html
    assert f'id="line-{paint}"' in html and "Two coats" in html
    assert re.search(r'id="plan-total"[^>]*hx-swap-oob', html)
    seen = re.search(r'name="choices_seen" value="([^"]+)" id="choices-seen"[^>]*hx-swap-oob', html)
    assert seen
    assert seen.group(1) == page_tokens(client, planned.unit_id)["choices_seen"]
    # the swapped card carries the new version, so it can be edited again at once
    assert f'value="{line_version(_line(factory, paint))}"' in html


def test_old_tab_checkbox_after_panel_save_is_stale(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    old_tab = page_tokens(client, planned.unit_id)
    paint = planned.lines["paint"]
    saved = post_form(
        client, _path(planned.unit_id, paint), panel_fields(factory, paint, description="Two coats")
    )
    assert saved.status_code == 303

    resp = post_form(
        client, f"/units/{planned.unit_id}/plan/_total", {**old_tab, "include": [paint]}
    )

    assert resp.status_code == 409
    assert _line(factory, planned.lines["trim"]).included is True  # nothing was written


def test_old_tab_submit_after_panel_save_is_stale(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    """The same boxes are ticked, but the old tab never saw the new price."""
    odd, paint = planned.lines["odd"], planned.lines["paint"]
    assert post_form(
        client, _path(planned.unit_id, odd), panel_fields(factory, odd, estimate="500")
    ).status_code == 303  # fmt: skip
    old_tab = page_tokens(client, planned.unit_id)
    fields = panel_fields(factory, paint, supply="supply_install", si_price="9000")
    assert post_form(client, _path(planned.unit_id, paint), fields).status_code == 303
    include = [planned.lines[n] for n in ("paint", "trim", "dish", "floor", "odd")]

    resp = post_form(
        client, f"/units/{planned.unit_id}/plan/submit", {**old_tab, "include": include}
    )

    assert resp.status_code == 409
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None and unit.stage == "planned"


def test_the_checkbox_save_hands_the_panel_its_new_version(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    """Untick a line, then edit it from the same page: that is not a stale edit."""
    trim = planned.lines["trim"]
    include = [planned.lines[n] for n in ("paint", "dish", "floor", "odd")]
    saved = _htmx_post(
        client,
        f"/units/{planned.unit_id}/plan/_total",
        {**page_tokens(client, planned.unit_id), "include": include},  # type: ignore[dict-item]
    )
    assert saved.status_code == 200, saved.text[:300]
    found = re.search(
        rf'name="line_seen" value="([^"]+)" form="edit-{trim}"[^>]*hx-swap-oob', saved.text
    )
    assert found, "the save didn't send the panel the line's new version"

    fields = {**panel_fields(factory, trim, description="Trim, later"), "line_seen": found.group(1)}
    assert post_form(client, _path(planned.unit_id, trim), fields).status_code == 303
    assert _line(factory, trim).included is False


def test_second_save_from_the_same_panel_is_stale(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    first = panel_fields(factory, paint, description="Two coats")
    second = {**first, "description": "Three coats"}
    assert post_form(client, _path(planned.unit_id, paint), first).status_code == 303

    resp = post_form(client, _path(planned.unit_id, paint), second)

    assert resp.status_code == 409
    assert STALE_MESSAGE in resp.text
    assert _line(factory, paint).description == "Two coats"


def test_edit_errors_return_422_with_field_message(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    bad = panel_fields(factory, paint, description="  ", quantity="-3")
    for send in (post_form, _htmx_post):
        resp = send(client, _path(planned.unit_id, paint), bad)
        assert resp.status_code == 422, resp.text[:300]
        assert "Describe the work." in resp.text
        assert "Enter a quantity above 0" in resp.text
        assert f'id="line-{paint}"' in resp.text
        assert 'value="-3"' in resp.text  # what was typed is still there to correct
    assert _line(factory, paint).measured_qty == Decimal("420")
    assert _actions(factory, planned.unit_id) == []


def test_money_field_accepts_dollar_and_commas(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    fields = panel_fields(factory, paint, supply="supply_install", si_price=" $ 1,250.50 ")
    assert post_form(client, _path(planned.unit_id, paint), fields).status_code == 303
    assert _line(factory, paint).si_price == Decimal("1250.50")

    bad = panel_fields(factory, paint, si_price="12000.5.5")
    resp = post_form(client, _path(planned.unit_id, paint), bad)
    assert resp.status_code == 422
    assert "Enter an amount" in resp.text
    assert _line(factory, paint).si_price == Decimal("1250.50")


def test_panel_shows_what_the_planner_proposed_and_the_history(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    with factory() as s:
        line = s.get(ScopeLine, paint)
        assert line is not None
        line.planner_original = {"description": line.description, "measured_qty": "420"}
        s.commit()
    fields = panel_fields(factory, paint, quantity="210", labor_rate="2")
    assert post_form(client, _path(planned.unit_id, paint), fields).status_code == 303

    page = client.get(f"/units/{planned.unit_id}/plan").text

    assert "Planner: 420" in page
    assert "420 → 210" in page
    assert "Rate overridden" in page


# --- adding and deleting -----------------------------------------------------------------------


def test_pm_adds_a_line_then_deletes_it(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    resp = post_form(client, f"/units/{planned.unit_id}/plan/lines", NEW_LINE)
    assert resp.status_code == 303, resp.text[:300]
    line_id = resp.headers["location"].rsplit("#line-", 1)[1]
    line = _line(factory, line_id)
    assert (line.source, line.total) == ("manual", Decimal("120"))
    page = client.get(f"/units/{planned.unit_id}/plan").text
    assert f'action="{_path(planned.unit_id, line_id)}/delete"' in page
    assert f'action="{_path(planned.unit_id, planned.lines["paint"])}/delete"' not in page

    resp = post_form(
        client, f"{_path(planned.unit_id, line_id)}/delete", {"line_seen": line_version(line)}
    )

    assert resp.status_code == 303
    with factory() as s:
        assert s.get(ScopeLine, line_id) is None
    assert sorted(_actions(factory, planned.unit_id)) == ["scope_line_added", "scope_line_deleted"]


def test_add_errors_return_422_with_the_form_open(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    resp = post_form(
        client, f"/units/{planned.unit_id}/plan/lines", {**NEW_LINE, "description": ""}
    )
    assert resp.status_code == 422
    assert "Describe the work." in resp.text
    with factory() as s:
        assert len(list(s.scalars(select(ScopeLine)))) == len(planned.lines)


def test_crafted_delete_of_planner_line_409_or_403(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    resp = post_form(
        client,
        f"{_path(planned.unit_id, paint)}/delete",
        {"line_seen": line_version(_line(factory, paint))},
    )
    assert resp.status_code == 403
    assert _line(factory, paint).description


def test_edit_other_units_line_404(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    other = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code="U-PLAN-2")
    theirs = other.lines["paint"]
    fields = panel_fields(factory, theirs, description="Crossed over")
    assert post_form(client, _path(planned.unit_id, theirs), fields).status_code == 404
    delete = {"line_seen": fields["line_seen"]}
    assert post_form(client, f"{_path(planned.unit_id, theirs)}/delete", delete).status_code == 404
    assert _line(factory, theirs).description != "Crossed over"


# --- the asset manager -------------------------------------------------------------------------


def _inbox_seen(client: TestClient) -> str:
    """The fingerprint the approvals inbox puts in its decide form."""
    found = re.search(r'name="seen" value="([0-9a-f]{16})"', client.get("/approvals").text)
    assert found
    return found.group(1)


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_a_decision_from_a_page_showing_older_figures_is_refused(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
    decision: str,
) -> None:
    submit_through_service(factory, web_settings, planned, pm_id=pm.id, odd_estimate="20000")
    paint = planned.lines["paint"]
    with factory() as s:
        [approval] = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id))
    decide = f"/approvals/{approval.id}/decide"
    with TestClient(app, follow_redirects=False) as am_client:
        login_as("asset_manager", on=am_client)
        old = _inbox_seen(am_client)
        fields = panel_fields(
            factory, paint, supply="supply_install", si_price="700", included="yes"
        )
        assert post_form(am_client, _path(planned.unit_id, paint), fields).status_code == 303

        refused = post_form(am_client, decide, {"decision": decision, "seen": old})

        assert refused.status_code == 409, refused.text[:300]
        assert "Reload" in refused.text
        with factory() as s:
            stored = s.get(Approval, approval.id)
            assert stored is not None and stored.decision == "pending"
        fresh = {"decision": decision, "seen": _inbox_seen(am_client)}
        assert post_form(am_client, decide, fresh).status_code == 303


def test_am_edits_awaiting_scope_then_approves(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    submit_through_service(factory, web_settings, planned, pm_id=pm.id, odd_estimate="20000")
    paint = planned.lines["paint"]
    with TestClient(app, follow_redirects=False) as am_client:
        am = login_as("asset_manager", on=am_client)
        page = am_client.get(f"/units/{planned.unit_id}/plan").text
        assert f'id="edit-{paint}"' in page
        assert 'name="include"' not in page  # the card checkbox is the PM's
        assert 'name="included"' in page

        fields = panel_fields(
            factory, paint, supply="supply_install", si_price="700", included="yes"
        )
        resp = post_form(am_client, _path(planned.unit_id, paint), fields)
        assert resp.status_code == 303, resp.text[:300]
        line = _line(factory, paint)
        assert (line.total, line.edited_by) == (Decimal("700"), am.id)

        with factory() as s:
            [approval] = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id))
        decided = post_form(
            am_client,
            f"/approvals/{approval.id}/decide",
            {"decision": "approve", "note": "", "seen": _inbox_seen(am_client)},
        )
        assert decided.status_code == 303, decided.text[:300]
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None and unit.stage == "approved"


def test_pm_cannot_edit_while_the_scope_waits_for_the_asset_manager(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    submit_through_service(factory, web_settings, planned, pm_id=pm.id, odd_estimate="20000")
    paint = planned.lines["paint"]
    resp = post_form(
        client, _path(planned.unit_id, paint), panel_fields(factory, paint, description="Sneaky")
    )
    assert resp.status_code == 403
    assert _line(factory, paint).description != "Sneaky"
    page = client.get(f"/units/{planned.unit_id}/plan").text
    assert f'id="edit-{paint}"' not in page


# --- the total box -----------------------------------------------------------------------------


def test_total_box_lists_missing_rate_and_si_price(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    with factory() as s:
        paint, odd = (s.get(ScopeLine, planned.lines[n]) for n in ("paint", "odd"))
        assert paint is not None and odd is not None
        paint.supply_install, paint.si_price = True, None
        paint.primary_sku = paint.substitution_group = paint.purchase_qty = None
        paint.fallback_skus = []
        paint.materials = paint.labor = paint.total = Decimal("0")
        odd.labor_rate = None
        s.commit()

    page = client.get(f"/units/{planned.unit_id}/plan").text

    start = page.index("plan-missing")
    box = page[start : page.index("</div>", start)]
    assert f'href="#line-{planned.lines["paint"]}"' in box
    assert "supply and install price" in box
    assert f'href="#line-{planned.lines["odd"]}"' in box
    assert "labor rate" in box and "materials estimate" in box


def _column(html: str, tier: str) -> str:
    """The out-of-band column summary in an htmx answer."""
    found = re.search(
        rf'<p class="tier-sub" id="tier-sub-{tier}" hx-swap-oob="true">([^<]*)<', html
    )
    assert found, html
    return found.group(1).strip()


def test_a_panel_save_redraws_the_column_summaries(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    fields = panel_fields(factory, paint, supply="supply_install", si_price="900")

    resp = _htmx_post(client, _path(planned.unit_id, paint), fields)

    assert resp.status_code == 200, resp.text[:300]
    assert _column(resp.text, "high") == "2 of 2 included · 2,088.00"


def test_the_checkbox_save_redraws_the_column_summaries(
    client: TestClient, planned: PlannedUnit
) -> None:
    kept = [planned.lines[n] for n in ("paint", "trim", "dish", "odd")]  # floor unticked
    form = {**page_tokens(client, planned.unit_id), "include": kept}

    resp = _htmx_post(client, f"/units/{planned.unit_id}/plan/_total", form)

    assert resp.status_code == 200, resp.text[:300]
    assert _column(resp.text, "high") == "1 of 2 included · 601.00"


def test_the_whole_page_has_each_column_summary_once(
    client: TestClient, planned: PlannedUnit
) -> None:
    html = client.get(f"/units/{planned.unit_id}/plan").text
    for tier in ("high", "medium", "low"):
        assert html.count(f'id="tier-sub-{tier}"') == 1
    assert "hx-swap-oob" not in html


@pytest.mark.parametrize("sends_token", [True, False])
def test_an_in_place_save_from_a_page_that_is_behind_reloads_it(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, sends_token: bool
) -> None:
    paint, trim = planned.lines["paint"], planned.lines["trim"]
    old_tab = page_tokens(client, planned.unit_id)
    others = [planned.lines[n] for n in ("paint", "dish", "floor", "odd")]  # trim left out
    elsewhere = _htmx_post(
        client,
        f"/units/{planned.unit_id}/plan/_total",
        {**page_tokens(client, planned.unit_id), "include": others},
    )
    assert elsewhere.status_code == 200

    fields = panel_fields(factory, paint, description="Two coats")
    seen = old_tab["choices_seen"] if sends_token else ""
    resp = _htmx_post(client, _path(planned.unit_id, paint), {**fields, "choices_seen": seen})

    assert (resp.status_code, resp.headers.get("HX-Refresh")) == (204, "true")
    assert _line(factory, paint).description == "Two coats"  # the save itself is good
    assert _line(factory, trim).included is False
    assert "choices-seen" not in resp.text


def test_each_panel_form_sends_the_pages_fingerprint(
    client: TestClient, planned: PlannedUnit
) -> None:
    html = client.get(f"/units/{planned.unit_id}/plan").text
    forms = re.findall(r'<form id="edit-[^"]+"[^>]*>', html)
    assert forms and all('hx-include="#choices-seen"' in form for form in forms)


def test_a_submitted_scope_shows_the_figures_it_was_submitted_with(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    """A line approved with no labor (priced while its task had no company rate, before lines
    stored a rate) keeps that figure on the page, even though the task has a rate now."""
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)  # approved at 3,172.00
    with factory() as s:
        line = s.get(ScopeLine, planned.lines["paint"])
        assert line is not None and line.status == "approved"
        left_out = line.labor
        line.labor_rate, line.labor, line.total = None, Decimal("0"), line.materials
        s.commit()
    assert left_out > 0

    html = client.get(f"/units/{planned.unit_id}/plan").text

    shown = re.search(r"Scope total</span>\s*<strong>USD ([0-9,.]+)</strong>", html)
    assert shown and shown.group(1) == f"{Decimal('3172') - left_out:,.2f}"


def test_the_browser_is_told_not_to_restore_old_ticks_after_a_reload(
    client: TestClient, planned: PlannedUnit
) -> None:
    """A stale page is reloaded; some browsers put the old form values back unless told not to."""
    html = client.get(f"/units/{planned.unit_id}/plan").text
    boxes = re.findall(r'<input type="checkbox"[^>]*name="include"[^>]*>', html)
    forms = re.findall(r'<form (?:class="plan-form"|id="edit-|id="add-line")[^>]*>', html)
    assert boxes and len(forms) > 2
    assert all('autocomplete="off"' in tag for tag in [*boxes, *forms])
