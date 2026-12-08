"""P3QA-FWEB shared helpers: an app on in-memory SQLite, users, login and CSRF, for tests/qa.

``tests/web/conftest.py`` fixtures aren't visible from ``tests/qa``, so the web QA tests in this
folder build their own here. Other ``test_p3qa_fweb_*`` modules import this one by name (pytest
puts ``tests/qa`` on ``sys.path``). It holds no tests of its own.
"""

import re
import sys
from collections.abc import Callable, Iterator
from itertools import count
from pathlib import Path
from typing import Any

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
from reno_agents.web.security import SECURITY_HEADERS

sys.path.append(str(Path(__file__).resolve().parents[1] / "web"))

from assign_support import assign_free, put  # noqa: E402, F401  (``put`` re-exported)

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
PASSWORD = "qa-only password 123"  # test-only, 20 characters
ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "leasing", "admin")
_CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')


def extract_csrf(html: str) -> str:
    match = _CSRF_META.search(html)
    assert match, "page has no csrf-token meta tag"
    return match.group(1)


def csrf(client: TestClient) -> str:
    resp = client.get("/login")
    assert resp.status_code == 200
    return extract_csrf(resp.text)


def assert_security_headers(resp: Any) -> None:
    for name, value in SECURITY_HEADERS.items():
        assert resp.headers.get(name) == value, (name, resp.request.url, resp.status_code)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "media_root": tmp_path / "media",
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "secret_key": "qa-secret-key-for-signing-cookies-only-000",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture(autouse=True)
def qa_fast_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture
def qa_settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def qa_factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def qa_app(qa_settings: Settings, qa_factory: sessionmaker[Session]) -> FastAPI:
    return create_app(qa_settings, qa_factory, LocalMediaStore(qa_settings.media_root))


@pytest.fixture
def qa_client(qa_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(qa_app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def qa_make_user(qa_factory: sessionmaker[Session]) -> Callable[..., User]:
    seq = count(1)

    def make(*roles: str, email: str | None = None, password: str | None = PASSWORD) -> User:
        address = email or f"qa{next(seq)}-{'-'.join(roles) or 'none'}@example.com"
        with qa_factory() as s:
            user = create_user(
                s,
                email=address,
                display_name=address.split("@")[0],
                roles=list(roles),
                password=password,
            )
            s.commit()
        assign_free(qa_factory, user)  # on the units that exist now (their empty slots)
        return user

    return make


def login(client: TestClient, email: str, password: str = PASSWORD, next_url: str = "") -> Any:
    data = {"email": email, "password": password, "csrf_token": csrf(client)}
    if next_url:
        data["next"] = next_url
    return client.post("/login", data=data)


def post(client: TestClient, path: str, data: dict[str, Any] | None = None, **kw: Any) -> Any:
    """POST a urlencoded form with the session's CSRF token."""
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)}, **kw)
