"""Two-tab races on the new POSTs, through the web app on a file database (batch 4, PR 1)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier

import pytest
from conftest import csrf, login
from fastapi.testclient import TestClient
from seed_units import add_unit
from sqlalchemy import select

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Activity, Unit
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

TODAY = date(2026, 12, 11)
WORKERS = 6
PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("routes.unit_dates", "routes.tracking"):
        monkeypatch.setattr(f"reno_agents.web.{module}.local_today", lambda settings: TODAY)


@pytest.fixture
def world(tmp_path: Path, web_settings: Settings):
    engine = make_engine(f"sqlite:///{tmp_path / 'web.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    app = create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))
    with factory() as s:
        user = create_user(
            s, email="both@example.com", display_name="Both", roles=["pm", "leasing"],
            password=PASSWORD,
        )  # fmt: skip
        s.commit()
    clients = []
    for _ in range(WORKERS):
        c = TestClient(app, follow_redirects=False)
        assert login(c, user.email, PASSWORD) == 303
        clients.append((c, csrf(c)))
    yield factory, user, clients
    engine.dispose()


def _together(clients, calls):
    barrier = Barrier(len(calls))

    def go(i: int) -> int:
        client, token = clients[i]
        path, data = calls[i]
        barrier.wait()
        return client.post(path, data={**data, "csrf_token": token}).status_code

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(go, range(len(calls))))


def _actions(factory, unit_id: str) -> list[str]:
    with factory() as s:
        return list(s.scalars(select(Activity.action).where(Activity.unit_id == unit_id)))


@pytest.mark.parametrize("round_", range(5))
def test_mark_leased_and_undo_apply_exactly_once(world, round_: int) -> None:
    factory, _user, clients = world
    unit_id = add_unit(factory, f"RC-{round_}", stage="ready_to_lease")

    codes = _together(clients, [(f"/leasing/{unit_id}/leased", {})] * WORKERS)
    assert sorted(codes) == [303] + [422] * (WORKERS - 1)
    assert _actions(factory, unit_id).count("unit_leased") == 1

    codes = _together(clients, [(f"/leasing/{unit_id}/leased/undo", {})] * WORKERS)
    assert sorted(codes) == [303] + [422] * (WORKERS - 1)
    assert _actions(factory, unit_id).count("unit_lease_undone") == 1


@pytest.mark.parametrize("round_", range(10))
def test_clear_date_against_mark_complete_on_sqlite(world, round_: int) -> None:
    factory, user, clients = world
    unit_id = add_unit(
        factory, f"RW-{round_}", stage="in_progress", pm_user_id=user.id,
        ready_by=date(2027, 1, 15),
    )  # fmt: skip

    codes = _together(
        clients,
        [(f"/units/{unit_id}/ready-by", {"ready_by": ""}), (f"/units/{unit_id}/complete", {})],
    )

    assert all(code < 500 for code in codes), codes
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        assert not (unit.stage == "complete" and unit.ready_by is None), codes
