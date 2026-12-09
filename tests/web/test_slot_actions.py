"""Acting on a unit needs the matching slot, not just a role that could hold one.

Everyone here can open the unit (that is why the answer is 403, not 404): they are on it in
another slot, or they are an admin.
"""

from collections.abc import Callable

import pytest
from assign_support import assign
from conftest import csrf, login
from fastapi.testclient import TestClient
from plan_support import (
    PlannedUnit,
    make_planned_unit,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    submit_through_service,
)
from qa_support import make_qa_unit
from seed_units import add_issue, add_unit
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import in_progress_unit, pin_tracking_today, task_ids
from upload_helpers import jpeg, post_upload

from reno_agents.config import Settings
from reno_agents.db.models import Issue, Job, Media, PurchaseOrder, Task, Unit, User

pytestmark = pytest.mark.usefixtures("pin_today", "pin_tracking_today")
_ = pin_tracking_today  # the fixture lives in tracking_support; importing registers it

MakeUser = Callable[..., User]

NEW_ISSUE = {"room": "Kitchen", "category": "paint", "description": "Chipped", "severity": "minor"}


def _set(factory: sessionmaker[Session], unit_id: str, **slots: str | None) -> None:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        for name, value in slots.items():
            setattr(unit, name, value)
        s.commit()


def _count(factory: sessionmaker[Session], model: type) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(model)) or 0


def _assessed(factory: sessionmaker[Session], make_user: MakeUser) -> tuple[str, str]:
    """An assessed unit with a PM of its own, and one issue."""
    unit_id = add_unit(factory, "SA-1", stage="assessed", pm_user_id=make_user("pm").id)
    return unit_id, add_issue(factory, unit_id)


def _work_posts(unit_id: str, issue_id: str) -> list[tuple[str, dict[str, str]]]:
    base = f"/units/{unit_id}"
    return [
        (f"{base}/issues/{issue_id}/edit", {"description": "Changed"}),
        (f"{base}/issues/{issue_id}/remove", {"reason": "duplicate"}),
        (f"{base}/issues/add", NEW_ISSUE),
        (f"{base}/ignore", {}),
        (f"{base}/assess", {}),
    ]


@pytest.mark.parametrize(
    ("roles", "slot"),
    [(("pm", "qa_reviewer"), "qa_user_id"), (("field_inspector", "admin"), None)],
)
def test_seeing_a_unit_is_not_working_on_it(
    client: TestClient,
    factory: sessionmaker[Session],
    make_user: MakeUser,
    roles: tuple[str, ...],
    slot: str | None,
) -> None:
    """A unit's reviewer who is also a PM, and an admin who is an inspector but not this one."""
    unit_id, issue_id = _assessed(factory, make_user)
    viewer = make_user(*roles)
    if slot:
        _set(factory, unit_id, **{slot: viewer.id})
    assert login(client, viewer.email) == 303
    assert client.get(f"/units/{unit_id}").status_code == 200
    assert client.get(f"/units/{unit_id}/issues").status_code == 403
    assert client.get(f"/upload?unit_id={unit_id}").status_code == 403
    for path, data in _work_posts(unit_id, issue_id):
        assert post_form(client, path, data).status_code == 403, path
    resp = post_upload(client, unit_id, [("a.jpg", jpeg())], csrf=csrf(client))
    assert resp.status_code == 403
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None and issue.description == "Cracked tile" and not issue.removed
    assert (_count(factory, Issue), _count(factory, Media), _count(factory, Job)) == (1, 0, 0)


@pytest.mark.parametrize("role", ["field_inspector", "pm"])
def test_the_inspector_and_the_pm_work_on_it(
    client: TestClient, factory: sessionmaker[Session], make_user: MakeUser, role: str
) -> None:
    unit_id, _ = _assessed(factory, make_user)
    worker = make_user(role)
    assign(factory, unit_id, worker)
    assert login(client, worker.email) == 303
    assert client.get(f"/units/{unit_id}/issues").status_code == 200
    assert client.get(f"/upload?unit_id={unit_id}").status_code == 200
    assert post_form(client, f"/units/{unit_id}/issues/add", NEW_ISSUE).status_code == 303
    resp = post_upload(client, unit_id, [("a.jpg", jpeg())], csrf=csrf(client))
    assert resp.status_code == 200, resp.text[:200]


def test_the_planner_is_queued_by_the_units_pm_only(
    client: TestClient, factory: sessionmaker[Session], make_user: MakeUser
) -> None:
    unit_id, _ = _assessed(factory, make_user)
    assert login(client, make_user("pm", "admin").email) == 303
    assert post_form(client, f"/units/{unit_id}/plan", {}).status_code == 403
    assert _count(factory, Job) == 0


