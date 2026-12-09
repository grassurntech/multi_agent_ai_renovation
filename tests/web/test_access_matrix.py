"""Route x role access matrix (Review Focus 3).

Every route the app serves must have a row; a route with no row fails
``test_every_route_has_a_row``.
For each row, each of the six roles signs in (holding only that role) and calls the route:

- a role in ``allowed`` (or every role for ``ANY_USER``) gets a status in ``ok`` (default
  200/303);
- any other role gets 403;
- an anonymous caller is redirected to ``/login?next=...``, unless the row is ``PUBLIC``.

POST rows are always sent with a valid CSRF token, so the check is about roles, not CSRF.

**Rows live in ``tests/web/access_rows_<area>.py``** files defining ``ROWS: list[Row]`` (types in
``access_matrix.py``); this module collects every such file. ``access_rows_auth.py`` is the
first one. Use ``params`` to create the objects a
path needs (it gets the ``World`` and the signed-in user, or None) and return the path values.
"""

from collections.abc import Callable
from typing import Any

import pytest
from access_matrix import ANY_USER, PUBLIC, Row, World, collect_rows
from assign_support import assign, unassign_all
from conftest import ROLES, csrf, login
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from seed_units import add_frame, add_media
from sqlalchemy.orm import Session, sessionmaker
from starlette.routing import Mount

from reno_agents.db.models import Unit, User

ALL_ROWS = collect_rows()


# Route modules allowed to skip CSRF. Task 14 adds "reno_agents.web.routes.internal".
EXPECTED_CSRF_EXEMPT: set[str] = set()


def _walk(routes: list[Any], prefix: str = "") -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in routes:
        if isinstance(route, APIRoute):
            out |= {(method, prefix + route.path) for method in route.methods - {"HEAD"}}
        elif hasattr(route, "original_router"):
            # FastAPI >= 0.16x keeps an included router as one entry; walk into it.
            sub_prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            out |= _walk(route.original_router.routes, prefix + sub_prefix)
        elif isinstance(route, Mount) and route.path == "/static":
            continue
        else:
            # A plain Starlette route gets no CSRF dependency and no matrix row: refuse it.
            raise AssertionError(f"unexpected route type {type(route).__name__}: {route!r}")
    return out


def _served_routes(app: FastAPI) -> set[tuple[str, str]]:
    return _walk(list(app.routes))


def test_csrf_exempt_modules_are_only_the_expected_ones(app: FastAPI) -> None:
    assert set(app.state.csrf_exempt_modules) == EXPECTED_CSRF_EXEMPT


def test_every_route_has_a_row(app: FastAPI) -> None:
    served = _served_routes(app)
    keys = [row.key for row in ALL_ROWS]
    assert len(keys) == len(set(keys)), "duplicate rows"
    assert sorted(served - set(keys)) == [], "routes with no access-matrix row"
    assert sorted(set(keys) - served) == [], "rows for routes the app doesn't serve"


@pytest.fixture
def world(factory: sessionmaker[Session]) -> World:
    with factory() as s:
        unit = Unit(code="U-MATRIX-1", label="Matrix unit")
        s.add(unit)
        s.commit()
        return World(factory=factory, unit_id=unit.id)


def _call(
    client: TestClient, row: Row, world: World, user: User | None, *, assigned: bool = True
) -> Any:
    values = dict(row.params(world, user)) if row.params else {}
    # The harness, never a row's ``params``, decides whether the caller is on the unit.
    if not assigned:
        unassign_all(world.factory, world.unit_id)
    elif user is not None:
        assign(world.factory, world.unit_id, user)
    path = row.path.format(**values)
    if row.method == "GET":
        return client.get(path)
    data = {**row.data, "csrf_token": csrf(client)}
    return client.request(row.method, path, data=data)


def _expected(row: Row, role: str | None) -> str:
    if row.allowed == PUBLIC:
        return "ok"
    if role is None:
        return "login"
    if row.allowed == ANY_USER or role in row.allowed:
        return "ok"
    return "forbidden"


