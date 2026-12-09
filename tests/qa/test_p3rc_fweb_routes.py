# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: every route x every role on a SQLite *file* database, opened as ``reno-web`` does.

Reuses the access-matrix rows of ``tests/web`` (so a new route without a row fails there), but on a
file database with the write-lock-up-front transactions. Adds what the in-memory matrix cannot see:
no route answers 5xx (a "database is locked" would), and a GET never writes (its transaction is
lazy: a write inside it would take the lock late and could fail with SQLITE_BUSY).
"""

import threading
from typing import Any

import pytest
from sqlalchemy import event
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    ROLES,
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
)

from reno_agents.db.models import Unit  # isort: skip


def _load_rows() -> list[Any]:
    from access_matrix import collect_rows  # helpers were imported by the support module

    return collect_rows()


ALL_ROWS = _load_rows()
from access_matrix import ANY_USER, PUBLIC, Row, World  # noqa: E402  # isort: skip
from assign_support import assign, put  # noqa: E402  # isort: skip

IDENTITIES = [*ROLES, None]


def _walk(routes: list[Any], prefix: str = "") -> set[tuple[str, str]]:
    from fastapi.routing import APIRoute

    out: set[tuple[str, str]] = set()
    for route in routes:
        if isinstance(route, APIRoute):
            out |= {(m, prefix + route.path) for m in route.methods - {"HEAD"}}
        elif hasattr(route, "original_router"):
            sub = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            out |= _walk(route.original_router.routes, prefix + sub)
    return out


def test_every_served_route_has_a_row_and_the_count_is_known(env: Env) -> None:
    served = _walk(list(env.app.routes))
    assert served == {r.key for r in ALL_ROWS}
    print("served routes (method, path):", len(served))


def _expected(row: Row, role: str | None) -> str:
    if row.allowed == PUBLIC:
        return "ok"
    if role is None:
        return "login"
    return "ok" if row.allowed == ANY_USER or role in row.allowed else "forbidden"


@pytest.mark.parametrize("role", IDENTITIES, ids=[*ROLES, "anonymous"])
@pytest.mark.parametrize("row", ALL_ROWS, ids=[f"{r.method} {r.path}" for r in ALL_ROWS])
def test_route_by_role_on_a_file_database(env: Env, row: Row, role: str | None) -> None:
    with env.factory() as s:
        unit = Unit(code="U-RC-1", label="RC unit")
        s.add(unit)
        s.commit()
        world = World(factory=env.factory, unit_id=unit.id)
    user = env.user(role) if role else None
    browser = env.browser(user)
    put(env.factory, world.unit_id, pm=None, inspector=None, qa=None)  # ``params`` names one
    values = dict(row.params(world, user)) if row.params else {}
    if user is not None:
        assign(env.factory, world.unit_id, user)  # after ``params``, which may reset the PM
    path = row.path.format(**values)

    writes: list[str] = []
    armed = threading.Event()

    @event.listens_for(env.engine, "before_cursor_execute")
    def spy(_c: Any, _cur: Any, statement: str, *_a: Any) -> None:
        if armed.is_set() and statement.lstrip().split(None, 1)[0].upper() in (
            "INSERT", "UPDATE", "DELETE", "REPLACE",
        ):  # fmt: skip
            writes.append(statement[:80])

    if row.method == "GET":
        armed.set()
        resp = browser.get(path)
        armed.clear()
    else:
        resp = browser.client.request(
            row.method, path, data={**row.data, "csrf_token": browser.token()}
        )

    assert env.bad == [], env.bad  # no 5xx, every response carries the security headers
    expected = _expected(row, role)
    if expected == "ok":
        assert resp.status_code in row.ok, resp.text[:300]
        if row.method == "GET":
            assert writes == [], f"a GET wrote to the database: {writes}"
    elif expected == "forbidden":
        assert resp.status_code == 403
    else:
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login?next=")


UNKNOWN = "no-such-id"


@pytest.mark.parametrize(
    "row", [r for r in ALL_ROWS if "{" in r.path], ids=lambda r: f"{r.method} {r.path}"
)
def test_unknown_ids_are_a_clean_404_never_a_500(env: Env, row: Row) -> None:
    """Every id-taking route, signed in as an allowed role, with ids that do not exist."""
    allowed = row.allowed
    role = sorted(allowed)[0] if isinstance(allowed, frozenset) else "admin"
    browser = env.browser(env.user(role))
    import re

    path = re.sub(r"\{[a-z_]+\}", UNKNOWN, row.path)
    if row.method == "GET":
        resp = browser.get(path)
    else:
        resp = browser.client.request(
            row.method, path, data={**row.data, "csrf_token": browser.token()}
        )
    assert env.bad == [], env.bad
    assert resp.status_code in (404, 415, 422), (resp.status_code, resp.text[:200])
    assert "Traceback" not in resp.text
    assert "sqlalchemy" not in resp.text.lower()


HOSTILE_QUERIES = [
    "?page=-1",
    "?page=abc",
    "?page=99999999999999999999",
    "?status=%00",
    "?status=bogus",
    "?limit=-5",
    "?limit=999999999",
    "?next=//evil.example",
    "?unit_id=%27%20OR%201=1--",
    "?q=" + "a" * 5000,
    "?sort=;drop",
    "?room=%FF%FE",
    "?a=1&a=2&a=3",
]
GET_ROWS = [r for r in ALL_ROWS if r.method == "GET" and r.path not in ("/login",)]


@pytest.mark.parametrize("row", GET_ROWS, ids=lambda r: r.path)
def test_every_get_survives_hostile_query_strings(env: Env, row: Row) -> None:
    allowed = row.allowed
    role = sorted(allowed)[0] if isinstance(allowed, frozenset) else "admin"
    with env.factory() as s:
        unit = Unit(code="U-Q-1", label="Q unit")
        s.add(unit)
        s.commit()
        world = World(factory=env.factory, unit_id=unit.id)
    user = env.user(role)
    browser = env.browser(user)
    put(env.factory, world.unit_id, pm=None, inspector=None, qa=None)  # ``params`` names one
    values = dict(row.params(world, user)) if row.params else {}
    if user is not None:
        assign(env.factory, world.unit_id, user)  # after ``params``, which may reset the PM
    path = row.path.format(**values)
    for query in HOSTILE_QUERIES:
        resp = browser.get(path + query)
        assert resp.status_code < 500, (path + query[:40], resp.status_code)
        assert "Traceback" not in resp.text
        if resp.status_code in (301, 302, 303, 307, 308):
            assert not resp.headers["location"].startswith(("//", "http"))
    assert env.bad == []
