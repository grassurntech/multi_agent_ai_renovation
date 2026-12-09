"""Shared set-up for the Phase 3 adversarial QA tests on hostile content and uploads (P3QA-AINJ).

``tests/web/conftest.py`` fixtures are not visible from ``tests/qa``, so the few this suite needs
are rebuilt here: an app on the in-memory database from ``tests/conftest.py``, a client, users
and sign-in. ``tests/web`` is put on ``sys.path`` so its plain helper modules (multipart bodies,
seeders) can be reused. Nothing here calls a real model.
"""

import re
import sys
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
from reno_agents.db.models import Unit, User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import reference_admin
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

REPO = Path(__file__).resolve().parents[2]
WEB_TESTS = REPO / "tests" / "web"
if str(WEB_TESTS) not in sys.path:
    sys.path.insert(0, str(WEB_TESTS))

from assign_support import assign, assign_free  # noqa: E402, F401  (re-exported)

SAMPLE = REPO / "data" / "sample"
PASSWORD = "correct horse battery"  # test-only
CANARY = "CANARY-7f3a"
XSS = f'"><script>alert("{CANARY}")</script><img src=x onerror=alert(1)>'
_CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')


def csrf_of(client: TestClient) -> str:
    resp = client.get("/login")
    match = _CSRF_META.search(resp.text)
    assert match, "no csrf-token meta tag"
    return match.group(1)


def assert_no_raw_markup(html: str) -> None:
    """The hostile payload never appears as live markup (only escaped)."""
    assert f'<script>alert("{CANARY}")' not in html
    assert "<img src=x onerror" not in html
    assert '"><script' not in html


@pytest.fixture(autouse=True)
def _fast_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture(autouse=True)
def _fresh_reference_cache() -> Iterator[None]:
    reference_admin.clear_cache()
    yield
    reference_admin.clear_cache()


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
def store(web_settings: Settings) -> LocalMediaStore:
    return LocalMediaStore(web_settings.media_root)


@pytest.fixture
def app(web_settings: Settings, factory: sessionmaker[Session], store: LocalMediaStore) -> FastAPI:
    return create_app(web_settings, factory, store)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def make_user(factory: sessionmaker[Session]) -> Callable[..., User]:
    seq = count(1)

    def make(*roles: str, display_name: str | None = None) -> User:
        address = f"p3qa-ainj-{next(seq)}@example.com"
        with factory() as s:
            user = create_user(
                s,
                email=address,
                display_name=display_name or address.split("@")[0],
                roles=list(roles),
                password=PASSWORD,
            )
            s.commit()
            return user

    return make


@pytest.fixture
def login_as(
    client: TestClient, make_user: Callable[..., User], factory: sessionmaker[Session]
) -> Callable[..., User]:
    """Whoever signs in is also put on the units that exist then (their empty slots)."""

    def do(*roles: str, display_name: str | None = None) -> User:
        user = make_user(*roles, display_name=display_name)
        data = {"email": user.email, "password": PASSWORD, "csrf_token": csrf_of(client)}
        assert client.post("/login", data=data).status_code == 303
        assign_free(factory, user)
        return user

    return do


@pytest.fixture
def unit_id(factory: sessionmaker[Session]) -> str:
    with factory() as s:
        unit = Unit(code="U-AINJ-1", label="Hostile content unit")
        s.add(unit)
        s.commit()
        return unit.id
