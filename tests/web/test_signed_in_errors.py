"""Error handling for signed-in users, commit timing, and request limits (Task 2 review fixes)."""

import errno
from collections.abc import Iterator

import pytest
from conftest import LoginAs, csrf
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from reno_agents.db.models import User
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.web.deps import DB, current_user, db, require_roles

CSP_START = "default-src 'self'"


def _router() -> APIRouter:
    router = APIRouter()

    @router.get("/_t/admin-only")
    def admin_only(_u: User = Depends(require_roles("admin"))) -> dict[str, bool]:
        return {"ok": True}

    @router.get("/_t/raise/{kind}")
    def raise_kind(kind: str, _u: User = Depends(current_user), s: Session = DB) -> None:
        s.add(User(email="side-effect@example.com", display_name="x", roles=[]))
        s.flush()
        errors: dict[str, Exception] = {
            "perm": PermissionError("only the unit's PM may do that"),
            "lookup": LookupError("no such unit"),
            "guard": GuardFailed(["rooms missing after media: Kitchen"]),
            "value": ValueError("amount must be positive"),
            "boom": RuntimeError("unexpected"),
            "keyerror": KeyError("missing-key"),
            "oserror": PermissionError(errno.EACCES, "Permission denied", "/srv/media/x"),
            "unicode": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        }
        raise errors[kind]

    @router.post("/_t/duplicate")
    def duplicate(u: User = Depends(current_user), s: Session = DB) -> dict[str, str]:
        # Passes the handler; fails only at commit (unique email). Must not report success.
        s.add(User(email=u.email, display_name="dup", roles=[]))
        return {"result": "handler-returned-ok"}

    @router.post("/_t/not-null")
    def not_null(_u: User = Depends(current_user), s: Session = DB) -> dict[str, str]:
        s.add(User(email=None, display_name="x", roles=[]))  # type: ignore[arg-type]
        return {"result": "handler-returned-ok"}

    @router.post("/_t/big", dependencies=[])
    def big() -> dict[str, bool]:
        return {"ok": True}

    return router


@pytest.fixture
def app_with_routes(app: FastAPI) -> FastAPI:
    from reno_agents.web.security import csrf_protect

    app.include_router(_router(), dependencies=[Depends(csrf_protect)])
    big = APIRouter(max_body_size=8 * 1024 * 1024)

    @big.post("/_t/upload")
    def upload() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(big, dependencies=[Depends(csrf_protect)])
    return app


@pytest.fixture
def c(app_with_routes: FastAPI) -> Iterator[TestClient]:
    with TestClient(app_with_routes, follow_redirects=False, raise_server_exceptions=False) as cl:
        yield cl


def _headers_ok(resp: object) -> None:
    headers = resp.headers  # type: ignore[attr-defined]
    assert headers["content-security-policy"].startswith(CSP_START)
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "same-origin"


def test_role_failure_for_signed_in_user_is_a_403_page(c: TestClient, login_as: LoginAs) -> None:
    user = login_as("pm", on=c)
    resp = c.get("/_t/admin-only")
    assert resp.status_code == 403
    assert user.display_name in resp.text  # the header still shows who is signed in
    _headers_ok(resp)
    htmx = c.get("/_t/admin-only", headers={"HX-Request": "true"})
    assert htmx.status_code == 403 and "<html" not in htmx.text.lower()


@pytest.mark.parametrize(
    ("kind", "status", "shown"),
    [
        ("perm", 403, None),
        ("lookup", 404, None),
        ("guard", 409, "rooms missing after media: Kitchen"),
        ("value", 422, "amount must be positive"),
        ("boom", 500, None),
        ("keyerror", 500, None),  # a bug, not a "not found"
        ("oserror", 500, None),  # a file-system error, not a role rule
        ("unicode", 500, None),  # its text can quote input
    ],
)
def test_signed_in_errors_render_pages_with_headers(
    c: TestClient, login_as: LoginAs, kind: str, status: int, shown: str | None
) -> None:
    user = login_as("pm", on=c)
    resp = c.get(f"/_t/raise/{kind}")
    assert resp.status_code == status
    assert user.display_name in resp.text
    _headers_ok(resp)
    if shown:
        assert shown in resp.text
    for leak in ("only the unit's PM", "no such unit", "missing-key", "/srv/media", "\\xff"):
        assert leak not in resp.text


