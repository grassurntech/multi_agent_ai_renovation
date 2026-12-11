"""Adversarial QA for the task-order routes and the admin vendor pages (batch 4, PR 3)."""

import contextlib
import re
import time

import pytest
from conftest import LoginAs, csrf, login
from fastapi.testclient import TestClient
from httpx import Response
from plan_support import sample_settings
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import TODAY, in_progress_unit

from reno_agents.db.models import ScopeLine, Task, TaskLink, Unit, User
from reno_agents.services.coordination import set_task_status
from reno_agents.services.task_links import add_link

XSS = "<img src=x onerror=alert('CANARY-7f3a')>"


@pytest.fixture(autouse=True)
def _pin_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("routes.tracking", "routes.changes", "routes.task_links", "unit_view"):
        monkeypatch.setattr(
            f"reno_agents.web.{module}.local_today", lambda settings: TODAY, raising=False
        )
    monkeypatch.setattr("reno_agents.web.routes.vendors.local_today", lambda settings: TODAY)


class Scene:
    def __init__(self, factory: sessionmaker[Session], unit_id: str, pm: User) -> None:
        self.factory, self.unit_id, self.pm = factory, unit_id, pm
        with factory() as s:
            tasks = list(s.scalars(select(Task).where(Task.unit_id == unit_id)))
            tasks.sort(key=lambda t: (t.trade, t.id))
            self.ids = [t.id for t in tasks]
        self.first, self.second, self.third = self.ids[:3]

    def links(self) -> list[tuple[str, str]]:
        with self.factory() as s:
            rows = s.scalars(select(TaskLink).order_by(TaskLink.created_at))
            return [(r.before_task_id, r.after_task_id) for r in rows]


@pytest.fixture
def scene(factory: sessionmaker[Session], login_as: LoginAs) -> Scene:
    pm = login_as("pm")
    planned = in_progress_unit(factory, sample_settings(), pm_id=pm.id)
    return Scene(factory, planned.unit_id, pm)


def _post(client: TestClient, path: str, data: dict[str, object] | None = None, **kw) -> Response:
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)}, **kw)


def _link(client: TestClient, scene: Scene, before: str, after: str) -> Response:
    return _post(client, f"/units/{scene.unit_id}/tasks/{after}/links", {"before_task_id": before})


# --- CSRF and identity ---


def test_posts_without_or_with_a_wrong_csrf_token_are_403(client: TestClient, scene: Scene) -> None:
    path = f"/units/{scene.unit_id}/tasks/{scene.second}/links"
    assert client.post(path, data={"before_task_id": scene.first}).status_code == 403
    bad = client.post(path, data={"before_task_id": scene.first, "csrf_token": "forged"})
    assert bad.status_code == 403
    assert scene.links() == []
    _link(client, scene, scene.first, scene.second)
    [(_, _)] = scene.links()
    with scene.factory() as s:
        link_id = s.scalars(select(TaskLink.id)).one()
    gone = f"/units/{scene.unit_id}/links/{link_id}/delete"
    assert client.post(gone).status_code == 403
    assert client.post(gone, data={"csrf_token": "forged"}).status_code == 403
    assert len(scene.links()) == 1


def test_a_get_on_the_post_only_routes_changes_nothing(client: TestClient, scene: Scene) -> None:
    path = f"/units/{scene.unit_id}/tasks/{scene.second}/links?before_task_id={scene.first}"
    assert client.get(path).status_code in (404, 405)
    assert scene.links() == []


def test_anonymous_and_other_roles_cannot_post(
    app, client: TestClient, scene: Scene, make_user
) -> None:
    path = f"/units/{scene.unit_id}/tasks/{scene.second}/links"
    with TestClient(app, follow_redirects=False) as anon:
        resp = anon.post(path, data={"before_task_id": scene.first, "csrf_token": csrf(anon)})
        assert resp.status_code in (303, 401, 403)
    for role in ("admin", "asset_manager", "leasing", "field_inspector", "qa_reviewer", "pm"):
        user = make_user(role)
        with TestClient(app, follow_redirects=False) as c:
            assert login(c, user.email) == 303
            resp = c.post(path, data={"before_task_id": scene.first, "csrf_token": csrf(c)})
            assert resp.status_code in (403, 404), (role, resp.status_code)
    assert scene.links() == []


def test_a_pm_of_another_unit_cannot_touch_links_of_this_one(
    app, client: TestClient, scene: Scene, make_user, factory: sessionmaker[Session]
) -> None:
    _link(client, scene, scene.first, scene.second)
    with factory() as s:
        link_id = s.scalars(select(TaskLink.id)).one()
    other = make_user("pm")
    in_progress_unit(factory, sample_settings(), pm_id=other.id, code="U-TRACK-OTHER")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, other.email) == 303
        for path in (
            f"/units/{scene.unit_id}/links/{link_id}/delete",
            f"/units/{scene.unit_id}/tasks/{scene.third}/links",
        ):
            resp = c.post(path, data={"before_task_id": scene.first, "csrf_token": csrf(c)})
            assert resp.status_code in (403, 404)
    assert len(scene.links()) == 1


