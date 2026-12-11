# ruff: noqa: F811  (the scene fixture is imported from the task links web tests)
"""QA (batch 4, PR 3): extra probes for the task order routes and the tracking page."""

import re

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_task_links_web import (  # noqa: F401  (fixtures)
    Scene,
    _link,
    _pin_everywhere,
    _post,
    _task_card,
    scene,
)

from reno_agents.db.models import ScopeLine, Task, TaskLink, Unit


def test_a_work_description_with_markup_is_escaped_in_the_choices(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        task = s.get_one(Task, scene.first)
        line = s.get_one(ScopeLine, task.scope_line_id)
        line.description = "<script>alert(1)</script>"
        s.commit()
    page = client.get(f"/units/{scene.unit_id}/tracking").text
    assert "<script>alert(1)</script>" not in page


def test_an_oversized_before_task_id_is_422_not_500(client: TestClient, scene: Scene) -> None:
    resp = _link(client, scene, "x" * 5000, scene.second)
    assert resp.status_code == 422
    assert scene.links() == []


def test_links_are_refused_once_the_unit_is_complete(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    assert _link(client, scene, scene.first, scene.second).status_code == 303
    with factory() as s:
        unit = s.get_one(Unit, scene.unit_id)
        unit.stage = "work_complete"
        s.commit()
    assert _link(client, scene, scene.first, scene.third).status_code == 422
    [(link_id,)] = [(i,) for i in _ids(factory)]
    assert _post(client, f"/units/{scene.unit_id}/links/{link_id}/delete").status_code == 422
    assert scene.links() == [(scene.first, scene.second)]
    page = client.get(f"/units/{scene.unit_id}/tracking").text
    assert "/links" not in page  # no forms once the unit is past the work


def _ids(factory: sessionmaker[Session]) -> list[str]:
    with factory() as s:
        return list(s.scalars(select(TaskLink.id)))


def test_a_done_task_in_the_chain_does_not_block_the_page_or_the_replan(
    client: TestClient, scene: Scene, factory: sessionmaker[Session]
) -> None:
    assert _link(client, scene, scene.first, scene.second).status_code == 303
    with factory() as s:
        done = s.get_one(Task, scene.first)
        done.status = "done"
        s.commit()
    page = client.get(f"/units/{scene.unit_id}/tracking")
    assert page.status_code == 200
    # Adding a link whose "before" is already done is kept and harmless.
    assert _link(client, scene, scene.first, scene.third).status_code == 303
    assert len(scene.links()) == 2
    card = _task_card(client.get(f"/units/{scene.unit_id}/tracking").text, scene.third)
    assert re.search(r"/links/[0-9a-f-]{36}/delete", card)


def test_every_other_page_survives_a_link(client: TestClient, scene: Scene) -> None:
    assert _link(client, scene, scene.first, scene.second).status_code == 303
    for path in ("", "/tracking", "/_audit"):
        assert client.get(f"/units/{scene.unit_id}{path}").status_code == 200, path
    assert client.get("/dashboard").status_code in (200, 303, 404)
