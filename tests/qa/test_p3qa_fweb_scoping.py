# ruff: noqa: F811  (pytest fixtures imported from test_p3qa_fweb_support)
"""P3QA-FWEB: unit scoping (ids from another unit → 404), role combinations, and media serving.

Builds on the seed helpers in ``tests/web`` (loaded by path) and the fixtures of
``test_p3qa_fweb_support``.
"""

import importlib.util
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_fweb_support import (  # noqa: F401  (fixtures are used by name)
    login,
    post,
    put,
    qa_app,
    qa_client,
    qa_factory,
    qa_fast_hashing,
    qa_make_user,
    qa_settings,
)

from reno_agents.config import Settings
from reno_agents.db.models import CostEntry, QaReport, Task, Unit, User
from reno_agents.media.store import LocalMediaStore

REPO = Path(__file__).resolve().parents[2]
MakeUser = Callable[..., User]


def _load(name: str) -> ModuleType:
    path = REPO / "tests" / "web" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_p3qa_fweb_scope_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = _load("seed_units")
qa_support = _load("qa_support")


def _store(settings: Settings) -> LocalMediaStore:
    return LocalMediaStore(settings.media_root)


# --- QA reports and POs of another unit ---------------------------------------------------------


@pytest.fixture
def two_qa_units(qa_factory: sessionmaker[Session], qa_make_user: MakeUser) -> tuple[Any, Any]:
    pm = qa_make_user("pm")
    a = qa_support.make_qa_unit(qa_factory, code="U-QA-A", pm_user_id=pm.id)
    b = qa_support.make_qa_unit(qa_factory, code="U-QA-B", pm_user_id=pm.id)
    return a, b


@pytest.mark.parametrize("suffix", ["pdf", "bundle.zip"])
def test_qa_report_of_other_unit_is_404(
    qa_client: TestClient, qa_make_user: MakeUser, two_qa_units: tuple[Any, Any], suffix: str
) -> None:
    a, b = two_qa_units
    reviewer = qa_make_user("qa_reviewer")
    assert login(qa_client, reviewer.email).status_code == 303
    assert qa_client.get(f"/units/{a.unit_id}/qa/{a.report_id}/{suffix}").status_code == 200
    assert qa_client.get(f"/units/{a.unit_id}/qa/{b.report_id}/{suffix}").status_code == 404
    assert qa_client.get(f"/units/no-such/qa/{a.report_id}/{suffix}").status_code == 404


@pytest.mark.parametrize("suffix", ["", "/pdf"])
def test_po_of_other_unit_is_404(
    qa_client: TestClient, qa_make_user: MakeUser, two_qa_units: tuple[Any, Any], suffix: str
) -> None:
    a, b = two_qa_units
    am = qa_make_user("asset_manager")
    assert login(qa_client, am.email).status_code == 303
    assert qa_client.get(f"/units/{a.unit_id}/pos/{a.po_id}{suffix}").status_code == 200
    assert qa_client.get(f"/units/{a.unit_id}/pos/{b.po_id}{suffix}").status_code == 404


def test_sign_po_of_other_unit_is_404(
    qa_client: TestClient, qa_factory: sessionmaker[Session], two_qa_units: tuple[Any, Any]
) -> None:
    a, b = two_qa_units
    with qa_factory() as s:
        unit = s.get(Unit, a.unit_id)
        assert unit is not None
        pm = s.get(User, unit.pm_user_id)
        assert pm is not None
        email = pm.email
    assert login(qa_client, email).status_code == 303
    resp = post(qa_client, f"/units/{a.unit_id}/pos/{b.po_id}/sign")
    assert resp.status_code == 404


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-2: decide with another unit's report_id answers 409, not 404",
)
def test_qa_decide_with_other_units_report_id_is_404(
    qa_client: TestClient, qa_make_user: MakeUser, two_qa_units: tuple[Any, Any]
) -> None:
    """Global Constraint: unit-scoped ids are looked up through the unit (404 outside it)."""
    a, b = two_qa_units
    reviewer = qa_make_user("qa_reviewer")
    assert login(qa_client, reviewer.email).status_code == 303
    resp = post(
        qa_client,
        f"/units/{a.unit_id}/qa/decide",
        {"report_id": b.report_id, "decision": "fail", "note": ""},
    )
    assert resp.status_code == 404


def test_qa_decide_with_other_units_report_id_changes_nothing(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    two_qa_units: tuple[Any, Any],
) -> None:
    a, b = two_qa_units
    reviewer = qa_make_user("qa_reviewer")
    assert login(qa_client, reviewer.email).status_code == 303
    resp = post(
        qa_client,
        f"/units/{a.unit_id}/qa/decide",
        {"report_id": b.report_id, "decision": "fail", "note": ""},
    )
    assert resp.status_code in (404, 409)
    with qa_factory() as s:
        for world in (a, b):
            unit = s.get(Unit, world.unit_id)
            report = s.get(QaReport, world.report_id)
            assert unit is not None and unit.stage == "qa_review"
            assert report is not None and report.decision == "pending"


