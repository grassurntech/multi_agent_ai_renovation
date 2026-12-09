# ruff: noqa: E501
"""P3RC-FWEB shared helpers: the web app on a SQLite *file* database opened the way ``reno-web`` does
it (``make_engine`` + ``make_session_factory``), signed-in browsers, uploads, and real-thread
races. It holds no tests of its own; other ``test_p3rc_fweb_*`` modules import it by name.
"""

import contextlib
import importlib
import io
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from reno_agents import passwords
from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app
from reno_agents.web.security import SECURITY_HEADERS

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
PASSWORD = "p3rc-only password 123"  # test-only
ROLES = ("field_inspector", "pm", "asset_manager", "qa_reviewer", "leasing", "admin")
TODAY = date(2026, 12, 1)
BOUNDARY = "p3rc-fweb-boundary"
_CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]+)"')

# tests/web holds the access-matrix rows and the seed helpers (not on sys.path from tests/qa).
WEB_TESTS = str(REPO / "tests" / "web")
if WEB_TESTS not in sys.path:
    sys.path.append(WEB_TESTS)


def _import_web_helpers() -> None:
    """Import the tests/web helpers (they do ``from conftest import csrf``, which means
    ``tests/web/conftest.py``, not ``tests/conftest.py``): swap it in only while they import."""
    import importlib.util

    saved = sys.modules.get("conftest")
    spec = importlib.util.spec_from_file_location("conftest", f"{WEB_TESTS}/conftest.py")
    assert spec and spec.loader
    web_conftest = importlib.util.module_from_spec(spec)
    sys.modules["conftest"] = web_conftest
    try:
        spec.loader.exec_module(web_conftest)
        for name in (
            "access_matrix",
            "plan_support",
            "tracking_support",
            "qa_support",
            "seed_units",
        ):
            importlib.import_module(name)
    finally:
        if saved is not None:
            sys.modules["conftest"] = saved


_import_web_helpers()

from assign_support import assign_free  # noqa: E402


def jpeg(seed: int = 0, size: tuple[int, int] = (64, 48)) -> bytes:
    """A small valid JPEG; each ``seed`` gives different bytes."""
    img = Image.new("RGB", size, (seed % 256, (seed * 7) % 256, (seed * 13) % 256))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def multipart(phase: str | None, files: list[tuple[str, str, bytes]]) -> bytes:
    """``phase`` then, per file, its room field and the file part (room applies to what follows)."""
    out: list[bytes] = []
    if phase is not None:
        out.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="phase"\r\n\r\n{phase}\r\n'.encode()
        )
    for room, name, data in files:
        out.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="room"\r\n\r\n{room}\r\n'.encode()
        )
        out.append(
            (
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; '
                f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            + data
            + b"\r\n"
        )
    out.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(out)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": f"sqlite:///{tmp_path / 'p3rc.sqlite3'}",
        "media_root": tmp_path / "media",
        "inventory_csv": SAMPLE / "inventory.csv",
        "labor_csv": SAMPLE / "labor_rates.csv",
        "tier_rules_path": REPO / "config" / "tier_rules.toml",
        "secret_key": "p3rc-secret-key-for-signing-cookies-only-000",
    }
    values.update(overrides)
    return Settings(**values)


class Browser:
    """One signed-in person: a TestClient that records any 5xx and every missing security header."""

    def __init__(self, app: FastAPI, bad: list[str]) -> None:
        self.client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
        self.client.__enter__()
        self.bad = bad

        def check(resp: Any) -> None:
            where = f"{resp.request.method} {resp.request.url.path} -> {resp.status_code}"
            if resp.status_code >= 500:
                bad.append(where)
            for name, value in SECURITY_HEADERS.items():
                if resp.headers.get(name) != value:
                    bad.append(f"{where} header {name}")

        self.client.event_hooks = {"request": [], "response": [check]}

    def close(self) -> None:
        self.client.__exit__(None, None, None)

    def token(self) -> str:
        resp = self.client.get("/login")
        match = _CSRF_META.search(resp.text)
        assert match, resp.text[:200]
        return match.group(1)

    def login(self, email: str, password: str = PASSWORD) -> Any:
        return self.client.post(
            "/login", data={"email": email, "password": password, "csrf_token": self.token()}
        )

    def get(self, path: str, **kw: Any) -> Any:
        return self.client.get(path, **kw)

    def post(
        self,
        path: str,
        data: dict[str, Any] | list[tuple[str, str]] | None = None,
        *,
        headers: dict[str, str] | None = None,
        token: str | None = None,
    ) -> Any:
        token = token or self.token()
        if isinstance(data, list):
            body = "&".join(f"{k}={quote_plus(v)}" for k, v in [*data, ("csrf_token", token)])
            return self.client.post(
                path,
                content=body,
                headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})},
            )
        return self.client.post(
            path, data={**(data or {}), "csrf_token": token}, headers=headers or {}
        )

    def upload(
        self,
        unit_id: str,
        phase: str | None,
        files: list[tuple[str, str, bytes]],
        *,
        htmx: bool = False,
        token: str | None = None,
    ) -> Any:
        headers = {
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
            "X-CSRF-Token": token or self.token(),
        }
        if htmx:
            headers["HX-Request"] = "true"
        return self.client.post(
            f"/units/{unit_id}/media", content=multipart(phase, files), headers=headers
        )


