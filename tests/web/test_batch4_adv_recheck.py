"""Attacks on the batch 4 fixes (commit e3952a3): ``move_in_was`` and the new form reading.

Tests named ``test_defect_*`` assert the expected behaviour and FAIL while the defect is present.
"""

import html
import re
import socket
import threading
import time
from datetime import date
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import LoginAs, csrf, extract_csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from seed_units import add_unit
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Unit
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import coordination
from reno_agents.services.unit_dates import set_ready_by
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

TODAY = date(2026, 12, 11)
PASSWORD = "correct horse battery"
URLENCODED = {"content-type": "application/x-www-form-urlencoded"}
BOUNDARY_X = {"content-type": "multipart/form-data; boundary=x"}


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("unit_view", "routes.unit_dates", "routes.dashboard", "routes.leasing"):
        monkeypatch.setattr(f"reno_agents.web.{module}.local_today", lambda settings: TODAY)


def _unit(factory: sessionmaker[Session], unit_id: str) -> Unit:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit


def _untouched_form(page: str, action: str) -> dict[str, str]:
    """What a browser sends from the form at ``action`` if the person types nothing."""
    start = page.index(f'action="{action}"')
    form = page[start : page.index("</form>", start)]
    return {
        name: html.unescape(value)
        for name, value in re.findall(r'name="([a-z_]+)" value="([^"]*)"', form)
    }


def _pm_sets_move_in(app: FastAPI, email: str, unit_id: str, value: str) -> None:
    with TestClient(app, follow_redirects=False) as pm_client:
        assert login(pm_client, email) == 303
        resp = pm_client.post(
            f"/units/{unit_id}/move-in",
            data={"move_in_on": value, "csrf_token": csrf(pm_client)},
        )
        assert resp.status_code == 303


# --- the stale tab, when the page was opened with no move-in date --------------------------------


@pytest.mark.parametrize("tab", ["ready", "leased"])
def test_defect_stale_empty_form_clears_the_pms_move_in_date(
    app: FastAPI, client: TestClient, make_user, factory: sessionmaker[Session], tab: str
) -> None:
    pm, agent = make_user("pm"), make_user("leasing")
    unit_id = add_unit(
        factory,
        "RK-1",
        stage="ready_to_lease",
        pm_user_id=pm.id,
        leased_on=TODAY if tab == "leased" else None,
    )
    assert login(client, agent.email) == 303
    page = client.get("/leasing" if tab == "ready" else "/leasing?tab=leased").text
    action = f"/leasing/{unit_id}/leased" if tab == "ready" else f"/units/{unit_id}/move-in"
    stale = _untouched_form(page, action)
    assert stale["move_in_was"] == "" and stale["move_in_on"] == ""

    _pm_sets_move_in(app, pm.email, unit_id, "2027-02-01")

    # "Save move-in date only" (now also what Enter presses), nothing typed.
    resp = client.post(f"/units/{unit_id}/move-in", data=stale)

    stored = _unit(factory, unit_id).move_in_on
    assert stored == date(2027, 2, 1), f"PM's date now {stored}, status {resp.status_code}"


def test_stale_empty_form_mark_leased_keeps_the_pms_date(
    app: FastAPI, client: TestClient, make_user, factory: sessionmaker[Session]
) -> None:
    pm, agent = make_user("pm"), make_user("leasing")
    unit_id = add_unit(factory, "RK-2", stage="ready_to_lease", pm_user_id=pm.id)
    assert login(client, agent.email) == 303
    stale = _untouched_form(client.get("/leasing").text, f"/leasing/{unit_id}/leased")
    _pm_sets_move_in(app, pm.email, unit_id, "2027-02-01")

    assert client.post(f"/leasing/{unit_id}/leased", data=stale).status_code == 303

    assert _unit(factory, unit_id).move_in_on == date(2027, 2, 1)


