"""A GET never holds SQLite's write lock; any other request owns it from its first read (H1)."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Unit
from reno_agents.media.store import LocalMediaStore
from reno_agents.web.app import create_app
from reno_agents.web.deps import DbSession


@pytest.fixture
def probe_client(web_settings: Settings, tmp_path: Path) -> Iterator[tuple[TestClient, dict]]:
    url = f"sqlite:///{tmp_path / 'req.sqlite3'}"
    eng = make_engine(url)
    other = make_engine(url, connect_args={"timeout": 0.2})
    Base.metadata.create_all(eng)
    factory: sessionmaker[Session] = make_session_factory(eng)
    app = create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))
    seen: dict[str, bool] = {}

    def can_write() -> bool:
        try:
            with other.connect() as c:
                c.execute(text("UPDATE units SET label = 'probe'"))
                c.rollback()
        except OperationalError:
            return False
        return True

    app.state.can_write = can_write

    @app.get("/_probe")
    def probe_get(s: DbSession) -> dict[str, str]:
        s.scalar(select(Unit.id))
        seen["get"] = can_write()
        return {}

    @app.post("/_probe")
    def probe_post(s: DbSession) -> dict[str, str]:
        s.scalar(select(Unit.id))
        seen["post"] = can_write()
        return {}

    with TestClient(app, follow_redirects=False) as client:
        yield client, seen
    eng.dispose()
    other.dispose()


def test_get_reads_without_the_write_lock_and_post_owns_it(
    probe_client: tuple[TestClient, dict],
) -> None:
    client, seen = probe_client
    assert client.get("/_probe").status_code == 200
    token = client.get("/login").text.split('name="csrf-token" content="')[1].split('"')[0]
    assert client.post("/_probe", headers={"X-CSRF-Token": token}).status_code == 200
    assert seen == {"get": True, "post": False}


def test_an_unknown_email_login_does_not_hold_the_write_lock(
    probe_client: tuple[TestClient, dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The login runs scrypt for every attempt; an anonymous caller must not hold SQLite's lock."""
    client, seen = probe_client
    from reno_agents.web.routes import auth as auth_routes

    real = auth_routes.authenticate

    def spying(s: Session, *a: object, **k: object) -> object:
        out = real(s, *a, **k)  # type: ignore[arg-type]
        seen["login"] = client.app.state.can_write()  # type: ignore[attr-defined]
        return out

    monkeypatch.setattr(auth_routes, "authenticate", spying)
    token = client.get("/login").text.split('name="csrf-token" content="')[1].split('"')[0]
    resp = client.post(
        "/login", data={"email": "nobody@example.com", "password": "x" * 20, "csrf_token": token}
    )
    assert resp.status_code == 401
    assert seen["login"] is True


def test_the_admin_csv_upload_lets_go_of_the_lock_before_it_reads_the_body(
    tmp_path: Path, web_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import PASSWORD
    from starlette.requests import Request

    from reno_agents.services.users import create_user

    url = f"sqlite:///{tmp_path / 'adm.sqlite3'}"
    eng = make_engine(url)
    other = make_engine(url, connect_args={"timeout": 0.2})
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng)
    with factory() as s:
        create_user(
            s, email="adm@example.com", display_name="adm", roles=["admin"], password=PASSWORD
        )
        s.commit()
    app = create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))
    seen: list[bool] = []
    real_form = Request.form

    def spying_form(self: Request, *a: object, **k: object) -> object:
        try:
            with other.connect() as c:
                c.execute(text("UPDATE users SET display_name = 'probe'"))
                c.rollback()
            seen.append(True)
        except OperationalError:
            seen.append(False)
        return real_form(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Request, "form", spying_form)
    try:
        with TestClient(app, follow_redirects=False) as client:
            token = client.get("/login").text.split('name="csrf-token" content="')[1].split('"')[0]
            r = client.post(
                "/login",
                data={"email": "adm@example.com", "password": PASSWORD, "csrf_token": token},
            )
            assert r.status_code == 303
            token = client.get("/login").text.split('name="csrf-token" content="')[1].split('"')[0]
            client.post(
                "/admin/reference/labor",
                files={"file": ("labor.csv", b"x\n")},
                headers={"X-CSRF-Token": token},
            )
    finally:
        eng.dispose()
        other.dispose()
    assert seen and all(seen), seen
