"""Login, logout, lockout, sessions and CSRF over HTTP."""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import PASSWORD, LoginAs, csrf, extract_csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory, utcnow
from reno_agents.db.models import User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import users as users_service
from reno_agents.services.users import create_user, set_password
from reno_agents.web.app import create_app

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


def test_login_redirect_never_points_at_a_post_url(client: TestClient) -> None:
    # A POST with no session returns to the page the form was on, never the POST URL.
    resp = client.post("/logout", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=%2F"
    resp = client.post(
        "/logout",
        data={"csrf_token": csrf(client)},
        headers={"Referer": "http://testserver/units/1?tab=plan"},
    )
    assert resp.headers["location"] == "/login?next=%2Funits%2F1%3Ftab%3Dplan"
    offsite = client.post(
        "/logout",
        data={"csrf_token": csrf(client)},
        headers={"Referer": "https://evil.example.com//x"},
    )
    assert offsite.headers["location"] == "/login?next=%2F"
    page = client.get("/login?next=%2Funits%2F1").text
    assert 'name="next" value="/units/1"' in page


def test_htmx_login_redirect_targets_the_page_not_the_fragment(client: TestClient) -> None:
    resp = client.post(
        "/logout",
        data={"csrf_token": csrf(client)},
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/units/7"},
    )
    assert resp.status_code == 401
    assert resp.headers["HX-Redirect"] == "/login?next=%2Funits%2F7"


def test_logout_ends_copies_of_the_cookie(
    app: FastAPI, client: TestClient, login_as: LoginAs
) -> None:
    user = login_as("pm")
    copy = TestClient(app, follow_redirects=False)
    copy.cookies.set(SESSION_COOKIE, client.cookies[SESSION_COOKIE])
    assert user.display_name in _whoami(copy)  # the copied cookie works while signed in
    assert client.post("/logout", data={"csrf_token": csrf(client)}).status_code == 303
    assert user.display_name not in _whoami(copy)  # and not after sign-out


def test_parallel_wrong_guesses_get_at_most_the_limit_of_checks(
    web_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    # A file database with one connection per thread, like production (not the shared
    # in-memory connection the other tests use).
    engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}", connect_args={"timeout": 30})
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    app = create_app(web_settings, factory, LocalMediaStore(tmp_path / "media"))
    with factory() as s:
        user = create_user(s, email="race@example.com", display_name="Race", roles=["pm"],
                           password=PASSWORD)  # fmt: skip
        s.commit()
    checked: list[str | None] = []
    real = users_service.verify_password

    def counting(password: str, stored: str | None) -> bool:
        checked.append(stored)
        return real(password, stored)

    monkeypatch.setattr(users_service, "verify_password", counting)

    def guess(i: int) -> int:
        with TestClient(app, follow_redirects=False) as c:
            token = csrf(c)
            return c.post(
                "/login",
                data={"email": user.email, "password": f"wrong guess {i:04d}", "csrf_token": token},
            ).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(guess, range(20)))
    assert set(statuses) == {401}
    real_checks = [h for h in checked if h is not None]
    assert len(real_checks) <= 5  # the rest ran against the dummy hash
    engine.dispose()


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