def test_pm_who_is_also_qa_reviewer_cannot_decide_own_unit(
    qa_client: TestClient, qa_factory: sessionmaker[Session], qa_make_user: MakeUser
) -> None:
    both = qa_make_user("pm", "qa_reviewer")
    world = qa_support.make_qa_unit(qa_factory, code="U-QA-C", pm_user_id=both.id)
    put(qa_factory, world.unit_id, qa=both)
    assert login(qa_client, both.email).status_code == 303
    page = qa_client.get(f"/units/{world.unit_id}/qa")
    assert page.status_code == 200
    assert 'action="/units/' + world.unit_id + '/qa/decide"' not in page.text
    resp = post(
        qa_client,
        f"/units/{world.unit_id}/qa/decide",
        {"report_id": world.report_id, "decision": "pass", "note": "looks fine to me"},
    )
    assert resp.status_code == 403
    with qa_factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None and report.decision == "pending"


def test_admin_alone_reads_qa_but_cannot_decide(
    qa_client: TestClient, qa_factory: sessionmaker[Session], qa_make_user: MakeUser
) -> None:
    world = qa_support.make_qa_unit(qa_factory, code="U-QA-D")
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    assert qa_client.get(f"/units/{world.unit_id}/qa").status_code == 200  # read only
    resp = post(
        qa_client,
        f"/units/{world.unit_id}/qa/decide",
        {"report_id": world.report_id, "decision": "pass"},
    )
    assert resp.status_code == 403


def test_pm_of_another_unit_cannot_rerun_qa(
    qa_client: TestClient, qa_factory: sessionmaker[Session], qa_make_user: MakeUser
) -> None:
    owner = qa_make_user("pm")
    other = qa_make_user("pm")
    world = qa_support.make_qa_unit(qa_factory, code="U-QA-E", pm_user_id=owner.id)
    assert login(qa_client, other.email).status_code == 303
    assert post(qa_client, f"/units/{world.unit_id}/qa/rerun").status_code == 404
    assert login(qa_client, owner.email).status_code == 303
    assert post(qa_client, f"/units/{world.unit_id}/qa/rerun").status_code == 303


# --- tracking: tasks and lines of another unit --------------------------------------------------


@pytest.fixture
def two_live_units(
    qa_factory: sessionmaker[Session], qa_make_user: MakeUser
) -> tuple[User, dict[str, str], dict[str, str]]:
    pm = qa_make_user("pm")
    worlds = []
    for code in ("TRK-A", "TRK-B"):
        unit_id = seed.add_unit(qa_factory, code, stage="in_progress", pm_user_id=pm.id)
        line_id = seed.add_line(qa_factory, unit_id)
        task_id = seed.add_task(qa_factory, unit_id, line_id)
        worlds.append({"unit": unit_id, "line": line_id, "task": task_id})
    return pm, worlds[0], worlds[1]


def test_task_and_line_of_other_unit_are_404(
    qa_client: TestClient,
    qa_factory: sessionmaker[Session],
    two_live_units: tuple[User, dict[str, str], dict[str, str]],
) -> None:
    pm, a, b = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    unit = a["unit"]
    calls = [
        (f"/units/{unit}/tasks/{b['task']}/status", {"status": "done"}),
        (f"/units/{unit}/lines/{b['line']}/cost", {"kind": "materials", "amount": "10"}),
        (f"/units/{unit}/lines/{b['line']}/installed", {"sku": "X"}),
        (f"/units/{unit}/lines/{b['line']}/link", {"sku": "X"}),
        (
            f"/units/{unit}/invoices",
            {
                "invoice_ref": "INV-X",
                "kind": "materials",
                "total": "10",
                f"split_{b['line']}": "10",
            },
        ),
    ]
    for path, data in calls:
        resp = post(qa_client, path, data)
        assert resp.status_code == 404, (path, resp.status_code, resp.text[:200])
    with qa_factory() as s:
        task = s.get(Task, b["task"])
        assert task is not None and task.status == "not_started"
        assert s.scalars(select(CostEntry)).all() == []


