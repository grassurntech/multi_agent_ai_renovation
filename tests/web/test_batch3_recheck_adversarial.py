"""Adversarial re-check of the batch 3 fix pass (commit 6ebddd8).

A failing test is a reproduced problem; ``test_held_*`` attacks were refused.
"""

import dataclasses
import re
from collections.abc import Iterator
from decimal import Decimal
from types import MappingProxyType

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    TODAY,
    PlannedUnit,
    make_planned_unit,
    page_tokens,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    reference,
    start_work,
    submit_through_service,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Activity, Approval, ScopeLine, Unit, User
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services.coordination import link_procurement_line, mark_work_complete
from reno_agents.services.planning import ScopeSelection, submit_scope
from reno_agents.services.scope_edit import line_version

pytestmark = pytest.mark.usefixtures("pin_today")

HTMX = {"HX-Request": "true"}
NAMES = ["paint", "trim", "dish", "floor", "odd"]
_SEEN = re.compile(r'name="choices_seen" value="([^"]*)"')


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


@pytest.fixture
def am_client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _line(factory: sessionmaker[Session], line_id: str) -> ScopeLine:
    with factory() as s:
        line = s.get(ScopeLine, line_id)
        assert line is not None
        return line


def _path(unit_id: str, line_id: str) -> str:
    return f"/units/{unit_id}/plan/lines/{line_id}"


def _htmx(client: TestClient, path: str, data: dict[str, object]):  # type: ignore[no-untyped-def]
    return client.post(path, data={**data, "csrf_token": csrf(client)}, headers=HTMX)


def _estimate_odd(client: TestClient, factory: sessionmaker[Session], p: PlannedUnit) -> None:
    odd = p.lines["odd"]
    fields = panel_fields(factory, odd, estimate="500", labor_rate="0")
    assert post_form(client, _path(p.unit_id, odd), fields).status_code == 303


def _submit(client: TestClient, p: PlannedUnit, names: list[str] = NAMES):  # type: ignore[no-untyped-def]
    return post_form(
        client,
        f"/units/{p.unit_id}/plan/submit",
        {**page_tokens(client, p.unit_id), "include": [p.lines[n] for n in names]},
    )


# --- the decision fingerprint ---------------------------------------------------------------------


def _awaiting(client: TestClient, factory: sessionmaker[Session], p: PlannedUnit) -> str:
    _estimate_odd(client, factory, p)
    assert post_form(client, f"/units/{p.unit_id}/budget", {"budget": "1000"}).status_code == 303
    assert _submit(client, p).status_code == 303
    with factory() as s:
        return s.scalars(select(Approval).where(Approval.decision == "pending")).one().id


def _inbox_seen(client: TestClient, approval_id: str) -> str:
    page = client.get("/approvals").text
    form = page[page.index(f'action="/approvals/{approval_id}/decide"') :]
    found = re.search(r'name="seen" value="([^"]+)"', form[: form.index("</form>")])
    assert found, "the inbox form carries no fingerprint"
    return found.group(1)


