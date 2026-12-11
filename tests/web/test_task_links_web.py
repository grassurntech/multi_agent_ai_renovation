"""Task order on the progress page: "must finish before" links."""

import html
import re

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from httpx import Response
from plan_support import sample_settings
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import TODAY, in_progress_unit

from reno_agents.db.models import Task, TaskLink, User


@pytest.fixture(autouse=True)
def _pin_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("routes.tracking", "routes.changes", "routes.task_links", "unit_view"):
        monkeypatch.setattr(
            f"reno_agents.web.{module}.local_today", lambda settings: TODAY, raising=False
        )


class Scene:
    def __init__(self, factory: sessionmaker[Session], unit_id: str) -> None:
        self.factory, self.unit_id = factory, unit_id
        with factory() as s:
            tasks = list(s.scalars(select(Task).where(Task.unit_id == unit_id)))
            # Two tasks of different lines, in a stable order.
            tasks.sort(key=lambda t: (t.trade, t.id))
            self.first, self.second, self.third = tasks[0].id, tasks[1].id, tasks[2].id

    def links(self) -> list[tuple[str, str]]:
        with self.factory() as s:
            rows = s.scalars(select(TaskLink).order_by(TaskLink.created_at))
            return [(r.before_task_id, r.after_task_id) for r in rows]


@pytest.fixture
def scene(factory: sessionmaker[Session], login_as: LoginAs) -> Scene:
    pm = login_as("pm")
    planned = in_progress_unit(factory, sample_settings(), pm_id=pm.id)
    return Scene(factory, planned.unit_id)


def _post(client: TestClient, path: str, data: dict[str, object] | None = None) -> Response:
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)})


def _link(client: TestClient, scene: Scene, before: str, after: str) -> Response:
    return _post(client, f"/units/{scene.unit_id}/tasks/{after}/links", {"before_task_id": before})


def _task_card(page: str, task_id: str) -> str:
    start = page.index(f'id="task-{task_id}"')
    return page[start : page.index("</article>", start)]


def test_pm_adds_and_removes_link_from_tracking(client: TestClient, scene: Scene) -> None:
    page = client.get(f"/units/{scene.unit_id}/tracking").text
    card = _task_card(page, scene.second)
    assert f'action="/units/{scene.unit_id}/tasks/{scene.second}/links"' in card
    assert 'name="before_task_id"' in card
    assert f'value="{scene.second}"' not in card.split('name="before_task_id"')[1]  # not itself

    resp = _link(client, scene, scene.first, scene.second)

    assert resp.status_code == 303
    assert resp.headers["location"] == (
        f"/units/{scene.unit_id}/tracking?notice=link_added#task-{scene.second}"
    )
    assert scene.links() == [(scene.first, scene.second)]
    page = client.get(resp.headers["location"]).text
    assert "Task order saved." in page
    card = _task_card(page, scene.second)
    assert "Must finish first:" in card
    [link_id] = re.findall(r"/links/([0-9a-f-]{36})/delete", card)
    # A task already waited for is no longer offered.
    options = re.search(r'<select[^>]*name="before_task_id".*?</select>', card, re.S)
    assert options and f'value="{scene.first}"' not in options.group(0)

    gone = _post(client, f"/units/{scene.unit_id}/links/{link_id}/delete")

    assert gone.status_code == 303
    assert "?notice=link_removed#task-" in gone.headers["location"]
    assert scene.links() == []
    assert "Must finish first:" not in _task_card(
        client.get(f"/units/{scene.unit_id}/tracking").text, scene.second
    )


def test_loop_message_shown(client: TestClient, scene: Scene) -> None:
    assert _link(client, scene, scene.first, scene.second).status_code == 303

    resp = _link(client, scene, scene.second, scene.first)

    assert resp.status_code == 422
    assert "would wait for each other" in resp.text
    assert scene.links() == [(scene.first, scene.second)]
    assert scene.first not in resp.text  # work is named, not ids


