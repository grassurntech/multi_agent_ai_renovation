"""Functional QA of user testing batch 3, PR 2: the list view, grouping, sorting and the bar.

The strict ``xfail`` tests pin open findings; each starts to fail the run once its bug is fixed,
so the marker is removed with the fix.
"""

import html as htmllib
import re
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    PlannedUnit,
    full_form,
    make_planned_unit,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Approval, ScopeLine, Unit, User

pytestmark = pytest.mark.usefixtures("pin_today")

LIST = '<table class="data-table plan-table">'


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


def _page(client: TestClient, planned: PlannedUnit, query: str = "") -> str:
    resp = client.get(f"/units/{planned.unit_id}/plan{query}")
    assert resp.status_code == 200, resp.text[:300]
    return resp.text


def _sums(html: str) -> dict[str, str]:
    return dict(re.findall(r'id="group-sum-([^"]+)"[^>]*>([^<]*)</span>', html))


def _bar_text(html: str) -> str:
    found = re.search(r'<p class="budget-text">([^<]*)</p>', html)
    assert found
    return found.group(1)


def _row(html: str, line_id: str) -> list[str]:
    """The text of each cell of a line's row in the list view."""
    found = re.search(rf'<tr id="line-{line_id}".*?</tr>', html, re.S)
    assert found
    cells = re.findall(r"<td[^>]*>(.*?)</td>", found.group(0), re.S)
    return [" ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", c)).split()) for c in cells]


# --- behaviour that holds ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "layout", [("list", "room"), ("list", "tier"), ("tiers", "room")], ids="-".join
)
def test_a_tick_answers_with_the_same_figures_a_reload_shows(
    client: TestClient, planned: PlannedUnit, layout: tuple[str, str]
) -> None:
    view, group = layout
    query = f"?view={view}&group={group}"
    form = full_form(client, planned)
    keep = [planned.lines["paint"], planned.lines["spare"], planned.lines["odd"]]

    saved = post_form(
        client,
        f"/units/{planned.unit_id}/plan/_total",
        {**form, "include": keep, "view": view, "group": group},
    )
    assert saved.status_code == 200, saved.text[:300]
    reloaded = _page(client, planned, query)

    assert _sums(saved.text) == _sums(reloaded)
    assert _sums(saved.text)
    assert _bar_text(saved.text) == _bar_text(reloaded)
    assert _bar_text(reloaded).startswith("USD 1,702.00 included")  # 601 + 601 + 500


@pytest.mark.parametrize("view", ["list", "tiers"])
def test_unticking_everything_saves_and_zeroes_the_headings_and_the_bar(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, view: str
) -> None:
    form = full_form(client, planned)

    saved = post_form(
        client,
        f"/units/{planned.unit_id}/plan/_total",
        {**form, "include": [], "view": view, "group": "room"},
    )

    assert saved.status_code == 200
    assert _sums(saved.text) and all(s.endswith("· 0.00") for s in _sums(saved.text).values())
    assert _bar_text(saved.text).startswith("USD 0.00 included")
    with factory() as s:
        assert not any(line.included for line in s.scalars(select(ScopeLine)))


def test_a_stale_tick_from_the_list_is_refused_and_writes_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    old = {**full_form(client, planned), "view": "list", "group": "tier"}
    url = f"/units/{planned.unit_id}/plan/_total"
    assert post_form(client, url, {**old, "include": [planned.lines["paint"]]}).status_code == 200

    stale = post_form(client, url, {**old, "include": [planned.lines["trim"]]})

    assert stale.status_code == 409
    with factory() as s:
        included = {line.id for line in s.scalars(select(ScopeLine)) if line.included}
    assert included == {planned.lines["paint"]}


def test_submitting_from_the_list_view_submits_the_scope(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    _page(client, planned, "?view=list&group=room&sort=total")

    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/submit",
        {**form, "view": "list", "group": "room"},
    )

    assert resp.status_code == 303, resp.text[:300]
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None and unit.stage == "approved"
    after = _page(client, planned)  # remembered view, submitted scope
    assert LIST in after and 'name="include"' not in after
    assert _bar_text(after).startswith("USD 3,172.00 included")


def test_a_refused_edit_from_the_list_reopens_that_rows_panel(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    _page(client, planned, "?view=list")
    paint = planned.lines["paint"]

    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{paint}",
        panel_fields(factory, paint, quantity="-1"),
    )

    assert resp.status_code == 422
    assert LIST in resp.text
    assert resp.text.count('<details class="line-edit" open>') == 1
    assert "Enter a quantity above 0" in resp.text


