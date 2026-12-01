"""Web test fixtures: an app on an in-memory database, a client, users, login and CSRF helpers.

Screen tasks reuse these. ``login_as(client, "pm")`` creates a user holding the roles, signs in
through ``POST /login`` and returns the user; ``csrf(client)`` returns the session's CSRF token
(read from the ``csrf-token`` meta tag that ``base.html`` renders on every page).
"""

import re
from collections.abc import Callable, Iterator
from itertools import count
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.base import make_session_factory
from reno_agents.db.models import User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
SESSION_COOKIE_NAME = "reno_session"
PASSWORD = "correct horse battery"  # 21 characters; test-only
ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "leasing", "admin")
_CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')

LoginAs = Callable[..., User]


def extract_csrf(html: str) -> str:
    """The CSRF token from a page rendered with ``base.html``."""
    match = _CSRF_META.search(html)
    assert match, "page has no csrf-token meta tag"
    return match.group(1)


def csrf(client: TestClient) -> str:
    """The current session's CSRF token (``GET /login`` renders it, signed in or not)."""
    resp = client.get("/login")
    assert resp.status_code == 200
    return extract_csrf(resp.text)


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cheap scrypt cost for web tests; the stored hash records its own cost, so verify agrees.

    ``tests/services/test_users.py`` checks the real production parameters.
    """
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture
def web_settings(tmp_path: Path) -> Settings:
    return Settings(
        media_root=tmp_path / "media",
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
        secret_key="test-secret-key-for-signing-cookies-only",  # type: ignore[arg-type]
    )


@pytest.fixture
def factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def app(web_settings: Settings, factory: sessionmaker[Session]) -> FastAPI:
    return create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def make_user(factory: sessionmaker[Session]) -> Callable[..., User]:
    seq = count(1)

    def make(*roles: str, email: str | None = None, password: str | None = PASSWORD) -> User:
        address = email or f"user{next(seq)}-{'-'.join(roles) or 'none'}@example.com"
        with factory() as s:
            user = create_user(
                s, email=address, display_name=address.split("@")[0], roles=list(roles),
                password=password,
            )  # fmt: skip
            s.commit()
            return user

    return make


def login(client: TestClient, email: str, password: str = PASSWORD, next_url: str = "") -> int:
    data = {"email": email, "password": password, "csrf_token": csrf(client)}
    if next_url:
        data["next"] = next_url
    return client.post("/login", data=data).status_code


@pytest.fixture
def login_as(client: TestClient, make_user: Callable[..., User]) -> LoginAs:
    def do(*roles: str, on: TestClient | None = None) -> User:
        user = make_user(*roles)
        assert login(on or client, user.email) == 303
        return user

    return do