@pytest.mark.parametrize("tab", ["ready", "leased"])
def test_stale_filled_form_save_keeps_the_pms_date(
    app: FastAPI, client: TestClient, make_user, factory: sessionmaker[Session], tab: str
) -> None:
    pm, agent = make_user("pm"), make_user("leasing")
    unit_id = add_unit(
        factory, "RK-3", stage="ready_to_lease", pm_user_id=pm.id,
        move_in_on=date(2027, 1, 10), leased_on=TODAY if tab == "leased" else None,
    )  # fmt: skip
    assert login(client, agent.email) == 303
    page = client.get("/leasing" if tab == "ready" else "/leasing?tab=leased").text
    action = f"/leasing/{unit_id}/leased" if tab == "ready" else f"/units/{unit_id}/move-in"
    stale = _untouched_form(page, action)
    _pm_sets_move_in(app, pm.email, unit_id, "2027-02-01")

    assert client.post(f"/units/{unit_id}/move-in", data=stale).status_code == 303

    assert _unit(factory, unit_id).move_in_on == date(2027, 2, 1)


def test_clearing_a_shown_date_still_clears_it(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    login_as("leasing")
    unit_id = add_unit(factory, "RK-4", stage="ready_to_lease", move_in_on=date(2027, 1, 10))
    resp = client.post(
        f"/units/{unit_id}/move-in",
        data={"move_in_on": "", "move_in_was": "2027-01-10", "csrf_token": csrf(client)},
    )
    assert resp.status_code == 303
    assert _unit(factory, unit_id).move_in_on is None


# --- forged move_in_was ---------------------------------------------------------------------------


@pytest.mark.parametrize("was", ["junk", "9999-99-99", "x" * 21, "<script>", "\x00", "2027-01-10 "])
def test_forged_move_in_was_never_500s(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], was: str
) -> None:
    login_as("leasing")
    unit_id = add_unit(factory, "RK-5", stage="ready_to_lease")
    for path in (f"/units/{unit_id}/move-in", f"/leasing/{unit_id}/leased"):
        resp = client.post(
            path, data={"move_in_on": "2027-01-10", "move_in_was": was, "csrf_token": csrf(client)}
        )
        assert resp.status_code in (303, 422), (path, resp.status_code)
        assert "<script>" not in resp.text


@pytest.mark.parametrize("stage", ["draft", "in_progress", "ready_to_lease"])
def test_forged_move_in_was_gives_no_access(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], stage: str
) -> None:
    """An unchanged date skips the service's own check; the route must still hide the unit."""
    login_as("leasing")
    unit_id = add_unit(factory, "RK-6", stage=stage, move_in_on=date(2027, 3, 3))
    resp = client.post(
        f"/units/{unit_id}/move-in",
        data={"move_in_on": "2027-01-10", "move_in_was": "2027-01-10", "csrf_token": csrf(client)},
    )
    assert resp.status_code == (303 if stage == "ready_to_lease" else 404)
    assert _unit(factory, unit_id).move_in_on == date(2027, 3, 3)


def test_defect_unchanged_date_answers_saved_to_someone_who_may_not_save(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """A PM who is only this unit's QA reviewer: 403 for a change, but 303 "saved" here."""
    user = login_as("pm", "qa_reviewer")
    unit_id = add_unit(factory, "RK-7", stage="in_progress", qa_user_id=user.id)
    resp = client.post(
        f"/units/{unit_id}/move-in",
        data={"move_in_on": "2027-01-10", "move_in_was": "2027-01-10", "csrf_token": csrf(client)},
    )
    assert _unit(factory, unit_id).move_in_on is None  # nothing is written
    assert resp.status_code == 403, resp.status_code


# --- the new form reading -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"content": b""},
        {"json": {"ready_by": "2027-01-15"}},
        {"content": b"ready_by=\xff\xfe", "headers": URLENCODED},
        {"content": b"garbage", "headers": {"content-type": "multipart/form-data"}},
        {"content": b"--x\r\nbroken", "headers": BOUNDARY_X},
        {"files": {"ready_by": ("a.txt", b"2027-01-15")}},
        {"data": {"ready_by": "9" * 100_000}},
        {"content": b"x" * (2 * 1024 * 1024), "headers": URLENCODED},
    ],
    ids=["empty", "json", "bad_bytes", "no_boundary", "broken_multipart", "file", "huge", "2mib"],
)  # fmt: skip
@pytest.mark.parametrize("path", ["ready-by", "move-in"])
def test_odd_bodies_change_nothing_and_never_500(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    path: str,
    kwargs: dict,
) -> None:
    pm = login_as("pm")
    kept = date(2027, 1, 20)
    unit_id = add_unit(
        factory, "RK-8", stage="in_progress", pm_user_id=pm.id, ready_by=kept, move_in_on=kept
    )
    headers = {**kwargs.get("headers", {}), "X-CSRF-Token": csrf(client)}
    resp = client.post(f"/units/{unit_id}/{path}", **{**kwargs, "headers": headers})

    assert resp.status_code in (400, 413, 422), resp.status_code
    unit = _unit(factory, unit_id)
    assert (unit.ready_by, unit.move_in_on) == (kept, kept)


