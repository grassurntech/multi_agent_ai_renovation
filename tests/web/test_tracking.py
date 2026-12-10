"""Progress tracking over HTTP (Task 12): tasks, costs, invoices, installed items, start, complete.

Every state change is a POST that calls a Phase 2 service with the signed-in user as the actor.
The unit's PM is the only one who can change anything; everyone with access to the unit may read.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from assign_support import assign, seated
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from plan_support import make_planned_unit, post_form, start_work, submit_through_service
from seed_units import add_line, add_task, add_unit
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import (
    PlannedUnit,
    add_after_media,
    approved_unit_without_po,
    in_progress_unit,
    pin_tracking_today,
    task_ids,
)
from upload_helpers import jpeg, post_upload

from reno_agents.config import Settings
from reno_agents.db.models import CostEntry, Job, ScopeLine, Task, Unit, User
from reno_agents.web.routes.tracking import tracking_overview

pytestmark = pytest.mark.usefixtures("pin_tracking_today")
_ = pin_tracking_today  # the fixture lives in tracking_support; importing registers it


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def live(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], web_settings: Settings
) -> tuple[User, PlannedUnit]:
    """The signed-in PM and an in-progress unit that PM owns."""
    pm = login_as("pm")
    return pm, in_progress_unit(factory, web_settings, pm_id=pm.id)


def _unit_stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


def _task(factory: sessionmaker[Session], task_id: str) -> Task:
    with factory() as s:
        task = s.get(Task, task_id)
        assert task is not None
        return task


def _costs(factory: sessionmaker[Session], line_id: str) -> list[CostEntry]:
    with factory() as s:
        return list(s.scalars(select(CostEntry).where(CostEntry.scope_line_id == line_id)))


# --- the page ----------------------------------------------------------------------------------


def test_tracking_page_shows_tasks_lines_and_forms_for_the_pm(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = client.get(f"/units/{planned.unit_id}/tracking")
    assert resp.status_code == 200
    html = resp.text
    assert "Track unit" in html
    assert "Mark work complete" in html
    assert f"/units/{planned.unit_id}/tasks/" in html
    assert f"/units/{planned.unit_id}/lines/{planned.lines['paint']}/cost" in html
    assert f"/units/{planned.unit_id}/invoices" in html
    assert f"/units/{planned.unit_id}/changes/new" in html
    assert 'name="csrf_token"' in html


def test_tracking_page_is_read_only_for_someone_who_is_not_the_unit_pm(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    for roles in (("pm", "admin"), ("asset_manager",), ("qa_reviewer",)):
        c = TestClient(client.app, follow_redirects=False)
        with c:
            login_as(*roles, on=c)
            resp = c.get(f"/units/{planned.unit_id}/tracking")
        assert resp.status_code == 200, roles
        assert "Mark work complete" not in resp.text, roles
        assert "/cost" not in resp.text, roles
        assert 'name="status"' not in resp.text, roles


def test_tracking_page_escapes_hostile_line_text(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    with factory() as s:
        line = s.get(ScopeLine, planned.lines["paint"])
        assert line is not None
        line.description = "<script>alert(1)</script> & <img src=x onerror=y>"
        s.commit()
    resp = client.get(f"/units/{planned.unit_id}/tracking")
    assert resp.status_code == 200
    assert "<script>alert(1)</script>" not in resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text
    assert "<img src=x" not in resp.text


def test_tracking_page_unknown_unit_is_404(client: TestClient, login_as: LoginAs) -> None:
    login_as("pm")
    assert client.get("/units/no-such-unit/tracking").status_code == 404


def test_installed_select_lists_only_active_items_of_the_lines_group(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    html = client.get(f"/units/{planned.unit_id}/tracking").text
    start = html.index(f"/lines/{planned.lines['paint']}/installed")
    form = html[start : html.index("</form>", start)]
    assert 'value="PNT-001"' in form and 'value="PNT-002"' in form and 'value="PNT-003"' in form
    assert 'value="PNT-011"' not in form  # another group (trim paint)
    assert 'value="PNT-004"' not in form  # same group, but past its approval date


# --- task status -------------------------------------------------------------------------------


def test_task_status_by_non_pm_403(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    task = task_ids(factory, planned.unit_id)[0]
    path = f"/units/{planned.unit_id}/tasks/{task}/status"
    form = {"status": "in_progress", "remaining_hours": "1"}
    for roles, status in (
        (("field_inspector",), 403),
        (("asset_manager",), 403),
        (("qa_reviewer",), 403),
        (("admin",), 403),
        (("pm", "admin"), 403),
        (("pm",), 404),  # another PM's unit looks like no unit
    ):
        c = TestClient(client.app, follow_redirects=False)
        with c:
            login_as(*roles, on=c)
            assert post_form(c, path, form).status_code == status, roles
    assert _task(factory, task).status == "not_started"


def test_task_status_by_the_unit_pm_updates_status_and_hours(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/tasks/{task}/status",
        {"status": "in_progress", "remaining_hours": "2.5"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/units/{planned.unit_id}/tracking")
    row = _task(factory, task)
    assert row.status == "in_progress" and row.remaining_hours == Decimal("2.5")


def test_task_done_sets_zero_hours_and_blank_hours_are_allowed(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/tasks/{task}/status",
        {"status": "done", "remaining_hours": ""},
    )
    assert resp.status_code == 303
    row = _task(factory, task)
    assert row.status == "done" and row.remaining_hours == 0


@pytest.mark.parametrize(
    "form",
    [
        {"status": "flying", "remaining_hours": "1"},
        {"status": "in_progress", "remaining_hours": "-1"},
        {"status": "in_progress", "remaining_hours": "lots"},
        {"status": "in_progress", "remaining_hours": "1e3"},
        {"status": "in_progress", "remaining_hours": "99999999"},
        {"status": "", "remaining_hours": "1"},
    ],
)
def test_task_status_bad_input_is_422_and_changes_nothing(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    form: dict[str, str],
) -> None:
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    resp = post_form(client, f"/units/{planned.unit_id}/tasks/{task}/status", form)
    assert resp.status_code == 422
    assert _task(factory, task).status == "not_started"


def test_task_of_another_unit_is_404(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm, planned = live
    other = in_progress_unit(factory, web_settings, pm_id=pm.id, code="U-TRACK-OTHER")
    foreign = task_ids(factory, other.unit_id)[0]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/tasks/{foreign}/status",
        {"status": "done", "remaining_hours": ""},
    )
    assert resp.status_code == 404
    assert _task(factory, foreign).status == "not_started"


def test_task_update_when_unit_is_not_in_progress_is_refused(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm = login_as("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=pm.id)
    task = task_ids(factory, planned.unit_id)[0]
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.stage = "complete"
        s.commit()
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/tasks/{task}/status",
        {"status": "done", "remaining_hours": ""},
    )
    assert resp.status_code == 422
    assert _task(factory, task).status == "not_started"


# --- costs and invoices ------------------------------------------------------------------------


def test_cost_is_recorded_with_the_signed_in_user_and_shown(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    pm, planned = live
    line = planned.lines["paint"]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{line}/cost",
        {"kind": "materials", "amount": "123.45", "invoice_ref": "INV-1"},
    )
    assert resp.status_code == 303
    (entry,) = _costs(factory, line)
    assert entry.amount == Decimal("123.45") and entry.kind == "materials"
    assert entry.invoice_ref == "INV-1" and entry.entered_by == pm.id
    assert "123.45" in client.get(f"/units/{planned.unit_id}/tracking").text


@pytest.mark.parametrize("amount", ["", "-5", "abc", "1e3", "12.345", "0", "1,000", "$5"])
def test_cost_bad_amount_is_422_and_records_nothing(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    amount: str,
) -> None:
    _pm, planned = live
    line = planned.lines["paint"]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{line}/cost",
        {"kind": "materials", "amount": amount, "invoice_ref": ""},
    )
    assert resp.status_code == 422
    assert _costs(factory, line) == []


def test_cost_unknown_kind_is_422(client: TestClient, live: tuple[User, PlannedUnit]) -> None:
    _pm, planned = live
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{planned.lines['paint']}/cost",
        {"kind": "bribe", "amount": "5", "invoice_ref": ""},
    )
    assert resp.status_code == 422


def test_cost_by_a_pm_who_does_not_own_the_unit_is_403(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):
        with TestClient(client.app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = post_form(
                other,
                f"/units/{planned.unit_id}/lines/{planned.lines['paint']}/cost",
                {"kind": "labor", "amount": "10", "invoice_ref": ""},
            )
        assert resp.status_code == status, roles
    assert _costs(factory, planned.lines["paint"]) == []


def test_cost_for_a_line_of_another_unit_is_404(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm, planned = live
    other = in_progress_unit(factory, web_settings, pm_id=pm.id, code="U-TRACK-OTHER")
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{other.lines['paint']}/cost",
        {"kind": "labor", "amount": "10", "invoice_ref": ""},
    )
    assert resp.status_code == 404
    assert _costs(factory, other.lines["paint"]) == []


def _invoice(planned: PlannedUnit, **over: str) -> dict[str, str]:
    form = {
        "invoice_ref": "INV-77",
        "kind": "materials",
        "total": "100.00",
        f"split_{planned.lines['paint']}": "60.00",
        f"split_{planned.lines['trim']}": "40.00",
        f"split_{planned.lines['floor']}": "",
    }
    form.update(over)
    return form


def test_invoice_with_a_checked_split_records_one_entry_per_line(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/invoices", _invoice(planned))
    assert resp.status_code == 303
    assert [e.amount for e in _costs(factory, planned.lines["paint"])] == [Decimal("60.00")]
    assert [e.amount for e in _costs(factory, planned.lines["trim"])] == [Decimal("40.00")]
    assert _costs(factory, planned.lines["floor"]) == []


def test_invoice_split_must_sum_422(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    resp = post_form(
        client, f"/units/{planned.unit_id}/invoices", _invoice(planned, total="100.01")
    )
    assert resp.status_code == 422
    assert "sum" in resp.text
    assert _costs(factory, planned.lines["paint"]) == []
    assert _costs(factory, planned.lines["trim"]) == []


@pytest.mark.parametrize(
    "over",
    [
        {"total": ""},
        {"total": "-100"},
        {"total": "ten"},
        {"invoice_ref": ""},
        {"kind": "gift"},
        {"split_PLACEHOLDER": "abc"},
        {"split_PLACEHOLDER": "-60"},
    ],
)
def test_invoice_bad_input_is_422(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    over: dict[str, str],
) -> None:
    _pm, planned = live
    over = {k.replace("PLACEHOLDER", planned.lines["paint"]): v for k, v in over.items()}
    resp = post_form(client, f"/units/{planned.unit_id}/invoices", _invoice(planned, **over))
    assert resp.status_code == 422
    assert _costs(factory, planned.lines["trim"]) == []


def test_invoice_with_no_split_line_is_422(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/invoices",
        {"invoice_ref": "INV-1", "kind": "materials", "total": "10"},
    )
    assert resp.status_code == 422


def test_invoice_naming_a_line_of_another_unit_is_404_and_writes_nothing(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm, planned = live
    other = in_progress_unit(factory, web_settings, pm_id=pm.id, code="U-TRACK-OTHER")
    form = _invoice(planned) | {f"split_{other.lines['paint']}": "5.00", "total": "105.00"}
    resp = post_form(client, f"/units/{planned.unit_id}/invoices", form)
    assert resp.status_code == 404
    assert _costs(factory, planned.lines["paint"]) == []
    assert _costs(factory, other.lines["paint"]) == []


def test_invoice_with_too_many_split_rows_is_refused(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    form = {"invoice_ref": "INV-1", "kind": "materials", "total": "1"}
    form |= {f"split_made-up-{n}": "1" for n in range(400)}
    resp = post_form(client, f"/units/{planned.unit_id}/invoices", form)
    assert resp.status_code == 422


def test_same_invoice_twice_is_refused_not_doubled(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    assert (
        post_form(client, f"/units/{planned.unit_id}/invoices", _invoice(planned)).status_code
        == 303
    )
    again = post_form(client, f"/units/{planned.unit_id}/invoices", _invoice(planned))
    assert again.status_code == 422
    assert len(_costs(factory, planned.lines["paint"])) == 1


# --- installed item and procurement link -------------------------------------------------------


def test_installed_item_in_the_same_group_is_recorded(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    line = planned.lines["paint"]
    resp = post_form(client, f"/units/{planned.unit_id}/lines/{line}/installed", {"sku": "PNT-001"})
    assert resp.status_code == 303
    with factory() as s:
        row = s.get(ScopeLine, line)
        assert row is not None and row.installed_sku == "PNT-001"


def test_installed_item_outside_group_shows_change_request_hint(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    line = planned.lines["paint"]
    resp = post_form(client, f"/units/{planned.unit_id}/lines/{line}/installed", {"sku": "PNT-011"})
    assert resp.status_code == 422
    assert "change request" in resp.text
    assert f'href="/units/{planned.unit_id}/changes/new"' in resp.text
    with factory() as s:
        row = s.get(ScopeLine, line)
        assert row is not None and row.installed_sku is None


@pytest.mark.parametrize("sku", ["", "PNT-004", "NOPE-1", "<script>alert(1)</script>"])
def test_installed_item_that_is_not_an_active_group_item_is_refused(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session], sku: str
) -> None:
    _pm, planned = live
    line = planned.lines["paint"]
    resp = post_form(client, f"/units/{planned.unit_id}/lines/{line}/installed", {"sku": sku})
    assert resp.status_code == 422
    assert "<script>alert(1)</script>" not in resp.text
    with factory() as s:
        row = s.get(ScopeLine, line)
        assert row is not None and row.installed_sku is None


def test_installed_item_by_a_non_pm_is_403(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    login_as("field_inspector")
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{planned.lines['paint']}/installed",
        {"sku": "PNT-001"},
    )
    assert resp.status_code == 403


def test_link_procurement_line_prices_it_from_the_item(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    line = planned.lines["odd"]
    resp = post_form(client, f"/units/{planned.unit_id}/lines/{line}/link", {"sku": "APL-002"})
    assert resp.status_code == 303, resp.text[:400]
    with factory() as s:
        row = s.get(ScopeLine, line)
        assert row is not None
        assert row.primary_sku == "APL-002" and row.procurement_needed is False


def test_link_on_a_line_that_is_not_procurement_is_422(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{planned.lines['paint']}/link",
        {"sku": "APL-002"},
    )
    assert resp.status_code == 422


def test_link_by_a_non_pm_is_403(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    login_as("asset_manager")
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/lines/{planned.lines['odd']}/link",
        {"sku": "APL-002"},
    )
    assert resp.status_code == 403


# --- start work ---------------------------------------------------------------------------------


def test_start_work_with_no_po_moves_the_unit_to_in_progress(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm = login_as("pm")
    planned = approved_unit_without_po(factory, web_settings, pm_id=pm.id)
    page = client.get(f"/units/{planned.unit_id}/tracking").text
    assert f'action="/units/{planned.unit_id}/start"' in page
    resp = post_form(client, f"/units/{planned.unit_id}/start", {})
    assert resp.status_code == 303
    assert _unit_stage(factory, planned.unit_id) == "in_progress"


def test_start_work_twice_is_409(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm = login_as("pm")
    planned = approved_unit_without_po(factory, web_settings, pm_id=pm.id)
    assert post_form(client, f"/units/{planned.unit_id}/start", {}).status_code == 303
    assert post_form(client, f"/units/{planned.unit_id}/start", {}).status_code == 409


def test_start_work_on_a_unit_with_a_po_is_422(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live  # already in progress, and it has POs
    assert post_form(client, f"/units/{planned.unit_id}/start", {}).status_code in (409, 422)


def test_start_work_by_a_non_pm_is_403(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = approved_unit_without_po(factory, web_settings, pm_id=owner.id)
    login_as("asset_manager")
    assert post_form(client, f"/units/{planned.unit_id}/start", {}).status_code == 403
    assert _unit_stage(factory, planned.unit_id) == "approved"


# --- complete -----------------------------------------------------------------------------------


def _qa_jobs(factory: sessionmaker[Session], unit_id: str) -> int:
    with factory() as s:
        return (
            s.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.unit_id == unit_id, Job.kind == "qa_unit")
            )
            or 0
        )


def test_complete_names_missing_rooms(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    add_after_media(factory, planned.unit_id, "Kitchen")  # the Living room still has none
    resp = post_form(client, f"/units/{planned.unit_id}/complete", {})
    assert resp.status_code == 409
    message = resp.text.split("rooms with approved scope:")[1].split("<", 1)[0]
    assert message.strip() == "Living"  # only the room still missing is named
    assert f'href="/upload?unit_id={planned.unit_id}"' in resp.text
    assert _unit_stage(factory, planned.unit_id) == "in_progress"
    assert _qa_jobs(factory, planned.unit_id) == 0


def test_complete_with_no_after_media_names_every_room(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    resp = post_form(client, f"/units/{planned.unit_id}/complete", {})
    assert resp.status_code == 409
    assert "Kitchen" in resp.text and "Living" in resp.text


def test_after_photos_sent_without_a_room_can_be_sent_again_with_one(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    token = csrf(client)

    def send(color: int, room: str) -> str:
        files = [(f"after-{color}.jpg", jpeg(color))]
        resp = post_upload(client, planned.unit_id, files, csrf=token, phase="after", room=room)
        assert resp.status_code == 200, resp.text[:300]
        return str(resp.text)

    send(1, "Kitchen")
    send(2, "")  # left on "Choose a room (optional)"
    assert post_form(client, f"/units/{planned.unit_id}/complete", {}).status_code == 409

    again = send(2, "Living")

    assert 'data-state="duplicate"' in again and "its room is now set" in again
    assert post_form(client, f"/units/{planned.unit_id}/complete", {}).status_code == 303
    assert "its room is now set" not in send(2, "Living")  # nothing left to fill


def test_complete_enqueues_qa(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    add_after_media(factory, planned.unit_id, "Kitchen", "Living")
    resp = post_form(client, f"/units/{planned.unit_id}/complete", {})
    assert resp.status_code == 303
    assert _unit_stage(factory, planned.unit_id) == "complete"
    assert _qa_jobs(factory, planned.unit_id) == 1


def test_complete_never_calls_a_model(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("a request must not call a model")

    monkeypatch.setattr("reno_agents.services.qa_review.run_qa", boom)
    monkeypatch.setattr("reno_agents.services.qa_review.qa_unit", boom)
    _pm, planned = live
    add_after_media(factory, planned.unit_id, "Kitchen", "Living")
    assert post_form(client, f"/units/{planned.unit_id}/complete", {}).status_code == 303


def test_double_submit_complete_is_409_not_double_job(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    add_after_media(factory, planned.unit_id, "Kitchen", "Living")
    assert post_form(client, f"/units/{planned.unit_id}/complete", {}).status_code == 303
    again = post_form(client, f"/units/{planned.unit_id}/complete", {})
    assert again.status_code == 409
    assert _qa_jobs(factory, planned.unit_id) == 1


def test_complete_by_a_non_pm_is_403(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: Callable[..., User],
) -> None:
    owner = make_user("pm")
    planned = in_progress_unit(factory, web_settings, pm_id=owner.id)
    add_after_media(factory, planned.unit_id, "Kitchen", "Living")
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):  # neither is this unit's PM
        with TestClient(client.app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = post_form(other, f"/units/{planned.unit_id}/complete", {})
        assert resp.status_code == status, roles
    assert _unit_stage(factory, planned.unit_id) == "in_progress"
    assert _qa_jobs(factory, planned.unit_id) == 0


def test_unit_page_links_to_progress_once_work_is_approved(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    page = client.get(f"/units/{planned.unit_id}").text
    assert f'href="/units/{planned.unit_id}/tracking"' in page


# --- review round 1 -----------------------------------------------------------------------------


def _prefilled_hours(client: TestClient, unit_id: str, task_id: str) -> str:
    import re

    html = client.get(f"/units/{unit_id}/tracking").text
    match = re.search(rf'id="rh-{task_id}"[^>]*value="([^"]*)"', html)
    assert match, "the task has no hours field"
    return match.group(1)


def test_the_hours_the_page_prefills_can_be_posted_back_unchanged(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    """Task hours are kept to 6 decimals; the form must accept what it shows (review H1)."""
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    with factory() as s:
        row = s.get(Task, task)
        assert row is not None
        row.remaining_hours = Decimal("1.1875")
        s.commit()
    shown = _prefilled_hours(client, planned.unit_id, task)
    assert shown == "1.1875"
    path = f"/units/{planned.unit_id}/tasks/{task}/status"
    assert (
        post_form(client, path, {"status": "in_progress", "remaining_hours": shown}).status_code
        == 303
    )
    assert post_form(client, path, {"status": "done", "remaining_hours": shown}).status_code == 303


@pytest.mark.parametrize("hours", ["1.1234567", "-1", "1e3", "x", "10000.5"])
def test_task_hours_beyond_six_decimals_or_the_cap_are_422(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session], hours: str
) -> None:
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/tasks/{task}/status",
        {"status": "in_progress", "remaining_hours": hours},
    )
    assert resp.status_code == 422


def test_reopening_a_done_task_from_the_page_restores_its_full_hours(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    """A done task's page field is blank, so reopening it asks the service for the full task."""
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    path = f"/units/{planned.unit_id}/tasks/{task}/status"
    assert post_form(client, path, {"status": "done", "remaining_hours": ""}).status_code == 303
    shown = _prefilled_hours(client, planned.unit_id, task)
    assert shown == ""
    assert (
        post_form(client, path, {"status": "in_progress", "remaining_hours": shown}).status_code
        == 303
    )
    row = _task(factory, task)
    assert row.status == "in_progress" and row.remaining_hours == row.hours > 0