def test_pm_of_another_unit_gets_404_on_tracking_posts(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    two_live_units: tuple[User, dict[str, str], dict[str, str]],
) -> None:
    _, a, _ = two_live_units
    stranger = qa_make_user("pm")
    assert login(qa_client, stranger.email).status_code == 303
    unit = a["unit"]
    for path, data in [
        (f"/units/{unit}/tasks/{a['task']}/status", {"status": "done"}),
        (f"/units/{unit}/lines/{a['line']}/cost", {"kind": "materials", "amount": "10"}),
        (f"/units/{unit}/complete", {}),
        (f"/units/{unit}/changes", {}),
    ]:
        assert post(qa_client, path, data).status_code == 404, path


@pytest.mark.parametrize("amount", ["", "-5", "abc", "1,000", "1e3", "0", "10.001"])
def test_cost_amount_refused(
    qa_client: TestClient,
    qa_factory: sessionmaker[Session],
    two_live_units: tuple[User, dict[str, str], dict[str, str]],
    amount: str,
) -> None:
    pm, a, _ = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    resp = post(
        qa_client,
        f"/units/{a['unit']}/lines/{a['line']}/cost",
        {"kind": "materials", "amount": amount},
    )
    assert resp.status_code == 422, resp.text[:200]
    with qa_factory() as s:
        assert s.scalars(select(CostEntry)).all() == []


def test_cost_double_click_is_409_and_recorded_once(
    qa_client: TestClient,
    qa_factory: sessionmaker[Session],
    two_live_units: tuple[User, dict[str, str], dict[str, str]],
) -> None:
    pm, a, _ = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    data = {"kind": "materials", "amount": "12.50", "invoice_ref": "INV-1"}
    path = f"/units/{a['unit']}/lines/{a['line']}/cost"
    assert post(qa_client, path, data).status_code == 303
    assert post(qa_client, path, data).status_code == 409
    with qa_factory() as s:
        assert len(s.scalars(select(CostEntry)).all()) == 1


def test_invoice_split_must_sum(
    qa_client: TestClient,
    qa_factory: sessionmaker[Session],
    two_live_units: tuple[User, dict[str, str], dict[str, str]],
) -> None:
    pm, a, _ = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    resp = post(
        qa_client,
        f"/units/{a['unit']}/invoices",
        {
            "invoice_ref": "INV-2",
            "kind": "materials",
            "total": "100.00",
            f"split_{a['line']}": "99.99",
        },
    )
    assert resp.status_code == 422
    with qa_factory() as s:
        assert s.scalars(select(CostEntry)).all() == []


@pytest.mark.parametrize("hours", ["-1", "abc", "10001", "1e2"])
def test_task_remaining_hours_refused(
    qa_client: TestClient,
    two_live_units: tuple[User, dict[str, str], dict[str, str]],
    hours: str,
) -> None:
    pm, a, _ = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    resp = post(
        qa_client,
        f"/units/{a['unit']}/tasks/{a['task']}/status",
        {"status": "in_progress", "remaining_hours": hours},
    )
    assert resp.status_code == 422


def test_task_bad_status_is_422(
    qa_client: TestClient, two_live_units: tuple[User, dict[str, str], dict[str, str]]
) -> None:
    pm, a, _ = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    resp = post(qa_client, f"/units/{a['unit']}/tasks/{a['task']}/status", {"status": "finished"})
    assert resp.status_code == 422


def test_complete_names_missing_rooms_and_links_to_upload(
    qa_client: TestClient, two_live_units: tuple[User, dict[str, str], dict[str, str]]
) -> None:
    pm, a, _ = two_live_units
    assert login(qa_client, pm.email).status_code == 303
    resp = post(qa_client, f"/units/{a['unit']}/complete")
    assert resp.status_code == 409
    assert "Kitchen" in resp.text
    assert f"/upload?unit_id={a['unit']}" in resp.text


# --- media serving ------------------------------------------------------------------------------


@pytest.fixture
def media_world(qa_factory: sessionmaker[Session], qa_settings: Settings) -> dict[str, str]:
    store = _store(qa_settings)
    ready = seed.add_unit(qa_factory, "MED-READY", stage="ready_to_lease")
    draft = seed.add_unit(qa_factory, "MED-DRAFT", stage="draft")
    out = {
        "ready": ready,
        "draft": draft,
        "ready_after": seed.add_media(qa_factory, store, ready, phase="after"),
        "ready_before": seed.add_media(qa_factory, store, ready, phase="before"),
        "ready_video": seed.add_media(qa_factory, store, ready, phase="after", kind="video"),
        "draft_photo": seed.add_media(qa_factory, store, draft, phase="before"),
    }
    out["frame"] = seed.add_frame(qa_factory, store, out["ready_video"], ready)
    return out