@pytest.mark.parametrize("change", ["edit", "add", "delete", "same_total"])
@pytest.mark.parametrize("send", ["old", "omitted", "blank", "forged"])
def test_held_decision_after_any_change_is_refused(
    client: TestClient,
    am_client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    login_as: LoginAs,
    change: str,
    send: str,
) -> None:
    manual = {
        "description": "Extra",
        "room": "Kitchen",
        "tier": "low",
        "quantity": "1",
        "qty_unit": "each",
        "supply": "supply_install",
        "si_price": "50",
    }
    added = post_form(client, f"/units/{planned.unit_id}/plan/lines", manual)
    assert added.status_code == 303
    extra = added.headers["location"].split("#line-")[1]
    names = [*NAMES, "extra"]
    planned.lines["extra"] = extra
    _estimate_odd(client, factory, planned)
    assert post_form(client, f"/units/{planned.unit_id}/budget", {"budget": "1"}).status_code == 303
    assert _submit(client, planned, names).status_code == 303
    with factory() as s:
        approval_id = s.scalars(select(Approval).where(Approval.decision == "pending")).one().id
    login_as("asset_manager", on=am_client)
    old = _inbox_seen(am_client, approval_id)

    paint = planned.lines["paint"]
    if change == "edit":
        resp = post_form(
            am_client,
            _path(planned.unit_id, paint),
            panel_fields(factory, paint, supply="supply_install", si_price="9999", included="yes"),
        )
    elif change == "same_total":  # only the words change
        resp = post_form(
            am_client,
            _path(planned.unit_id, paint),
            panel_fields(factory, paint, description="Something else", included="yes"),
        )
    elif change == "add":
        resp = post_form(
            am_client, f"/units/{planned.unit_id}/plan/lines", {**manual, "included": "yes"}
        )
    else:
        resp = post_form(
            am_client,
            _path(planned.unit_id, extra) + "/delete",
            {"line_seen": line_version(_line(factory, extra))},
        )
    assert resp.status_code == 303, resp.text[:300]

    body: dict[str, object] = {"decision": "approve"}
    if send != "omitted":
        body["seen"] = {"old": old, "blank": "", "forged": "0" * 16}[send]
    got = post_form(am_client, f"/approvals/{approval_id}/decide", body)
    assert got.status_code == 409, got.status_code
    with factory() as s:
        assert s.get(Approval, approval_id).decision == "pending"  # type: ignore[union-attr]
    # and a reloaded inbox can decide it
    fresh = _inbox_seen(am_client, approval_id)
    ok = post_form(
        am_client, f"/approvals/{approval_id}/decide", {"decision": "approve", "seen": fresh}
    )
    assert ok.status_code == 303, ok.text[:300]


# --- in-place saves from a page that is behind ----------------------------------------------------


@pytest.mark.parametrize("behind", ["missing", "forged", "other_line", "other_tick", "new_line"])
def test_held_stale_or_tokenless_in_place_save_gets_no_new_fingerprint(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, behind: str
) -> None:
    _estimate_odd(client, factory, planned)
    tab = page_tokens(client, planned.unit_id)
    paint, trim = planned.lines["paint"], planned.lines["trim"]
    fields: dict[str, object] = dict(panel_fields(factory, paint, description="mine"))
    if behind == "other_line":
        post_form(
            client, _path(planned.unit_id, trim), panel_fields(factory, trim, description="b")
        )
    elif behind == "other_tick":
        _htmx(
            client,
            f"/units/{planned.unit_id}/plan/_total",
            {**tab, "include": [planned.lines[n] for n in NAMES if n != "floor"]},
        )
    elif behind == "new_line":
        post_form(
            client,
            f"/units/{planned.unit_id}/plan/lines",
            {
                "description": "n",
                "room": "Kitchen",
                "tier": "low",
                "quantity": "1",
                "qty_unit": "each",
                "supply": "supply_install",
                "si_price": "1",
            },
        )
    if behind != "missing":
        fields["choices_seen"] = "x.y" if behind == "forged" else tab["choices_seen"]
    resp = _htmx(client, _path(planned.unit_id, paint), fields)
    assert (resp.status_code, resp.headers.get("HX-Refresh")) == (204, "true")
    assert not _SEEN.search(resp.text)