def test_the_same_cost_posted_twice_in_a_row_is_a_double_click_409(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    line = planned.lines["paint"]
    form = {"kind": "materials", "amount": "50.00", "invoice_ref": "INV-DOUBLE"}
    path = f"/units/{planned.unit_id}/lines/{line}/cost"
    assert post_form(client, path, form).status_code == 303
    again = post_form(client, path, form)
    assert again.status_code == 409
    assert len(_costs(factory, line)) == 1
    other = post_form(client, path, form | {"amount": "51.00"})  # a different amount is real
    assert other.status_code == 303
    assert len(_costs(factory, line)) == 2


def test_completing_twice_through_the_service_is_refused_and_queues_one_job(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    """Two requests that both pass the route's stage check: the service's lock decides (M4)."""
    from datetime import date

    from reno_agents.domain.lifecycle import InvalidTransition
    from reno_agents.services.coordination import mark_work_complete

    pm, planned = live
    add_after_media(factory, planned.unit_id, "Kitchen", "Living")
    with factory() as s:
        mark_work_complete(s, planned.unit_id, pm_id=pm.id, today=date(2026, 12, 1))
        s.commit()
    with factory() as s, pytest.raises(InvalidTransition):
        mark_work_complete(s, planned.unit_id, pm_id=pm.id, today=date(2026, 12, 1))
    assert _qa_jobs(factory, planned.unit_id) == 1


def test_complete_button_is_hidden_while_a_change_request_waits(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    assert "Mark work complete" in client.get(f"/units/{planned.unit_id}/tracking").text
    big = {
        "issue_id": "", "room": "Kitchen", "description": "Big extra job", "group": "",
        "task_code": "", "qty": "1", "qty_unit": "each", "tier": "high", "estimate": "9000",
        "labor_rate": "0",
    }  # fmt: skip
    assert post_form(client, f"/units/{planned.unit_id}/changes", big).status_code == 303
    page = client.get(f"/units/{planned.unit_id}/tracking").text
    assert "waiting for the asset manager" in page
    assert "Mark work complete" not in page


def test_page_buttons_name_what_they_act_on(
    client: TestClient, live: tuple[User, PlannedUnit]
) -> None:
    _pm, planned = live
    page = client.get(f"/units/{planned.unit_id}/tracking").text
    assert 'aria-label="Save task:' in page
    assert 'aria-label="Record cost:' in page


# --- review round 2 -----------------------------------------------------------------------------


def test_every_state_changing_route_takes_the_unit_lock_before_the_service(
    client: TestClient,
    live: tuple[User, PlannedUnit],
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite ignores ``FOR UPDATE``, so prove the order instead: lock first, then the service."""
    from reno_agents.web.routes import changes, tracking

    events: list[str] = []
    real_lock = tracking.lock_unit

    def lock(s: Session, unit: Unit) -> Unit:
        events.append("lock")
        return real_lock(s, unit)

    monkeypatch.setattr(tracking, "lock_unit", lock)
    monkeypatch.setattr(changes, "lock_unit", lock)
    for module, name in (
        (tracking, "set_task_status"),
        (tracking, "record_cost"),
        (tracking, "record_invoice"),
        (tracking, "mark_work_complete"),
        (changes, "submit_change_request"),
    ):
        real = getattr(module, name)

        def wrapped(*a: object, _real: object = real, _name: str = name, **k: object) -> object:
            events.append(_name)
            return _real(*a, **k)  # type: ignore[operator]

        monkeypatch.setattr(module, name, wrapped)

    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    add_after_media(factory, planned.unit_id, "Kitchen", "Living")
    u = planned.unit_id
    line = planned.lines["paint"]
    big = {
        "issue_id": "", "room": "Kitchen", "description": "Extra", "group": "", "task_code": "",
        "qty": "1", "qty_unit": "each", "tier": "medium", "estimate": "100", "labor_rate": "0",
    }  # fmt: skip
    posts = [
        (f"/units/{u}/tasks/{task}/status", {"status": "in_progress", "remaining_hours": "1"}),
        (f"/units/{u}/lines/{line}/cost", {"kind": "labor", "amount": "5", "invoice_ref": ""}),
        (
            f"/units/{u}/invoices",
            {"invoice_ref": "I-1", "kind": "labor", "total": "5", f"split_{line}": "5"},
        ),
        (f"/units/{u}/changes", big),
        (f"/units/{u}/complete", {}),
    ]
    for path, form in posts:
        assert post_form(client, path, form).status_code in (303, 409, 422), path
    services = [e for e in events if e != "lock"]
    assert services == [
        "set_task_status", "record_cost", "record_invoice", "submit_change_request",
        "mark_work_complete",
    ]  # fmt: skip
    # each service call is directly preceded by a lock
    for i, event in enumerate(events):
        if event != "lock":
            assert events[i - 1] == "lock", events


def test_a_cost_double_click_is_caught_even_when_the_reference_is_normalised(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    line = planned.lines["paint"]
    path = f"/units/{planned.unit_id}/lines/{line}/cost"
    form = {"kind": "labor", "amount": "9.00", "invoice_ref": "INV  0042"}  # inner spaces collapse
    assert post_form(client, path, form).status_code == 303
    assert post_form(client, path, form).status_code == 409
    assert len(_costs(factory, line)) == 1


def test_hours_over_the_cap_say_so(
    client: TestClient, live: tuple[User, PlannedUnit], factory: sessionmaker[Session]
) -> None:
    _pm, planned = live
    task = task_ids(factory, planned.unit_id)[0]
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/tasks/{task}/status",
        {"status": "in_progress", "remaining_hours": "100000"},
    )
    assert resp.status_code == 422 and "more than 10000" in resp.text


# --- the overview strip -------------------------------------------------------------------------


def _ov_task(status: str, finish: date) -> Task:
    return Task(status=status, planned_finish=finish)


def _ov_line(line_id: str, total: str) -> ScopeLine:
    return ScopeLine(id=line_id, total=Decimal(total))


def test_overview_counts_tasks_and_money() -> None:
    tasks = [
        _ov_task("done", date(2026, 12, 3)),
        _ov_task("blocked", date(2026, 12, 9)),
        _ov_task("not_started", date(2026, 12, 5)),
    ]
    lines = [_ov_line("a", "1000.00"), _ov_line("b", "500.00")]
    ov = tracking_overview(tasks, lines, {"a": Decimal("300.00"), "gone": Decimal("99.00")})
    assert (ov.tasks_done, ov.tasks_total, ov.blocked) == (1, 3, 1)
    assert (ov.approved, ov.spent, ov.remaining) == (
        Decimal("1500.00"),
        Decimal("300.00"),
        Decimal("1200.00"),
    )
    assert ov.planned_finish == date(2026, 12, 9)


def test_overview_remaining_goes_negative_when_over() -> None:
    ov = tracking_overview([], [_ov_line("a", "100.00")], {"a": Decimal("150.00")})
    assert ov.remaining == Decimal("-50.00")


def test_overview_with_no_tasks_has_no_finish() -> None:
    ov = tracking_overview([], [], {})
    assert ov.planned_finish is None
    assert (ov.approved, ov.spent, ov.remaining) == (Decimal(0), Decimal(0), Decimal(0))


def _overview_unit(
    factory: sessionmaker[Session], pm_id: str, *, cost: str = "300.00", stage: str = "in_progress"
) -> str:
    unit_id = add_unit(factory, "OV-1", stage=stage, pm_user_id=pm_id)
    first = add_line(factory, unit_id, total="1000.00")
    second = add_line(factory, unit_id, total="500.00")
    add_task(factory, unit_id, first, status="done", finish=date(2026, 12, 3))
    add_task(factory, unit_id, first, status="blocked", finish=date(2026, 12, 9))
    add_task(factory, unit_id, second, status="not_started", finish=date(2026, 12, 5))
    with factory() as s:
        s.add(CostEntry(scope_line_id=first, kind="materials", amount=Decimal(cost)))
        s.commit()
    return unit_id


def test_tracking_page_shows_overview_and_jump_links(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = _overview_unit(factory, pm.id)
    html = client.get(f"/units/{unit_id}/tracking").text
    strip = html.split('class="trk-overview"', 1)[1].split("</dl>", 1)[0]
    assert "1 of 3 tasks done" in strip
    assert "1,500.00" in strip and "300.00" in strip and "1,200.00" in strip
    assert "2026-12-09" in strip
    assert "danger" not in strip
    assert '<nav class="jump-nav"' in html
    for anchor in ("h-tasks", "h-lines", "h-invoice"):
        assert f'href="#{anchor}"' in html
        assert f'id="{anchor}"' in html
    assert html.index('class="trk-overview"') < html.index('id="h-tasks"')


def test_overview_flags_overspend_and_hides_a_missing_invoice_section(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    owner = login_as("asset_manager")  # reads the page; no invoice form
    unit_id = _overview_unit(factory, owner.id, cost="1600.00")
    assign(factory, unit_id, owner)  # made after they signed in
    html = client.get(f"/units/{unit_id}/tracking").text
    strip = html.split('class="trk-overview"', 1)[1].split("</dl>", 1)[0]
    assert 'class="tag danger">-100.00' in strip
    assert 'href="#h-invoice"' not in html


def test_tracking_si_line_has_no_installed_form(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    pm = login_as("pm")
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code="U-SI-1")
    with factory() as s:
        paint = s.get(ScopeLine, planned.lines["paint"])
        assert paint is not None
        paint.supply_install, paint.si_price = True, Decimal("700")
        paint.primary_sku = paint.substitution_group = paint.purchase_qty = None
        paint.fallback_skus = []
        paint.materials, paint.labor, paint.total = Decimal("700"), Decimal("0"), Decimal("700")
        s.commit()
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    start_work(factory, planned, pm_id=pm.id)

    html = client.get(f"/units/{planned.unit_id}/tracking").text

    start = html.index(f'id="line-{planned.lines["paint"]}"')
    article = html[start : html.index("</article>", start)]
    assert "Supplied and installed by the contractor" in article
    assert f"/lines/{planned.lines['paint']}/installed" not in article
    assert "Planned item" not in article
    assert f"/lines/{planned.lines['paint']}/cost" in article  # its costs are still recorded
