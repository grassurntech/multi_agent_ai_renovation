"""Login, logout, lockout, sessions and CSRF over HTTP."""

from collections.abc import Callable
from datetime import timedelta

import pytest
from conftest import PASSWORD, LoginAs, csrf, extract_csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reno_agents.db.base import utcnow
from reno_agents.db.models import User
from reno_agents.services import users as users_service
from reno_agents.services.users import set_password

SESSION_COOKIE = "reno_session"


def _signed_in(client: TestClient) -> bool:
    """True when ``POST /logout`` is accepted for the session (anonymous gets a login redirect)."""
    resp = client.post("/logout", data={"csrf_token": csrf(client)})
    return resp.status_code == 303 and resp.headers["location"] == "/login"


def _whoami(client: TestClient) -> str:
    return client.get("/login").text


def test_login_page_renders_form(client: TestClient) -> None:
    resp = client.get("/login")
    assert resp.status_code == 200
    html = resp.text
    for needle in ['name="email"', 'name="password"', 'name="csrf_token"', "GRASSURN TECH"]:
        assert needle in html
    assert '<label for="email"' in html and '<label for="password"' in html


def test_login_logout_roundtrip(client: TestClient, make_user: Callable[..., User]) -> None:
    user = make_user("pm")
    assert login(client, user.email) == 303
    assert user.display_name in _whoami(client)  # signed-in pages show who is signed in

    resp = client.post("/logout", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303 and resp.headers["location"] == "/login"
    assert user.display_name not in _whoami(client)
    # Signed out: a page that needs a user sends the browser to the login form.
    resp = client.post("/logout", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login?next=")


def test_login_email_is_case_insensitive(
    client: TestClient, make_user: Callable[..., User]
) -> None:
    user = make_user("pm", email="Mixed.Case@Example.com")
    assert login(client, "  MIXED.case@example.COM ") == 303
    assert user.display_name in _whoami(client)


def test_wrong_password_shows_generic_error(
    client: TestClient, make_user: Callable[..., User]
) -> None:
    user = make_user("pm")
    resp = client.post(
        "/login",
        data={"email": user.email, "password": "wrong password!", "csrf_token": csrf(client)},
    )
    assert resp.status_code == 401
    assert "Email or password is wrong" in resp.text
    unknown = client.post(
        "/login",
        data={"email": "nobody@example.com", "password": "x" * 12, "csrf_token": csrf(client)},
    )
    assert unknown.status_code == 401
    assert "Email or password is wrong" in unknown.text


def test_wrong_password_and_unknown_user_take_similar_paths(
    app: FastAPI,
    client: TestClient,
    make_user: Callable[..., User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = make_user("pm")
    deactivated = make_user("pm", password=PASSWORD)
    calls: list[str | None] = []
    real = users_service.verify_password

    def counting(password: str, stored: str | None) -> bool:
        calls.append(stored)
        return real(password, stored)

    monkeypatch.setattr(users_service, "verify_password", counting)
    with app.state.factory() as s:
        row = s.get(User, deactivated.id)
        assert row is not None
        row.active = False
        s.commit()

    for email in (user.email, "nobody@example.com", deactivated.email):
        calls.clear()
        resp = client.post(
            "/login",
            data={"email": email, "password": "wrong password!", "csrf_token": csrf(client)},
        )
        assert resp.status_code == 401
        assert len(calls) == 1, email  # one scrypt verify on every path
        if email != user.email:
            # The unknown and inactive users are checked against a dummy hash, not skipped.
            assert calls == [None], email


def test_lockout_after_five_failures_then_expires(
    client: TestClient, make_user: Callable[..., User], monkeypatch: pytest.MonkeyPatch
) -> None:
    user = make_user("pm")
    for _ in range(5):
        resp = client.post(
            "/login",
            data={"email": user.email, "password": "wrong password!", "csrf_token": csrf(client)},
        )
        assert resp.status_code == 401
    # Locked: even the right password is refused, with the same generic message.
    resp = client.post(
        "/login", data={"email": user.email, "password": PASSWORD, "csrf_token": csrf(client)}
    )
    assert resp.status_code == 401 and "Email or password is wrong" in resp.text

    # Fifteen minutes later the account opens again.
    later = utcnow() + timedelta(seconds=901)
    monkeypatch.setattr("reno_agents.web.routes.auth.utcnow", lambda: later)
    assert login(client, user.email) == 303


def test_session_rebuilt_on_login(client: TestClient, make_user: Callable[..., User]) -> None:
    user = make_user("pm")
    before_token = csrf(client)
    before_cookie = client.cookies.get(SESSION_COOKIE)
    assert before_cookie

    assert login(client, user.email) == 303
    after_cookie = client.cookies.get(SESSION_COOKIE)
    assert after_cookie and after_cookie != before_cookie
    assert csrf(client) != before_token  # a fresh CSRF token after login

    # Replaying the pre-login cookie gives an anonymous session, not the signed-in one.
    replay = TestClient(client.app, follow_redirects=False)
    replay.cookies.set(SESSION_COOKIE, before_cookie)
    assert user.display_name not in _whoami(replay)
    resp = replay.post("/logout", data={"csrf_token": before_token})
    assert resp.headers["location"].startswith("/login?next=")


def test_password_change_ends_other_sessions(
    app: FastAPI, client: TestClient, make_user: Callable[..., User]
) -> None:
    user = make_user("pm")
    phone = TestClient(app, follow_redirects=False)
    assert login(client, user.email) == 303
    assert login(phone, user.email) == 303

    with app.state.factory() as s:
        set_password(s, user.id, "a brand new passphrase")
        s.commit()

    for c in (client, phone):
        assert user.display_name not in _whoami(c)
        assert not _signed_in(c)
    assert login(client, user.email, "a brand new passphrase") == 303


def test_deactivated_user_is_signed_out(
    app: FastAPI, client: TestClient, login_as: LoginAs
) -> None:
    user = login_as("pm")
    with app.state.factory() as s:
        row = s.get(User, user.id)
        assert row is not None
        row.active = False
        s.commit()
    assert not _signed_in(client)


@pytest.mark.parametrize(
    "token",
    [None, "", "not-the-token"],
)
def test_post_without_csrf_is_403(client: TestClient, login_as: LoginAs, token: str | None) -> None:
    login_as("pm")
    data = {} if token is None else {"csrf_token": token}
    resp = client.post("/logout", data=data)
    assert resp.status_code == 403
    assert _signed_in(client)  # nothing happened


def test_login_post_without_csrf_is_403(client: TestClient, make_user: Callable[..., User]) -> None:
    user = make_user("pm")
    resp = client.post("/login", data={"email": user.email, "password": PASSWORD})
    assert resp.status_code == 403
    assert user.display_name not in _whoami(client)


def test_csrf_header_accepted(client: TestClient, login_as: LoginAs) -> None:
    login_as("pm")
    resp = client.post("/logout", headers={"X-CSRF-Token": csrf(client)})
    assert resp.status_code == 303 and resp.headers["location"] == "/login"


def test_csrf_token_from_another_session_refused(
    app: FastAPI, client: TestClient, login_as: LoginAs
) -> None:
    login_as("pm")
    other = TestClient(app, follow_redirects=False)
    resp = client.post("/logout", data={"csrf_token": csrf(other)})
    assert resp.status_code == 403


@pytest.mark.parametrize(
    "next_url",
    [
        "https://evil.example.com",
        "//evil.example.com/path",
        "/\\evil.example.com",
        "\\\\evil.example.com",
        "javascript:alert(1)",
        "http:/evil.example.com",
        "/ok\r\nSet-Cookie: x=1",
        " /units",
    ],
)
def test_next_param_rejects_offsite_redirect(
    client: TestClient, make_user: Callable[..., User], next_url: str
) -> None:
    user = make_user("pm")
    data = {"email": user.email, "password": PASSWORD, "csrf_token": csrf(client), "next": next_url}
    resp = client.post("/login", data=data)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def test_next_param_keeps_local_path(client: TestClient, make_user: Callable[..., User]) -> None:
    user = make_user("pm")
    data = {
        "email": user.email,
        "password": PASSWORD,
        "csrf_token": csrf(client),
        "next": "/units/abc?tab=plan",
    }
    resp = client.post("/login", data=data)
    assert resp.headers["location"] == "/units/abc?tab=plan"


def test_login_redirect_carries_next(client: TestClient) -> None:
    resp = client.post("/logout", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=%2Flogout"
    page = client.get("/login?next=%2Funits%2F1").text
    assert 'name="next" value="/units/1"' in page


def test_htmx_request_without_session_is_401(client: TestClient) -> None:
    resp = client.post("/logout", data={"csrf_token": csrf(client)}, headers={"HX-Request": "true"})
    assert resp.status_code == 401
    assert resp.headers.get("HX-Redirect", "").startswith("/login")


def test_login_page_csrf_is_stable_within_a_session(client: TestClient) -> None:
    first = extract_csrf(client.get("/login").text)
    assert extract_csrf(client.get("/login").text) == first


def test_overlong_password_refused_without_hashing(
    client: TestClient, make_user: Callable[..., User]
) -> None:
    user = make_user("pm")
    resp = client.post(
        "/login",
        data={"email": user.email, "password": "x" * 10_000, "csrf_token": csrf(client)},
    )
    assert resp.status_code in (401, 422)
    assert user.display_name not in _whoami(client)