# --- crafted fields -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["", " ", "x" * 65, "x" * 100_000, "\x00", "../../etc/passwd", "' OR 1=1 --", "‮", "%00"],
)
def test_odd_before_task_values_are_refused_without_a_500(
    client: TestClient, scene: Scene, value: str
) -> None:
    resp = _link(client, scene, value, scene.second)
    assert resp.status_code in (404, 413, 422), resp.status_code
    assert scene.links() == []


def test_repeated_and_extra_fields(client: TestClient, scene: Scene) -> None:
    path = f"/units/{scene.unit_id}/tasks/{scene.third}/links"
    resp = client.post(
        path,
        data={
            "before_task_id": [scene.first, scene.second],
            "after_task_id": scene.first,
            "unit_id": "x",
            "csrf_token": csrf(client),
        },
    )
    # whichever one is read, at most one link is made and it ends at the URL's task
    assert resp.status_code in (303, 422)
    assert all(after == scene.third for _, after in scene.links())
    assert len(scene.links()) <= 1


def test_json_and_multipart_bodies_do_not_500(client: TestClient, scene: Scene) -> None:
    path = f"/units/{scene.unit_id}/tasks/{scene.second}/links"
    token = csrf(client)
    r1 = client.post(path, json={"before_task_id": scene.first}, headers={"x-csrf-token": token})
    r2 = client.post(
        path, content=b"\xff\xfe", headers={"content-type": "application/x-www-form-urlencoded"}
    )
    r3 = client.post(path, content="{", headers={"content-type": "application/json"})
    assert {r1.status_code, r2.status_code, r3.status_code} <= {400, 403, 415, 422}
    assert scene.links() == []