# --- a slow body and the write lock ---------------------------------------------------------------


@pytest.fixture
def server(tmp_path: Path, web_settings: Settings):
    """A real uvicorn server on loopback, with a 2 s SQLite busy timeout instead of 30 s."""
    engine = make_engine(f"sqlite:///{tmp_path / 'live.sqlite3'}", connect_args={"timeout": 2})
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        pm = create_user(
            s, email="pm@example.com", display_name="Pat", roles=["pm"], password=PASSWORD
        )
        s.commit()
    app = create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    running = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=running.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not running.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield factory, pm, port
    running.should_exit = True
    thread.join(timeout=10)
    engine.dispose()


# ``people`` is older than this batch and has the same shape (form read inside the route).
@pytest.mark.parametrize(
    "path",
    [
        "ready-by",
        "move-in",
        pytest.param(
            "people",
            marks=pytest.mark.xfail(strict=True, reason="Open, older than batch 4: TD follow-up"),
        ),
    ],
)
def test_defect_an_unsent_body_does_not_hold_the_write_lock(server, path: str) -> None:
    factory, pm, port = server
    unit_id = add_unit(factory, "RK-9", stage="in_progress", pm_user_id=pm.id)
    other_id = add_unit(factory, "RK-10", stage="in_progress", pm_user_id=pm.id)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20) as c:
        token = extract_csrf(c.get("/login").text)
        signed_in = c.post(
            "/login", data={"email": pm.email, "password": PASSWORD, "csrf_token": token}
        )
        assert signed_in.status_code == 303
        token = extract_csrf(c.get("/login").text)
        cookie = "; ".join(f"{k}={v}" for k, v in c.cookies.items())

        with socket.create_connection(("127.0.0.1", port)) as slow:
            # Headers only: the 30 bytes of body that were promised never come.
            slow.sendall(
                (
                    f"POST /units/{unit_id}/{path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Cookie: {cookie}\r\nX-CSRF-Token: {token}\r\n"
                    "Content-Type: application/x-www-form-urlencoded\r\n"
                    "Content-Length: 30\r\n\r\n"
                ).encode()
            )
            time.sleep(0.5)
            other = c.post(
                f"/units/{other_id}/ready-by",
                data={"ready_by": "2027-01-15", "csrf_token": token},
            )

    assert other.status_code == 303, f"another save got {other.status_code} while one body hung"


# --- the work-complete race, now closed -----------------------------------------------------------


def test_another_tab_cannot_clear_the_date_while_work_is_being_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row lock is taken before the date is read, so the other writer is shut out."""
    engine = make_engine(f"sqlite:///{tmp_path / 'race.sqlite3'}", connect_args={"timeout": 0.2})
    Base.metadata.create_all(engine)
    lazy = make_session_factory(engine, lazy=True)
    with lazy() as s:
        pm = create_user(
            s, email="pm@example.com", display_name="Pat", roles=["pm"], password=PASSWORD
        )
        unit = Unit(
            code="RK-11", label="Race", stage="in_progress", pm_user_id=pm.id,
            ready_by=date(2027, 1, 15),
        )  # fmt: skip
        s.add(unit)
        s.commit()
    real_apply = coordination.apply_event
    blocked: list[bool] = []

    def other_tab_tries_to_clear(*args, **kwargs):
        with lazy() as other:
            try:
                set_ready_by(other, unit.id, None, actor_id=pm.id, today=TODAY)
                other.commit()
                blocked.append(False)
            except OperationalError:
                other.rollback()
                blocked.append(True)
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(coordination, "apply_event", other_tab_tries_to_clear)
    with lazy() as s:
        coordination.mark_work_complete(s, unit.id, pm_id=pm.id, today=TODAY)
        s.commit()
    with lazy() as s:
        stored = s.get(Unit, unit.id)
        assert stored is not None
        state = (stored.stage, stored.ready_by)
    engine.dispose()

    assert blocked == [True]
    assert state == ("complete", date(2027, 1, 15))