def test_error_rolls_back_the_request(c: TestClient, login_as: LoginAs, app: FastAPI) -> None:
    login_as("pm", on=c)
    assert c.get("/_t/raise/value").status_code == 422
    with app.state.factory() as s:
        assert s.query(User).filter_by(email="side-effect@example.com").count() == 0


def test_commit_failure_is_reported_not_swallowed(c: TestClient, login_as: LoginAs) -> None:
    login_as("pm", on=c)
    resp = c.post("/_t/duplicate", data={"csrf_token": csrf(c)})
    assert resp.status_code == 409
    assert "handler-returned-ok" not in resp.text
    _headers_ok(resp)


def test_every_route_uses_the_function_scoped_session(app: FastAPI) -> None:
    """``Depends(db)`` would commit after the response is sent; routes must use ``DB``."""

    def walk(dependant: object, where: str) -> list[str]:
        bad = []
        for sub in getattr(dependant, "dependencies", []):
            if sub.call is db and sub.scope != "function":
                bad.append(where)
            bad += walk(sub, where)
        return bad

    def routes(items: list[object]) -> Iterator[APIRoute]:
        for r in items:
            if isinstance(r, APIRoute):
                yield r
            elif hasattr(r, "original_router"):
                yield from routes(r.original_router.routes)

    offenders = [b for r in routes(list(app.routes)) for b in walk(r.dependant, r.path)]
    assert offenders == []


def test_default_body_cap_refuses_large_posts(c: TestClient) -> None:
    token = csrf(c)
    resp = c.post("/login", data={"csrf_token": token, "email": "a", "password": "x" * 2_000_000})
    assert resp.status_code == 413
    _headers_ok(resp)


def test_router_can_raise_its_body_cap(c: TestClient) -> None:
    token = csrf(c)
    payload = {"f": ("a.bin", b"x" * (3 * 1024 * 1024))}
    resp = c.post("/_t/upload", files=payload, headers={"X-CSRF-Token": token})
    assert resp.status_code == 200


def test_multipart_csrf_comes_from_header_or_query_never_the_body(c: TestClient) -> None:
    token = csrf(c)
    files = {"f": ("a.bin", b"data")}
    assert c.post("/_t/upload", files=files, data={"csrf_token": token}).status_code == 403
    assert c.post(f"/_t/upload?csrf_token={token}", files=files).status_code == 200
    assert c.post("/_t/upload", files=files, headers={"X-CSRF-Token": token}).status_code == 200


def test_csrf_failure_says_to_reload(c: TestClient, login_as: LoginAs) -> None:
    login_as("pm", on=c)
    resp = c.post("/logout", data={"csrf_token": "stale"})
    assert resp.status_code == 403
    assert "This form has expired" in resp.text


def test_post_without_session_is_refused_before_reading_the_body(c: TestClient) -> None:
    # No session cookie yet: there is no token to match, so the body is never parsed.
    resp = c.post("/_t/upload?csrf_token=anything", files={"f": ("a.bin", b"x")})
    assert resp.status_code == 403


def test_head_on_health_and_login(c: TestClient) -> None:
    assert c.head("/healthz").status_code == 200
    assert c.head("/login").status_code == 200


def test_non_unique_integrity_error_is_a_500_not_a_409(c: TestClient, login_as: LoginAs) -> None:
    login_as("pm", on=c)
    resp = c.post("/_t/not-null", data={"csrf_token": csrf(c)})
    assert resp.status_code == 500
    assert "Error id" in resp.text


def test_switching_account_ends_the_previous_users_sessions(
    app: FastAPI, c: TestClient, login_as: LoginAs, make_user: object
) -> None:
    from conftest import SESSION_COOKIE_NAME, login

    first = login_as("pm", on=c)
    copy = TestClient(app, follow_redirects=False)
    copy.cookies.set(SESSION_COOKIE_NAME, c.cookies[SESSION_COOKIE_NAME])
    second = make_user("pm")  # type: ignore[operator]
    assert login(c, second.email) == 303
    assert first.display_name not in copy.get("/login").text