def test_a_task_cannot_be_linked_after_the_unit_leaves_the_working_stages(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        unit = s.get(Unit, scene.unit_id)
        assert unit is not None
        unit.stage = "qa_review"
        s.commit()
    assert _link(client, scene, scene.first, scene.second).status_code == 422
    assert scene.links() == []


# --- output handling ---


def test_markup_in_task_work_is_escaped_on_the_page_the_loop_message_and_the_audit(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        for task_id in (scene.first, scene.second):
            task = s.get(Task, task_id)
            assert task is not None
            line = s.get(ScopeLine, task.scope_line_id)
            assert line is not None
            line.description = f"{XSS}\nline two"
        s.commit()
    assert _link(client, scene, scene.first, scene.second).status_code == 303
    loop = _link(client, scene, scene.second, scene.first)
    assert loop.status_code == 422
    page = client.get(f"/units/{scene.unit_id}/tracking").text
    audit = client.get(f"/units/{scene.unit_id}/_audit").text
    for body in (loop.text, page, audit):
        assert "<img src=x" not in body
    assert "&lt;img src=x" in page


# --- state that should never be reachable ---


def test_pages_survive_a_loop_hidden_behind_a_finished_task(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    """The same sequence as tests/services/test_qa_b4_order_adv.py, then every page that plans."""
    settings = sample_settings()
    with factory() as s:
        set_task_status(s, scene.first, "done", actor_id=scene.pm.id, today=TODAY)
        for before, after in ((scene.first, scene.second), (scene.second, scene.first)):
            with contextlib.suppress(ValueError):
                add_link(
                    s, scene.unit_id, before_task_id=before, after_task_id=after,
                    actor_id=scene.pm.id, today=TODAY, settings=settings,
                )  # fmt: skip
        with contextlib.suppress(ValueError):
            set_task_status(s, scene.first, "in_progress", actor_id=scene.pm.id, today=TODAY)
        s.commit()
    for path in (
        f"/units/{scene.unit_id}",
        f"/units/{scene.unit_id}/tracking",
        f"/units/{scene.unit_id}/overview",
        "/",
    ):
        resp = client.get(path)
        assert resp.status_code in (200, 404), (path, resp.status_code)


def test_tracking_page_with_many_tasks_stays_small(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    """Each task offers every other task in a select: size grows with the square of the tasks."""
    with factory() as s:
        template = s.scalars(select(Task).where(Task.unit_id == scene.unit_id)).first()
        assert template is not None
        for _i in range(80):
            s.add(
                Task(
                    unit_id=template.unit_id,
                    scope_line_id=template.scope_line_id,
                    trade=template.trade,
                    hours=template.hours,
                    remaining_hours=template.remaining_hours,
                    planned_start=template.planned_start,
                    planned_finish=template.planned_finish,
                )
            )
        s.commit()
    start = time.perf_counter()
    resp = client.get(f"/units/{scene.unit_id}/tracking")
    elapsed = time.perf_counter() - start
    assert resp.status_code == 200
    assert len(resp.text) < 2_000_000
    assert elapsed < 10
    assert re.search(r"<select", resp.text)


# --- the admin vendor pages ---


def test_vendor_pages_escape_markup_and_404_unknown_ids(
    app, client: TestClient, scene: Scene, make_user, factory: sessionmaker[Session]
) -> None:
    from decimal import Decimal

    from reno_agents.services.commissions import commission_tasks
    from reno_agents.services.vendors import VendorInput, add_vendor

    with factory() as s:
        vendor = add_vendor(
            s,
            VendorInput(f"{XSS} Co", ("paint",), XSS, "555", "v@example.com", f"{XSS}\nnote"),
            actor_id=scene.pm.id,
        )
        commission_tasks(
            s, scene.unit_id, vendor_id=vendor.id, task_ids=[scene.first],
            quote=Decimal("1"), actor_id=scene.pm.id, today=TODAY,
        )  # fmt: skip
        s.commit()
        vendor_id = vendor.id
    admin = make_user("admin")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, admin.email) == 303
        for path in ("/vendors/summary", f"/vendors/{vendor_id}/summary", "/vendors"):
            resp = c.get(path)
            assert resp.status_code == 200, path
            assert "<img src=x" not in resp.text, path
        for bad in ("nope", "%00", "..%2f..%2fetc", "x" * 5000):
            assert c.get(f"/vendors/{bad}/summary").status_code in (404, 422, 400)
        # POST to the GET-only routes
        assert c.post("/vendors/summary", data={"csrf_token": csrf(c)}).status_code in (404, 405)


@pytest.mark.parametrize(
    "role", ["pm", "asset_manager", "leasing", "field_inspector", "qa_reviewer"]
)
def test_vendor_summary_is_closed_to_every_non_admin(
    app, scene: Scene, make_user, role: str, factory: sessionmaker[Session]
) -> None:
    user = make_user(role)
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, user.email) == 303
        for path in ("/vendors/summary", "/vendors/anything/summary"):
            assert c.get(path).status_code == 403
        assert "Summary across units" not in c.get("/vendors").text
    with TestClient(app, follow_redirects=False) as anon:
        assert anon.get("/vendors/summary").status_code in (303, 401, 403)


# --- change requests with links ---


def _small_change():
    from decimal import Decimal

    from reno_agents.domain.enums import Tier
    from reno_agents.services.coordination import ChangeLine

    return ChangeLine(
        issue_id=None, description="Small patch", substitution_group=None, task_code=None,
        measured_qty=Decimal("1"), qty_unit="each", tier=Tier.LOW, estimate=Decimal("10"),
        room="Kitchen", labor_rate=Decimal("0"),
    )  # fmt: skip


def test_a_change_request_keeps_the_links_and_leaves_them_alone(
    scene: Scene, factory: sessionmaker[Session]
) -> None:
    from plan_support import reference

    from reno_agents.services.coordination import submit_change_request

    settings = sample_settings()
    with factory() as s:
        add_link(
            s, scene.unit_id, before_task_id=scene.first, after_task_id=scene.second,
            actor_id=scene.pm.id, today=TODAY, settings=settings,
        )  # fmt: skip
        approval = submit_change_request(
            s, scene.unit_id, [_small_change()], actor_id=scene.pm.id, settings=settings,
            ref=reference(settings), today=TODAY,
        )  # fmt: skip
        s.commit()
        assert approval.decision == "auto"
        first, second = s.get(Task, scene.first), s.get(Task, scene.second)
        assert first is not None and second is not None
        assert second.planned_start > first.planned_finish
    assert scene.links() == [(scene.first, scene.second)]


def test_a_change_request_while_a_hidden_loop_exists_fails_cleanly_and_names_work(
    scene: Scene, factory: sessionmaker[Session]
) -> None:
    from plan_support import reference

    from reno_agents.services.coordination import submit_change_request

    settings = sample_settings()
    with factory() as s:
        set_task_status(s, scene.first, "done", actor_id=scene.pm.id, today=TODAY)
        for before, after in ((scene.first, scene.second), (scene.second, scene.first)):
            try:
                add_link(
                    s, scene.unit_id, before_task_id=before, after_task_id=after,
                    actor_id=scene.pm.id, today=TODAY, settings=settings,
                )  # fmt: skip
            except ValueError:
                pytest.skip("fixed: the loop is refused when the second link is added")
        try:
            set_task_status(s, scene.first, "in_progress", actor_id=scene.pm.id, today=TODAY)
        except ValueError:
            pytest.skip("fixed: reopening is refused")
        with pytest.raises(ValueError) as caught:
            submit_change_request(
                s, scene.unit_id, [_small_change()], actor_id=scene.pm.id, settings=settings,
                ref=reference(settings), today=TODAY,
            )  # fmt: skip
        message = str(caught.value)
    assert scene.first not in message and scene.second not in message, "raw task ids shown"