def test_asset_manager_edits_from_the_list_and_the_waiting_total_follows(
    app: FastAPI,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.budget = Decimal("1000")
        s.commit()
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    with TestClient(app, follow_redirects=False) as am:
        login_as("asset_manager", on=am)
        page = _page(am, planned, "?view=list&group=tier")
        assert LIST in page and 'name="include"' not in page
        dish = planned.lines["dish"]
        assert f'id="edit-{dish}-description"' in page

        resp = post_form(
            am,
            f"/units/{planned.unit_id}/plan/lines/{dish}",
            panel_fields(factory, dish, included="no"),
        )
        assert resp.status_code == 303, resp.text[:300]
        after = _page(am, planned)

    assert _row(after, dish)[0] == "No"
    assert _bar_text(after).startswith("USD 2,493.00 included · budget USD 1,000.00")
    assert 'class="budget is-over"' in after
    with factory() as s:
        approval = s.scalars(select(Approval)).one()
        assert approval.total == Decimal("2493.00")


def test_another_pm_asking_for_a_view_gets_not_found_and_no_cookie(
    app: FastAPI, login_as: LoginAs, planned: PlannedUnit
) -> None:
    with TestClient(app, follow_redirects=False) as other:
        login_as("pm", on=other)
        resp = other.get(f"/units/{planned.unit_id}/plan?view=list")

    assert resp.status_code == 404
    assert "plan_view" not in resp.headers.get("set-cookie", "")


@pytest.mark.parametrize(
    "cookie", ["", "....", "list", "a.b.c", "list.room.total.x", "x" * 3000, "list;room"]
)
def test_a_broken_view_cookie_still_shows_the_plan(
    client: TestClient, planned: PlannedUnit, cookie: str
) -> None:
    client.cookies.set("plan_view", cookie, path="/units")

    assert 'class="tier-grid"' in _page(client, planned)


# --- open findings -----------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["?view=list&group=tier", "?view=tiers&group=room"])
def test_a_refused_save_that_reloads_the_page_leads_the_reader_to_the_error(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, query: str
) -> None:
    page = _page(client, planned, query)
    spare = planned.lines["spare"]
    form = re.search(rf'<form id="edit-{spare}"[^>]*>', page)
    assert form and "hx-post" not in form.group(0)

    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{spare}",
        panel_fields(factory, spare, quantity="0"),
    )

    assert resp.status_code == 422
    jumps = f'/plan/lines/{spare}#line-{spare}"' in page  # the browser keeps the fragment
    focuses = "autofocus" in resp.text
    says_so_at_the_top = 'role="alert"' in resp.text.split('class="plan-controls"')[0]
    assert jumps or focuses or says_so_at_the_top


def test_the_list_marks_an_overridden_labor_rate(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    saved = post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{paint}",
        panel_fields(factory, paint, labor_rate="9.00"),
    )
    assert saved.status_code == 303
    assert "(own rate)" in _page(client, planned, "?view=tiers")

    cell = _row(_page(client, planned, "?view=list"), paint)[6]

    assert re.search(r"own|overrid", cell, re.I), cell


@pytest.mark.xfail(
    strict=True,
    reason="Low: the default Tiers view saves a card in place even when the sort would move it",
)
def test_a_save_that_changes_the_sort_order_redraws_the_page(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    page = _page(client, planned, "?view=tiers&group=tier&sort=total")
    paint = planned.lines["paint"]  # 601.00, below floor (1,188.00) in the High column
    assert page.index(f'id="line-{planned.lines["floor"]}"') < page.index(f'id="line-{paint}"')
    tag = re.search(rf'<form id="edit-{paint}"[^>]*>', page)
    assert tag
    if "hx-post" not in tag.group(0):
        return  # a full reload re-sorts

    choices = re.search(r'name="choices_seen" value="([^"]*)"', page)
    assert choices
    fields = panel_fields(factory, paint, supply="supply_install", si_price="9999")
    resp = client.post(
        f"/units/{planned.unit_id}/plan/lines/{paint}",
        data={
            **fields,
            "choices_seen": choices.group(1),
            "csrf_token": re.search(r'name="csrf-token" content="([^"]+)"', page).group(1),  # type: ignore[union-attr]
        },
        headers={"HX-Request": "true"},
    )

    assert resp.headers.get("HX-Refresh") == "true"  # paint now sorts first


@pytest.mark.xfail(
    strict=True,
    reason="Low: after Back the browser restores the view controls, which then disagree with "
    "the page shown (the form lacks autocomplete=off)",
)
def test_the_view_controls_always_show_what_the_page_shows(
    client: TestClient, planned: PlannedUnit
) -> None:
    form = re.search(r'<form class="plan-controls"[^>]*>', _page(client, planned))
    assert form

    assert 'autocomplete="off"' in form.group(0)


@pytest.mark.xfail(
    strict=True,
    reason="Low: a submitted line with labor but no stored rate (any line from before "
    "migration 0007) shows a dash under 'Rate or price'",
)
def test_a_submitted_line_with_labor_shows_a_rate(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    planned: PlannedUnit,
) -> None:
    paint = planned.lines["paint"]
    with factory() as s:
        line = s.get(ScopeLine, paint)
        assert line is not None and line.labor_rate is None and line.labor > 0  # as migrated
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)

    cells = _row(_page(client, planned, "?view=list"), paint)

    assert cells[6] != "—", cells
