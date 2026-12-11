"""P3QA adversarial: CSRF on every state-changing route, and "GET never changes state".

Routes are discovered from the app itself, so a new POST route is attacked automatically. The
attacker is signed in holding every role (except leasing) and is the PM of the unit, so the only
thing that can stop a request is the CSRF check. Each variant must be a 403 and change no row.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount
from test_p3qa_aauth_support import (
    ALL_ROLES,
    Env,
    UnitWorld,
    csrf,
    extract_csrf,
    make_env,
    seed_unit,
    sign_in,
    snapshot,
)

from reno_agents import passwords
from reno_agents.db.models import Outbox

OWNER_ROLES = tuple(r for r in ALL_ROLES if r != "leasing")
CSRF_MESSAGE = "This form has expired"


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


def _walk(routes: list[Any], prefix: str = "") -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in routes:
        if isinstance(route, APIRoute):
            out |= {(m, prefix + route.path) for m in route.methods - {"HEAD"}}
        elif hasattr(route, "original_router"):
            sub = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            out |= _walk(route.original_router.routes, prefix + sub)
        elif isinstance(route, Mount):
            continue
        else:  # a plain Starlette route would get no CSRF dependency
            raise AssertionError(f"unexpected route type {type(route).__name__}")
    return out


def _routes() -> list[tuple[str, str]]:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        for env in make_env(Path(tmp)):
            return sorted(_walk(list(env.app.routes)))
    raise AssertionError("no app")


ROUTES = _routes()
POSTS = [path for method, path in ROUTES if method == "POST"]
GETS = [path for method, path in ROUTES if method == "GET"]


def test_route_discovery_found_the_app() -> None:
    assert len(POSTS) >= 30 and len(GETS) >= 20
    assert {m for m, _ in ROUTES} <= {"GET", "POST"}, "a PUT/PATCH/DELETE route appeared"


class World:
    def __init__(self, env: Env, client: TestClient, unit: UnitWorld, user_id: str, token: str):
        self.env, self.client, self.unit, self.user_id, self.token = (
            env, client, unit, user_id, token,
        )  # fmt: skip

    def path(self, template: str) -> str:
        u = self.unit
        values = {
            "unit_id": u.unit_id, "media_id": u.video_id, "frame_id": u.frame_id,
            "issue_id": u.issue_id, "task_id": u.task_id, "line_id": u.line_id, "po_id": u.po_id,
            "report_id": u.report_id, "approval_id": u.approval_id, "job_id": u.job_id,
            "user_id": self.user_id, "upload_id": "00000000-0000-0000-0000-000000000000",
            "outbox_id": self.unit.extra["outbox_id"], "kind": "inventory", "section": "budget",
            # CSRF is checked before anything is looked up, so these need not exist.
            "vendor_id": "00000000-0000-0000-0000-000000000000",
            "commission_id": "00000000-0000-0000-0000-000000000000",
            "link_id": "00000000-0000-0000-0000-000000000000",
        }  # fmt: skip
        return template.format(**values)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    for env in make_env(tmp_path):
        with env.client() as client:
            boss = sign_in(env, client, *OWNER_ROLES)
            unit = seed_unit(env, "U-CSRF", label="csrf unit", pm_user_id=boss.id)
            with env.factory() as s:
                box = Outbox(to=["a@example.com"], subject="s", body="b", status="failed",
                             attempts=5)  # fmt: skip
                s.add(box)
                s.commit()
                unit.extra["outbox_id"] = box.id
            token = extract_csrf(client.get("/").text)
            yield World(env, client, unit, boss.id, token)


def _other_session_token(env: Env) -> str:
    with env.client() as other:
        sign_in(env, other, "pm")
        return csrf(other)


FORM = {"status": "done", "amount": "5", "kind": "materials", "decision": "approve",
        "roles": "admin", "password": "another long password", "email": "x@example.com",
        "display_name": "X", "code": "U-NEW", "label": "L", "description": "d", "sku": "SKU-1",
        "expected_delivery": "2026-12-10", "report_id": "r", "note": "n"}  # fmt: skip


def _variants(w: World) -> dict[str, dict[str, Any]]:
    good = w.token
    other = _other_session_token(w.env)
    return {
        "missing": {"data": FORM},
        "wrong-form": {"data": {**FORM, "csrf_token": "A" * 43}},
        "other-session-form": {"data": {**FORM, "csrf_token": other}},
        "other-session-header": {"data": FORM, "headers": {"X-CSRF-Token": other}},
        "token-in-query-urlencoded-body": {"data": FORM, "params": {"csrf_token": good}},
        "token-in-json-body": {
            "content": json.dumps({**FORM, "csrf_token": good}),
            "headers": {"Content-Type": "application/json"},
        },
        "token-in-text-plain-body": {
            "content": f"csrf_token={good}&status=done",
            "headers": {"Content-Type": "text/plain"},
        },
        "htmx-headers-no-token": {
            "data": FORM,
            "headers": {"HX-Request": "true", "HX-Current-URL": "http://testserver/"},
        },
        "empty-header-overrides-good-form": {
            "data": {**FORM, "csrf_token": good},
            "headers": {"X-CSRF-Token": ""},
        },
        "padded-header": {"data": FORM, "headers": {"X-CSRF-Token": f" {good} "}},
        "token-in-multipart-body-not-query": {
            "files": {"file": ("a.jpg", b"\xff\xd8\xff", "image/jpeg")},
            "data": {**FORM, "csrf_token": good},
        },
        "cookie-named-like-token": {"data": FORM, "cookies": {"csrf_token": good}},
    }


VARIANT_NAMES = [
    "missing", "wrong-form", "other-session-form", "other-session-header",
    "token-in-query-urlencoded-body", "token-in-json-body", "token-in-text-plain-body",
    "htmx-headers-no-token", "empty-header-overrides-good-form", "padded-header",
    "token-in-multipart-body-not-query", "cookie-named-like-token",
]  # fmt: skip


@pytest.mark.parametrize("route", POSTS)
def test_every_post_refuses_every_csrf_variant(world: World, route: str) -> None:
    variants = _variants(world)
    assert set(variants) == set(VARIANT_NAMES)
    path = world.path(route)
    before = snapshot(world.env.engine)
    failures = []
    for name, kwargs in variants.items():
        cookies = kwargs.pop("cookies", None)
        if cookies:
            for k, v in cookies.items():
                world.client.cookies.set(k, v)
        resp = world.client.post(path, **kwargs)
        if cookies:
            for k in cookies:
                world.client.cookies.delete(k)
        if resp.status_code != 403 or CSRF_MESSAGE not in resp.text:
            failures.append((name, resp.status_code))
    assert not failures, failures
    assert snapshot(world.env.engine) == before


@pytest.mark.parametrize("route", POSTS)
def test_post_without_any_session_is_refused(tmp_path: Path, route: str) -> None:
    for env in make_env(tmp_path):
        with env.client() as client:
            boss = env.user(*OWNER_ROLES)
            unit = seed_unit(env, "U-ANON", label="anon", pm_user_id=boss.id)
            unit.extra["outbox_id"] = "x"
            w = World(env, client, unit, boss.id, "")
            before = snapshot(env.engine)
            resp = client.post(w.path(route), data={**FORM, "csrf_token": "guess"})
            assert resp.status_code == 403
            assert snapshot(env.engine) == before


def test_anonymous_token_dies_at_login(tmp_path: Path) -> None:
    """The token an attacker could plant or see before login is not the one after it."""
    for env in make_env(tmp_path):
        with env.client() as client:
            before_login = csrf(client)
            sign_in(env, client, "admin")
            after_login = extract_csrf(client.get("/admin/users").text)
            assert before_login != after_login
            resp = client.post("/admin/outbox/retry-all", data={"csrf_token": before_login})
            assert resp.status_code == 403


# --- GET never changes state ------------------------------------------------------------------


@pytest.mark.parametrize("route", GETS)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_get_never_changes_a_row(world: World, route: str, method: str) -> None:
    path = world.path(route)
    if route == "/units/{unit_id}/media/{media_id}/thumb":
        path = path.replace(world.unit.video_id, world.unit.photo_id)
    before = snapshot(world.env.engine)
    resp = world.client.request(method, path, headers={"HX-Request": "true"})
    assert resp.status_code < 500, (path, resp.status_code)
    resp = world.client.request(method, path)
    assert resp.status_code < 500, (path, resp.status_code)
    assert snapshot(world.env.engine) == before


def test_query_string_actions_on_get_do_nothing(world: World) -> None:
    """Classic GET-CSRF: action words in a query string must not trigger anything."""
    u = world.unit
    before = snapshot(world.env.engine)
    for path in [
        f"/units/{u.unit_id}/pos/{u.po_id}?sign=1&expected_delivery=2026-12-10",
        f"/units/{u.unit_id}/tracking?status=done&task_id={u.task_id}",
        f"/jobs?status=failed&retry={u.job_id}",
        "/admin/outbox?status=failed&retry=all",
        f"/admin/users?deactivate={world.user_id}",
        "/logout",
    ]:
        resp = world.client.get(path)
        assert resp.status_code in (200, 303, 404, 405, 422), (path, resp.status_code)
    assert snapshot(world.env.engine) == before
    # still signed in: GET /logout did not sign out
    assert world.client.get("/").status_code == 200