def test_the_header_offers_issues_and_upload_only_to_the_worker(
    client: TestClient, factory: sessionmaker[Session], make_user: MakeUser
) -> None:
    unit_id, _ = _assessed(factory, make_user)
    reviewer = make_user("pm", "qa_reviewer")
    inspector = make_user("field_inspector")
    _set(factory, unit_id, qa_user_id=reviewer.id, inspector_user_id=inspector.id)
    links = (f'href="/units/{unit_id}/issues"', f'href="/upload?unit_id={unit_id}"')
    for user, offered in ((reviewer, False), (inspector, True)):
        with TestClient(client.app, follow_redirects=False) as c:
            assert login(c, user.email) == 303
            head = c.get(f"/units/{unit_id}").text.split("</header>", 2)[1]
        assert [link in head for link in links] == [offered, offered], user.roles


def test_the_planner_button_is_the_units_pms(
    client: TestClient, factory: sessionmaker[Session], make_user: MakeUser
) -> None:
    unit_id, _ = _assessed(factory, make_user)
    other = make_user("pm", "field_inspector")
    _set(factory, unit_id, inspector_user_id=other.id)
    assert login(client, other.email) == 303
    page = client.get(f"/units/{unit_id}/issues")
    assert page.status_code == 200
    assert f'action="/units/{unit_id}/plan"' not in page.text


def test_a_unit_with_no_pm_has_no_pm_actions(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: MakeUser,
) -> None:
    owner = make_user("pm")
    planned = make_planned_unit(factory, web_settings, pm_user_id=None, code="SA-PLAN")
    working = in_progress_unit(factory, web_settings, pm_id=owner.id, code="SA-WORK")
    _set(factory, working.unit_id, pm_user_id=None)
    task = task_ids(factory, working.unit_id)[0]
    assert login(client, make_user("pm", "admin").email) == 303

    plan = client.get(f"/units/{planned.unit_id}/plan")
    assert plan.status_code == 200 and "stage_seen" not in plan.text
    seen = {"stage_seen": "planned", "lines_seen": "x", "choices_seen": "x"}
    assert post_form(client, f"/units/{planned.unit_id}/plan/submit", seen).status_code == 403
    assert post_form(client, f"/units/{planned.unit_id}/plan/_total", seen).status_code == 403

    tracking = client.get(f"/units/{working.unit_id}/tracking")
    assert tracking.status_code == 200 and 'name="status"' not in tracking.text
    status = {"status": "in_progress", "remaining_hours": "1"}
    path = f"/units/{working.unit_id}/tasks/{task}/status"
    assert post_form(client, path, status).status_code == 403
    assert client.get(f"/units/{working.unit_id}/changes/new").status_code == 403
    with factory() as s:
        stored = s.get(Task, task)
        assert stored is not None and stored.status == "not_started"


def test_a_unit_with_no_pm_has_no_po_signer(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: MakeUser,
) -> None:
    owner = make_user("pm")
    planned = make_planned_unit(factory, web_settings, pm_user_id=owner.id, code="SA-PO")
    submit_through_service(factory, web_settings, planned, pm_id=owner.id)
    _set(factory, planned.unit_id, pm_user_id=None)
    with factory() as s:
        po_id = s.scalars(select(PurchaseOrder.id)).first()
    assert login(client, make_user("pm", "admin").email) == 303
    base = f"/units/{planned.unit_id}/pos/{po_id}"
    page = client.get(base)
    assert page.status_code == 200 and f'action="{base}/sign"' not in page.text
    assert post_form(client, f"{base}/sign", {}).status_code == 403


@pytest.mark.parametrize("named", [None, "someone else"])
def test_the_services_refuse_a_pm_the_unit_does_not_name(
    factory: sessionmaker[Session],
    web_settings: Settings,
    make_user: MakeUser,
    named: str | None,
) -> None:
    caller = make_user("pm")
    pm_id = make_user("pm").id if named else None
    planned: PlannedUnit = make_planned_unit(factory, web_settings, pm_user_id=pm_id, code="SA-SVC")
    with pytest.raises(PermissionError):
        submit_through_service(factory, web_settings, planned, pm_id=caller.id)


def test_only_the_assigned_reviewer_decides_or_reruns_qa(
    client: TestClient, factory: sessionmaker[Session], make_user: MakeUser
) -> None:
    world = make_qa_unit(factory, pm_user_id=make_user("pm").id, code="SA-QA")
    assigned = make_user("qa_reviewer")
    assign(factory, world.unit_id, assigned)
    other = make_user("qa_reviewer", "admin")
    base = f"/units/{world.unit_id}/qa"
    decide = {"report_id": world.report_id, "decision": "pass", "note": "checked on site"}

    assert login(client, other.email) == 303
    page = client.get(base)
    assert page.status_code == 200 and f'action="{base}/decide"' not in page.text
    assert f'action="{base}/rerun"' not in page.text
    assert post_form(client, f"{base}/decide", decide).status_code == 403
    assert post_form(client, f"{base}/rerun", {}).status_code == 403
    assert _count(factory, Job) == 0

    with TestClient(client.app, follow_redirects=False) as c:
        assert login(c, assigned.email) == 303
        assert f'action="{base}/decide"' in c.get(base).text
        assert post_form(c, f"{base}/decide", decide).status_code == 303