@pytest.mark.parametrize("role", [*ROLES, None], ids=[*ROLES, "anonymous"])
@pytest.mark.parametrize("row", ALL_ROWS, ids=[f"{r.method} {r.path}" for r in ALL_ROWS])
def test_access_matrix(
    app: FastAPI,
    world: World,
    make_user: Callable[..., User],
    row: Row,
    role: str | None,
) -> None:
    with TestClient(app, follow_redirects=False) as client:
        user = None
        if role is not None:
            user = make_user(role)
            assert login(client, user.email) == 303
        resp = _call(client, row, world, user)

    expected = _expected(row, role)
    if expected == "ok":
        assert resp.status_code in row.ok, resp.text[:300]
        if resp.status_code == 303:
            assert not resp.headers["location"].startswith("/login?next=")
    elif expected == "forbidden":
        assert resp.status_code == 403
    else:
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login?next=")


UNSAFE_ROWS = [r for r in ALL_ROWS if r.method != "GET"]


@pytest.mark.parametrize("row", UNSAFE_ROWS, ids=[f"{r.method} {r.path}" for r in UNSAFE_ROWS])
def test_unsafe_routes_refuse_a_missing_csrf_token(
    app: FastAPI, world: World, make_user: Callable[..., User], row: Row
) -> None:
    """Review Focus 3: a POST without the token is 403 even for a role that may call it."""
    if any(row.path.startswith(f"/{m.rsplit('.', 1)[-1]}") for m in EXPECTED_CSRF_EXEMPT):
        pytest.skip("CSRF-exempt route")
    allowed = row.allowed
    role = sorted(allowed)[0] if isinstance(allowed, frozenset) else "pm"
    with TestClient(app, follow_redirects=False) as client:
        user = None
        if allowed != PUBLIC:
            user = make_user(role)
            assert login(client, user.email) == 303
        else:
            client.get("/login")  # an anonymous session with a token, which isn't sent
        values = dict(row.params(world, user)) if row.params else {}
        resp = client.request(row.method, row.path.format(**values), data=dict(row.data))
    assert resp.status_code == 403


# Every route that names a unit, directly or through one of its jobs. A new one joins this list by
# having a row, which ``test_every_route_has_a_row`` insists on.
UNIT_ROWS = [r for r in ALL_ROWS if "{unit_id}" in r.path or "{job_id}" in r.path]


# One case per role: a row's setup runs once per world.
NOT_ON_IT = [
    (row, role)
    for row in UNIT_ROWS
    if isinstance(row.allowed, frozenset)
    for role in sorted(row.allowed - {"admin", "leasing"})
]


@pytest.mark.parametrize(
    ("row", "role"), NOT_ON_IT, ids=[f"{r.method} {r.path} {role}" for r, role in NOT_ON_IT]
)
def test_someone_not_on_the_unit_gets_not_found(
    app: FastAPI, world: World, make_user: Callable[..., User], row: Row, role: str
) -> None:
    """The right role is not enough: a direct address of another's unit looks like no unit."""
    with TestClient(app, follow_redirects=False) as client:
        user = make_user(role)
        assert login(client, user.email) == 303
        resp = _call(client, row, world, user, assigned=False)
    assert resp.status_code == 404, (resp.status_code, resp.text[:200])


# The rows above name media that doesn't exist, so they get 404 whoever asks. These use real files.
MEDIA_ROWS = [r for r in UNIT_ROWS if "{media_id}" in r.path and r.method == "GET"]
WORKING_ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer")


@pytest.mark.parametrize("role", WORKING_ROLES)
@pytest.mark.parametrize("row", MEDIA_ROWS, ids=[r.path for r in MEDIA_ROWS])
def test_a_real_file_is_there_only_for_someone_on_the_unit(
    app: FastAPI, world: World, make_user: Callable[..., User], row: Row, role: str
) -> None:
    store = app.state.store
    photo = add_media(world.factory, store, world.unit_id)
    video = add_media(world.factory, store, world.unit_id, kind="video")
    frame = add_frame(world.factory, store, video, world.unit_id)
    path = row.path.format(
        unit_id=world.unit_id,
        media_id=video if "{frame_id}" in row.path else photo,
        frame_id=frame,
    )
    with TestClient(app, follow_redirects=False) as client:
        user = make_user(role)
        assert login(client, user.email) == 303
        assert client.get(path).status_code == 404
        assign(world.factory, world.unit_id, user)
        assert client.get(path).status_code == 200  # so the 404 above was about who asked