@pytest.mark.parametrize("role", ["field_inspector", "pm", "asset_manager", "qa_reviewer", "admin"])
def test_unit_roles_can_fetch_media_thumbs_and_frames(
    qa_client: TestClient, qa_make_user: MakeUser, media_world: dict[str, str], role: str
) -> None:
    user = qa_make_user(role)
    assert login(qa_client, user.email).status_code == 303
    w = media_world
    photo = qa_client.get(f"/units/{w['draft']}/media/{w['draft_photo']}")
    assert photo.status_code == 200 and photo.headers["content-type"] == "image/jpeg"
    assert photo.headers["content-disposition"] == f'inline; filename="{w["draft_photo"]}.jpg"'
    thumb = qa_client.get(f"/units/{w['draft']}/media/{w['draft_photo']}/thumb")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    frame = qa_client.get(f"/units/{w['ready']}/media/{w['ready_video']}/frames/{w['frame']}")
    assert frame.status_code == 200


def test_leasing_media_access(
    qa_client: TestClient, qa_make_user: MakeUser, media_world: dict[str, str]
) -> None:
    user = qa_make_user("leasing")
    assert login(qa_client, user.email).status_code == 303
    w = media_world
    assert qa_client.get(f"/units/{w['ready']}/media/{w['ready_after']}").status_code == 200
    assert qa_client.get(f"/units/{w['ready']}/media/{w['ready_after']}/thumb").status_code == 200
    for path in (
        f"/units/{w['ready']}/media/{w['ready_before']}",
        f"/units/{w['ready']}/media/{w['ready_video']}",
        f"/units/{w['ready']}/media/{w['ready_video']}/frames/{w['frame']}",
        f"/units/{w['draft']}/media/{w['draft_photo']}",
    ):
        assert qa_client.get(path).status_code == 404, path


def test_media_and_frames_of_other_unit_are_404(
    qa_client: TestClient, qa_make_user: MakeUser, media_world: dict[str, str]
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    w = media_world
    assert qa_client.get(f"/units/{w['ready']}/media/{w['draft_photo']}").status_code == 404
    assert qa_client.get(f"/units/{w['ready']}/media/{w['draft_photo']}/thumb").status_code == 404
    assert (
        qa_client.get(f"/units/{w['draft']}/media/{w['ready_video']}/frames/{w['frame']}")
    ).status_code == 404
    # a real frame under a real media of the same unit, but not that media's frame
    assert (
        qa_client.get(f"/units/{w['ready']}/media/{w['ready_after']}/frames/{w['frame']}")
    ).status_code == 404


@pytest.mark.parametrize(
    "range_header, status, length",
    [("bytes=0-9", 206, 10), ("bytes=-5", 206, 5), ("bytes=100-", 206, None)],
)
def test_video_range_requests(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    media_world: dict[str, str],
    range_header: str,
    status: int,
    length: int | None,
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    w = media_world
    resp = qa_client.get(
        f"/units/{w['ready']}/media/{w['ready_video']}", headers={"Range": range_header}
    )
    assert resp.status_code == status
    if length is not None:
        assert len(resp.content) == length
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_unsatisfiable_range_is_416(
    qa_client: TestClient, qa_make_user: MakeUser, media_world: dict[str, str]
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    w = media_world
    resp = qa_client.get(
        f"/units/{w['ready']}/media/{w['ready_video']}", headers={"Range": "bytes=999999-"}
    )
    assert resp.status_code == 416


def test_media_missing_from_store_is_404(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    unit = seed.add_unit(qa_factory, "MED-GONE")
    media = seed.add_media(qa_factory, _store(qa_settings), unit, put=False)
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    assert qa_client.get(f"/units/{unit}/media/{media}").status_code == 404
    assert qa_client.get(f"/units/{unit}/media/{media}/thumb").status_code == 404


def test_media_with_unserved_mime_is_404(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    unit = seed.add_unit(qa_factory, "MED-HTML")
    media = seed.add_media(
        qa_factory, _store(qa_settings), unit, data=b"<script>x</script>", mime="text/html"
    )
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    assert qa_client.get(f"/units/{unit}/media/{media}").status_code == 404


def test_unit_section_unknown_name_is_404(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    unit = seed.add_unit(qa_factory, "SEC-1")
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    assert qa_client.get(f"/units/{unit}/_nope").status_code == 404
    assert qa_client.get(f"/units/{unit}/_jobs").status_code == 200
    assert qa_client.get("/units/no-such-unit/_issues").status_code == 404


def test_role_failure_before_existence(
    qa_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    """A leasing user asking for a unit page gets 403 whether or not the unit exists."""
    unit = seed.add_unit(qa_factory, "EX-1")
    user = qa_make_user("leasing")
    with TestClient(qa_app, follow_redirects=False) as c:
        assert login(c, user.email).status_code == 303
        assert c.get(f"/units/{unit}").status_code == 403
        assert c.get("/units/does-not-exist").status_code == 403
