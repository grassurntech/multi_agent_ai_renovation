"""Response headers, cookie flags and the health check."""

from pathlib import Path

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.media.store import LocalMediaStore
from reno_agents.web.app import create_app

CSP = (
    "default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self'; "
    "script-src 'self'; frame-ancestors 'none'"
)


def _assert_headers(resp_headers: dict[str, str] | object, where: str) -> None:
    headers = resp_headers  # httpx.Headers is case-insensitive
    assert headers["content-security-policy"] == CSP, where  # type: ignore[index]
    assert headers["x-content-type-options"] == "nosniff", where  # type: ignore[index]
    assert headers["referrer-policy"] == "same-origin", where  # type: ignore[index]


def test_security_headers_on_every_page(client: TestClient, login_as: LoginAs) -> None:
    anonymous = [
        client.get("/login"),
        client.get("/healthz"),
        client.get("/static/app.css"),
        client.get("/static/vendor/htmx.min.js"),
        client.get("/no-such-page"),
        client.post("/logout"),  # 403: no CSRF token
        client.post("/logout", data={"csrf_token": csrf(client)}),  # 303 to /login
    ]
    login_as("pm")
    signed_in = [
        client.get("/login"),
        client.post("/logout", data={"csrf_token": csrf(client)}),
    ]
    for resp in anonymous + signed_in:
        _assert_headers(resp.headers, f"{resp.request.method} {resp.request.url.path}")


def test_html_pages_are_not_cached(client: TestClient) -> None:
    assert client.get("/login").headers["cache-control"] == "no-store"
    assert "no-store" not in client.get("/static/app.css").headers.get("cache-control", "")


def test_healthz_has_no_details(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert "set-cookie" not in resp.headers


def test_api_docs_are_not_served(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def _set_cookie(client: TestClient) -> str:
    resp = client.get("/login")
    cookie = resp.headers.get("set-cookie", "")
    assert cookie.startswith("reno_session="), cookie
    return cookie.lower()


def test_cookie_flags_in_dev(client: TestClient) -> None:
    cookie = _set_cookie(client)
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert "secure" not in cookie


def test_cookie_flags_secure_in_prod(
    web_settings: Settings, factory: sessionmaker[Session], tmp_path: Path
) -> None:
    prod = web_settings.model_copy(update={"app_env": "prod"})
    app = create_app(prod, factory, LocalMediaStore(tmp_path / "media"))
    with TestClient(app, base_url="https://testserver") as client:
        cookie = _set_cookie(client)
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" in cookie


def test_session_cookie_lifetime_is_the_setting(
    web_settings: Settings, factory: sessionmaker[Session], tmp_path: Path
) -> None:
    short = web_settings.model_copy(update={"session_max_age_s": 600})
    app = create_app(short, factory, LocalMediaStore(tmp_path / "media"))
    with TestClient(app) as client:
        assert "max-age=600" in _set_cookie(client)


@pytest.mark.parametrize("path", ["/static/../config.py", "/static/%2e%2e/config.py"])
def test_static_files_cannot_escape_their_folder(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404
