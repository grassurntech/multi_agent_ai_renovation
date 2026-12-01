"""Route x role access matrix (Review Focus 3).

Every route the app serves must have a row; a route with no row fails
``test_every_route_has_a_row``.
For each row, each of the six roles signs in (holding only that role) and calls the route:

- a role in ``allowed`` (or every role for ``ANY_USER``) gets a status in ``ok`` (default
  200/303);
- any other role gets 403;
- an anonymous caller is redirected to ``/login?next=...``, unless the row is ``PUBLIC``.

POST rows are always sent with a valid CSRF token, so the check is about roles, not CSRF.

**Screen tasks add rows in their own file**, ``tests/web/access_rows_<area>.py``, defining
``ROWS: list[Row]``; this module collects every such file. Use ``params`` to create the objects a
path needs (it gets the ``World`` and the signed-in user, or None) and return the path values.
"""

import importlib.util
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from conftest import ROLES, csrf, login
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Unit, User

PUBLIC = "public"  # no sign-in needed
ANY_USER = "any signed-in user"


@dataclass(frozen=True)
class World:
    """Objects every row can use. ``params`` hooks may add more through ``factory``."""

    factory: sessionmaker[Session]
    unit_id: str


@dataclass(frozen=True)
class Row:
    method: str
    path: str  # the route's path template, e.g. "/units/{unit_id}"
    allowed: frozenset[str] | str  # role names, ANY_USER or PUBLIC
    ok: frozenset[int] = frozenset({200, 303})
    data: Mapping[str, str] = field(default_factory=dict)
    params: Callable[[World, User | None], Mapping[str, str]] | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.method, self.path


ROWS: list[Row] = [
    Row("GET", "/healthz", PUBLIC, ok=frozenset({200})),
    Row("GET", "/login", PUBLIC, ok=frozenset({200})),
    Row(
        "POST",
        "/login",
        PUBLIC,
        ok=frozenset({401}),
        data={"email": "nobody@example.com", "password": "not the password"},
    ),
    Row("POST", "/logout", ANY_USER, ok=frozenset({303})),
]


def _collect_rows() -> list[Row]:
    rows = list(ROWS)
    for path in sorted(Path(__file__).parent.glob("access_rows_*.py")):
        spec = importlib.util.spec_from_file_location(f"_matrix_{path.stem}", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rows.extend(module.ROWS)
    return rows


ALL_ROWS = _collect_rows()


def _walk(routes: list[Any], prefix: str = "") -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in routes:
        if isinstance(route, APIRoute):
            out |= {(method, prefix + route.path) for method in route.methods - {"HEAD"}}
        elif hasattr(route, "original_router"):
            # FastAPI >= 0.16x keeps an included router as one entry; walk into it.
            sub_prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            out |= _walk(route.original_router.routes, prefix + sub_prefix)
    return out


def _served_routes(app: FastAPI) -> set[tuple[str, str]]:
    return _walk(list(app.routes))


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


def _call(client: TestClient, row: Row, world: World, user: User | None) -> Any:
    values = dict(row.params(world, user)) if row.params else {}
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
    elif expected == "forbidden":
        assert resp.status_code == 403
    else:
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login?next=")