def test_a_task_cannot_wait_for_itself(client: TestClient, scene: Scene) -> None:
    resp = _link(client, scene, scene.first, scene.first)

    assert resp.status_code == 422
    assert "can't wait for itself" in html.unescape(resp.text)
    assert scene.links() == []


def test_the_same_link_twice_is_422(client: TestClient, scene: Scene) -> None:
    _link(client, scene, scene.first, scene.second)

    assert _link(client, scene, scene.first, scene.second).status_code == 422
    assert scene.links() == [(scene.first, scene.second)]


def test_a_missing_choice_is_422(client: TestClient, scene: Scene) -> None:
    resp = _post(client, f"/units/{scene.unit_id}/tasks/{scene.second}/links", {})

    assert resp.status_code == 422
    assert scene.links() == []


def test_crafted_post_other_units_task_404(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    pm = next(iter(_users(factory)))
    other = in_progress_unit(factory, sample_settings(), pm_id=pm.id, code="U-TRACK-9")
    other_scene = Scene(factory, other.unit_id)

    assert _link(client, scene, other_scene.first, scene.second).status_code == 404
    assert _link(client, scene, scene.first, other_scene.second).status_code == 404
    assert _link(client, scene, "no-such-task", scene.second).status_code == 404
    assert _link(client, scene, scene.first, "no-such-task").status_code == 404
    assert scene.links() == []

    # And a link of another unit can't be removed through this one.
    assert _link(client, other_scene, other_scene.first, other_scene.second).status_code == 303
    with factory() as s:
        theirs = s.scalars(select(TaskLink.id)).one()
    assert _post(client, f"/units/{scene.unit_id}/links/{theirs}/delete").status_code == 404
    assert other_scene.links() == [(other_scene.first, other_scene.second)]


def _users(factory: sessionmaker[Session]) -> list[User]:
    with factory() as s:
        return list(s.scalars(select(User)))


def test_a_reader_sees_the_order_but_no_forms(
    app, client: TestClient, scene: Scene, make_user
) -> None:
    from conftest import login

    _link(client, scene, scene.first, scene.second)
    admin = make_user("admin")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, admin.email) == 303
        page = c.get(f"/units/{scene.unit_id}/tracking").text

    assert "Must finish first:" in _task_card(page, scene.second)
    assert "/links" not in page


def test_only_the_units_pm_can_post(app, client: TestClient, scene: Scene, make_user) -> None:
    from conftest import login

    other = make_user("pm")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, other.email) == 303
        resp = c.post(
            f"/units/{scene.unit_id}/tasks/{scene.second}/links",
            data={"before_task_id": scene.first, "csrf_token": csrf(c)},
        )

    assert resp.status_code == 404  # not their unit at all
    assert scene.links() == []


def test_the_audit_log_names_the_work_not_ids(client: TestClient, scene: Scene) -> None:
    _link(client, scene, scene.first, scene.second)

    audit = client.get(f"/units/{scene.unit_id}/_audit").text

    assert "must finish before" in audit
    assert scene.first not in audit and scene.second not in audit


def test_tasks_with_the_same_wording_are_told_apart_by_their_dates(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        twin = s.get(Task, scene.first)
        assert twin is not None
        copy = Task(
            unit_id=twin.unit_id,
            scope_line_id=twin.scope_line_id,
            trade=twin.trade,
            hours=twin.hours,
            remaining_hours=twin.remaining_hours,
            planned_start=twin.planned_start.replace(day=twin.planned_start.day + 1),
            planned_finish=twin.planned_finish.replace(day=twin.planned_finish.day + 1),
        )
        s.add(copy)
        s.commit()

    page = client.get(f"/units/{scene.unit_id}/tracking").text
    options = re.search(
        r'<select[^>]*name="before_task_id".*?</select>', _task_card(page, scene.second), re.S
    )

    assert options
    labels = re.findall(r"<option value=\"[^\"]+\">([^<]*)</option>", options.group(0))
    assert len(labels) == len(set(labels)), labels
