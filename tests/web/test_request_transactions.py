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