def test_held_current_page_saves_in_place_and_can_keep_working(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    _estimate_odd(client, factory, planned)
    tab = page_tokens(client, planned.unit_id)
    for name in ("paint", "trim"):
        line_id = planned.lines[name]
        resp = _htmx(
            client,
            _path(planned.unit_id, line_id),
            {**panel_fields(factory, line_id, description=name), **tab},
        )
        assert resp.status_code == 200, resp.status_code
        tab["choices_seen"] = _SEEN.search(resp.text).group(1)  # type: ignore[union-attr]
    got = post_form(
        client,
        f"/units/{planned.unit_id}/plan/submit",
        {**tab, "include": [planned.lines[n] for n in NAMES]},
    )
    assert got.status_code == 303


# --- errors shown inside the card -----------------------------------------------------------------


def test_held_in_place_errors_never_replace_the_card(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    stale = {**panel_fields(factory, paint), "line_seen": "0" * 16}
    cases = [
        (_htmx(client, _path(planned.unit_id, paint), stale), 409),
        (_htmx(client, _path("nope", paint), stale), 404),
        (client.post(_path(planned.unit_id, paint), data=stale, headers=HTMX), 403),
    ]
    for resp, status in cases:
        assert resp.status_code == status
        assert resp.headers.get("HX-Retarget") == f"#line-{paint}", (status, dict(resp.headers))
        assert resp.headers.get("HX-Reswap") == "afterbegin"
        assert "<article" not in resp.text
    # an id that could break out of the selector gets no retarget header
    resp = _htmx(client, _path(planned.unit_id, "a],body,[x"), stale)
    assert resp.status_code == 404 and "HX-Retarget" not in resp.headers


# --- the tier floor -------------------------------------------------------------------------------


def _set_severity(client: TestClient, factory: sessionmaker[Session], line_id: str) -> None:
    line = _line(factory, line_id)
    resp = post_form(
        client, f"/units/{line.unit_id}/issues/{line.issue_id}/edit", {"severity": "safety"}
    )
    assert resp.status_code == 303, resp.text[:300]


def test_held_floor_refusal_names_the_line_escaped_and_can_be_resolved(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    _estimate_odd(client, factory, planned)
    dish = planned.lines["dish"]
    post_form(
        client,
        _path(planned.unit_id, dish),
        panel_fields(factory, dish, description="<img src=x onerror=1>"),
    )
    _set_severity(client, factory, dish)
    refused = _submit(client, planned)
    assert refused.status_code == 422
    assert "high priority" in refused.text and "<img src=x" not in refused.text
    with factory() as s:
        assert s.get(Unit, planned.unit_id).stage == "planned"  # type: ignore[union-attr]
        assert not list(s.scalars(select(Approval)))
    # raising every line of that issue clears it
    for name in ("dish", "trim"):
        line_id = planned.lines[name]
        got = post_form(
            client, _path(planned.unit_id, line_id), panel_fields(factory, line_id, tier="high")
        )
        assert got.status_code == 303
    assert _submit(client, planned).status_code == 303


# --- rooms ----------------------------------------------------------------------------------------


def test_held_moving_an_issue_moves_its_lines_with_a_trace(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    post_form(client, _path(planned.unit_id, paint), panel_fields(factory, paint, room="Bath 1"))
    issue_id = _line(factory, paint).issue_id
    resp = post_form(
        client, f"/units/{planned.unit_id}/issues/{issue_id}/edit", {"room": "Bedroom 2"}
    )
    assert resp.status_code == 303
    assert _line(factory, paint).room == "Bedroom 2"
    with factory() as s:
        rows = [
            a.detail["changes"].get("room")
            for a in s.scalars(select(Activity).where(Activity.action == "scope_line_edited"))
            if a.detail["line_id"] == paint
        ]
    assert ["Bath 1", "Bedroom 2"] in rows
    assert client.get(f"/units/{planned.unit_id}/plan").status_code == 200


def test_held_a_moved_line_needs_after_media_in_both_rooms(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    pm: User,
    web_settings: Settings,
) -> None:
    paint = planned.lines["paint"]
    post_form(client, _path(planned.unit_id, paint), panel_fields(factory, paint, room="Bath 1"))
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    start_work(factory, planned, pm_id=pm.id)
    with factory() as s, pytest.raises(GuardFailed) as refused:
        mark_work_complete(s, planned.unit_id, pm_id=pm.id, today=TODAY)
    text = str(refused.value)
    assert "Bath 1" in text and "Kitchen" in text and "Living" in text


# --- the added labor ------------------------------------------------------------------------------


def test_held_page_total_and_submitted_total_agree_when_labor_is_added(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    pm: User,
    web_settings: Settings,
) -> None:
    """A line holding no labor (saved while its task had no rate) once the rate is back."""
    paint = planned.lines["paint"]
    with factory() as s:
        line = s.get(ScopeLine, paint)
        assert line is not None
        line.labor_rate, line.labor, line.total = None, Decimal("0"), line.materials
        materials = line.materials
        s.commit()
    expected = materials + reference(web_settings).labor["L-PNT-WALL"].rate * 420
    page = client.get(f"/units/{planned.unit_id}/plan").text
    assert f"{expected:,.2f}" in page
    with factory() as s:
        submit_scope(
            s,
            planned.unit_id,
            ScopeSelection(frozenset({paint}), {}, {}),
            actor_id=pm.id,
            settings=web_settings,
            ref=reference(web_settings),
            today=TODAY,
        )
        s.commit()
        assert s.scalars(select(Approval)).one().total == expected


def test_linking_an_item_records_the_labor_rate_it_changed(
    factory: sessionmaker[Session], planned: PlannedUnit, pm: User, web_settings: Settings
) -> None:
    """9bde424: linking on a planned unit now re-rates labor. The old rate (or the new one)
    should be readable somewhere afterwards."""
    ref = reference(web_settings)
    odd = planned.lines["odd"]
    code = "L-PNT-WALL"
    raised = dataclasses.replace(
        ref,
        labor=MappingProxyType(
            {**ref.labor, code: ref.labor[code].model_copy(update={"rate": Decimal("7.77")})}
        ),
    )
    with factory() as s:
        line = s.get(ScopeLine, odd)
        assert line is not None
        line.task_code, line.qty_unit = code, "sq_ft"
        line.measured_qty = Decimal("100")
        line.labor_rate, line.labor = Decimal("1.25"), Decimal("125")
        line.pm_estimate, line.materials, line.total = Decimal("5"), Decimal("5"), Decimal("130")
        s.commit()
        link_procurement_line(
            s, odd, "PNT-002", actor_id=pm.id, today=TODAY, ref=raised, settings=web_settings
        )
        s.commit()
        assert line.labor == Decimal("777")
        details = " ".join(
            str(a.detail)
            for a in s.scalars(select(Activity).where(Activity.unit_id == line.unit_id))
        )
    assert "7.77" in details or "1.25" in details or "777" in details, details


# --- the budget form ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "label"),
    [(" " * 200 + "5000", "cleared"), (" " * 198 + "5000", "cut to 50")],
)
def test_over_long_budget_is_refused_not_truncated(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    typed: str,
    label: str,
) -> None:
    url = f"/units/{planned.unit_id}/budget"
    assert post_form(client, url, {"budget": "1000"}).status_code == 303
    resp = post_form(client, url, {"budget": typed})
    with factory() as s:
        budget = s.get(Unit, planned.unit_id).budget  # type: ignore[union-attr]
    assert (resp.status_code, budget) == (422, Decimal("1000")), (label, resp.status_code, budget)


@pytest.mark.parametrize("back", ["plan", "upload", "http://evil.example"])
def test_held_budget_request_without_the_field_changes_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, back: str
) -> None:
    url = f"/units/{planned.unit_id}/budget"
    assert post_form(client, url, {"budget": "1000"}).status_code == 303
    assert post_form(client, url, {"back": back}).status_code == 422
    multipart = client.post(f"{url}?csrf_token={csrf(client)}", files={"budget": ("b.txt", b"5")})
    assert multipart.status_code == 422
    with factory() as s:
        assert s.get(Unit, planned.unit_id).budget == Decimal("1000")  # type: ignore[union-attr]