@dataclass
class Env:
    settings: Settings
    engine: Engine
    factory: sessionmaker[Session]
    app: FastAPI
    bad: list[str] = field(default_factory=list)
    browsers: list[Browser] = field(default_factory=list)
    people: list[User] = field(default_factory=list)
    _seq: int = 0

    def user(self, *roles: str, email: str | None = None, password: str | None = PASSWORD) -> User:
        self._seq += 1
        address = email or f"u{self._seq}-{'-'.join(roles) or 'none'}@example.com"
        with self.factory() as s:
            user = create_user(
                s,
                email=address,
                display_name=address.split("@")[0],
                roles=list(roles),
                password=password,
            )
            s.commit()
            return user

    def browser(self, user: User | str | None = None) -> Browser:
        b = Browser(self.app, self.bad)
        self.browsers.append(b)
        if user is not None:
            email = user if isinstance(user, str) else user.email
            resp = b.login(email)
            assert resp.status_code == 303, resp.text[:300]
        if isinstance(user, User):  # on the units that exist now (their empty slots)
            self.people.append(user)
            assign_free(self.factory, user)
        return b

    def seat(self) -> None:
        """Put everyone who has signed in on any unit made since (their empty slots)."""
        for person in self.people:
            assign_free(self.factory, person)

    def signed_in(self, *roles: str) -> tuple[Browser, User]:
        user = self.user(*roles)
        return self.browser(user), user


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("plan", "approvals", "pos", "tracking", "changes"):
        monkeypatch.setattr(f"reno_agents.web.routes.{module}.local_today", lambda _s: TODAY)


@pytest.fixture
def env_factory(tmp_path: Path) -> Iterator[Callable[..., Env]]:
    made: list[Env] = []

    def build(**overrides: Any) -> Env:
        settings = make_settings(tmp_path, **overrides)
        engine = make_engine(settings.database_url)  # as reno-web does
        Base.metadata.create_all(engine)
        factory = make_session_factory(engine)
        app = create_app(settings, factory, LocalMediaStore(settings.media_root))
        env = Env(settings, engine, factory, app)
        made.append(env)
        return env

    yield build
    for env in made:
        for b in env.browsers:
            with contextlib.suppress(Exception):
                b.close()
        env.engine.dispose()


@pytest.fixture
def env(env_factory: Callable[..., Env]) -> Env:
    return env_factory()


# --- threads ---------------------------------------------------------------------------------------


def together(
    monkeypatch: pytest.MonkeyPatch, module: str, name: str, parties: int = 2, timeout: float = 2
) -> threading.Barrier:
    """Wrap ``module.name`` so each call waits until ``parties`` calls have arrived."""
    target = importlib.import_module(module)
    real: Callable[..., Any] = getattr(target, name)
    barrier = threading.Barrier(parties, timeout=timeout)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()  # a request refused before this point just goes on
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapped)
    return barrier


def race(calls: list[Callable[[], Any]], timeout: float = 60) -> list[Any]:
    """Run ``calls`` on threads released together; exceptions are returned, not raised."""
    results: list[Any] = [None] * len(calls)
    go = threading.Barrier(len(calls))

    def run(i: int) -> None:
        try:
            go.wait()
            results[i] = calls[i]()
        except BaseException as exc:  # noqa: BLE001 - reported to the assertion
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout)
    assert not any(t.is_alive() for t in threads), "a request hung"
    return results


def statuses(results: list[Any]) -> list[int]:
    for r in results:
        if isinstance(r, BaseException):
            raise r
    return sorted(r.status_code for r in results)


def timed(fn: Callable[[], Any]) -> tuple[Any, float]:
    start = time.monotonic()
    out = fn()
    return out, time.monotonic() - start
