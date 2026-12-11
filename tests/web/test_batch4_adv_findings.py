"""Reproductions of defects found in user testing batch 4, PR 1 (commit 02076a8).

Each test asserts the behaviour we expect, so it FAILS while the defect is present.
"""

import html
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from conftest import LoginAs, csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from seed_units import add_baseline, add_line, add_task, add_unit
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import add_after_media

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Task, Unit
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.services import coordination
from reno_agents.services.unit_dates import set_ready_by
from reno_agents.services.users import create_user

TODAY = date(2026, 12, 11)


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("unit_view", "routes.unit_dates", "routes.dashboard", "routes.leasing"):
        monkeypatch.setattr(f"reno_agents.web.{module}.local_today", lambda settings: TODAY)


def _unit(factory: sessionmaker[Session], unit_id: str) -> Unit:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit


def _card(page: str, name: str) -> str:
    start = page.index(f'data-status="{name}"')
    return page[start : page.index("</article>", start)]


def _form(page: str, action: str) -> str:
    start = page.index(f'action="{action}"')
    return page[start : page.index("</form>", start)]


def _fields(form: str) -> dict[str, str]:
    """What a browser would send if the person typed nothing."""
    return {
        name: html.unescape(value)
        for name, value in re.findall(r'name="([a-z_]+)" value="([^"]*)"', form)
    }


# F1 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["ready_by", "move_in_on"])
def test_timeline_is_not_on_track_after_the_date_has_passed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], which: str
) -> None:
    """All tasks ticked done, work not yet marked complete, and the date was 5 days ago."""
    pm = login_as("pm")
    passed = TODAY - timedelta(days=5)
    unit_id = add_unit(
        factory, "F1-1", stage="in_progress", pm_user_id=pm.id,
        approved_on=date(2026, 11, 2), **{which: passed},
    )  # fmt: skip
    line = add_line(factory, unit_id)
    add_task(factory, unit_id, line, status="done", done_on=TODAY - timedelta(days=10))
    add_baseline(factory, unit_id, finish=TODAY - timedelta(days=10))

    card = _card(client.get(f"/units/{unit_id}").text, "timeline")

    assert "On track" not in card, f"{which} passed on {passed}, unit not ready:\n{card}"


# F2 -------------------------------------------------------------------------------------------


def test_stale_leasing_tab_does_not_revert_the_pms_move_in_date(
    app: FastAPI, client: TestClient, make_user, factory: sessionmaker[Session]
) -> None:
    pm, agent = make_user("pm"), make_user("leasing")
    unit_id = add_unit(
        factory, "F2-1", stage="ready_to_lease", pm_user_id=pm.id, move_in_on=date(2027, 1, 10)
    )
    assert login(client, agent.email) == 303
    # The leasing agent opens the page. The move-in field is pre-filled with 10 Jan.
    form = _form(client.get("/leasing").text, f"/leasing/{unit_id}/leased")
    stale = _fields(form)
    assert stale["move_in_on"] == "2027-01-10"

    # Meanwhile the PM moves the move-in date to 1 Feb.
    with TestClient(app, follow_redirects=False) as pm_client:
        assert login(pm_client, pm.email) == 303
        resp = pm_client.post(
            f"/units/{unit_id}/move-in",
            data={"move_in_on": "2027-02-01", "csrf_token": csrf(pm_client)},
        )
        assert resp.status_code == 303

    # The agent presses "Mark leased" without touching the move-in field.
    client.post(f"/leasing/{unit_id}/leased", data=stale)

    assert _unit(factory, unit_id).move_in_on == date(2027, 2, 1), "PM's date silently reverted"


# F3 -------------------------------------------------------------------------------------------


def test_enter_in_the_move_in_field_does_not_mark_the_unit_leased(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """HTML implicit submission presses the first submit button of the form."""
    login_as("leasing")
    unit_id = add_unit(factory, "F3-1", stage="ready_to_lease")
    form = _form(client.get("/leasing").text, f"/leasing/{unit_id}/leased")

    first = re.search(r'<button[^>]*type="submit"[^>]*>([^<]+)</button>', form)

    assert first is not None
    assert first.group(1) != "Mark leased", "Enter in a date field marks the unit leased"


# F4 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path,field", [("ready-by", "ready_by"), ("move-in", "move_in_on")])
@pytest.mark.parametrize("body", ["missing_field", "json_body"])
def test_a_request_without_the_date_field_does_not_clear_the_date(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    path: str,
    field: str,
    body: str,
) -> None:
    pm = login_as("pm")
    kept = date(2027, 1, 20)
    unit_id = add_unit(factory, "F4-1", stage="in_progress", pm_user_id=pm.id, **{field: kept})
    url = f"/units/{unit_id}/{path}"
    if body == "missing_field":
        resp = client.post(url, data={"csrf_token": csrf(client)})
    else:
        resp = client.post(url, json={field: "2027-03-01"}, headers={"X-CSRF-Token": csrf(client)})

    assert getattr(_unit(factory, unit_id), field) == kept, f"cleared, status {resp.status_code}"


# F5 -------------------------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="Low, left open: only reachable with unschedulable data")
def test_timeline_still_checks_dates_when_the_finish_cannot_be_projected(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    pm = login_as("pm")
    unit_id = add_unit(
        factory, "F5-1", stage="in_progress", pm_user_id=pm.id, approved_on=date(2026, 11, 2),
        ready_by=TODAY - timedelta(days=30), move_in_on=TODAY - timedelta(days=20),
    )  # fmt: skip
    line = add_line(factory, unit_id)
    add_task(factory, unit_id, line, hours="999999")  # cannot be scheduled
    add_baseline(factory, unit_id)

    card = _card(client.get(f"/units/{unit_id}").text, "timeline")

    assert "Not started" not in card, f"a unit in progress, 30 days past its date:\n{card}"


# F6 -------------------------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="Low, left open: a past date has no lower bound")
@pytest.mark.parametrize("field", ["leased_on", "move_in_on"])
def test_absurd_past_dates_are_refused(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], field: str
) -> None:
    login_as("leasing")
    unit_id = add_unit(factory, "F6-1", stage="ready_to_lease")

    client.post(
        f"/leasing/{unit_id}/leased", data={field: "0001-01-01", "csrf_token": csrf(client)}
    )

    assert getattr(_unit(factory, unit_id), field) != date(1, 1, 1)


# F7 -------------------------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Fixed with a row lock, which SQLite can't model; pinned by "
    "test_work_complete_locks_the_unit_before_reading_its_date",
)
def test_work_cannot_complete_if_the_date_is_cleared_mid_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``mark_work_complete`` reads ``ready_by`` before the unit row is locked.

    Lazy sessions read without a lock, as PostgreSQL sessions do (the web app on SQLite takes
    the write lock at BEGIN, so it is not exposed there).
    """
    engine = make_engine(f"sqlite:///{tmp_path / 'race.sqlite3'}")
    Base.metadata.create_all(engine)
    lazy = make_session_factory(engine, lazy=True)
    with lazy() as s:
        pm = create_user(
            s, email="pm@example.com", display_name="Pat", roles=["pm"],
            password="correct horse battery",
        )  # fmt: skip
        unit = Unit(
            code="F7-1", label="Race", stage="in_progress", pm_user_id=pm.id,
            ready_by=date(2027, 1, 15),
        )  # fmt: skip
        s.add(unit)
        s.commit()
    real_apply = coordination.apply_event

    def other_tab_clears_the_date_first(*args, **kwargs):
        with lazy() as other:
            set_ready_by(other, unit.id, None, actor_id=pm.id, today=TODAY)
            other.commit()
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(coordination, "apply_event", other_tab_clears_the_date_first)
    with lazy() as s:
        try:
            coordination.mark_work_complete(s, unit.id, pm_id=pm.id, today=TODAY)
            s.commit()
        except (GuardFailed, ValueError):
            s.rollback()
    with lazy() as s:
        stored = s.get(Unit, unit.id)
        assert stored is not None
        state = (stored.stage, stored.ready_by)
    engine.dispose()

    assert state != ("complete", None), "work complete with no ready-to-lease date"


# F8 -------------------------------------------------------------------------------------------


def test_a_leased_unit_does_not_stay_late_for_a_task_nobody_can_unblock(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """Work can be marked complete with a task still blocked; tasks can't be edited afterwards."""
    user = login_as("pm", "admin")
    unit_id = add_unit(
        factory, "F8-1", stage="in_progress", pm_user_id=user.id, approved_on=date(2026, 11, 2),
        ready_by=date(2027, 1, 15),
    )  # fmt: skip
    line = add_line(factory, unit_id)
    task_id = add_task(factory, unit_id, line, status="blocked")
    add_baseline(factory, unit_id, finish=TODAY + timedelta(days=5))
    add_after_media(factory, unit_id, "Kitchen")
    with factory() as s:
        task = s.get(Task, task_id)
        assert task is not None
        task.blocked_since = TODAY - timedelta(days=10)
        s.commit()
    with factory() as s:
        coordination.mark_work_complete(s, unit_id, pm_id=user.id, today=TODAY)  # accepted
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.stage, unit.leased_on = "ready_to_lease", TODAY  # QA passed, then leased
        s.commit()
    with factory() as s, pytest.raises(ValueError, match="in progress"):
        coordination.set_task_status(s, task_id, "done", actor_id=user.id, today=TODAY)

    card = _card(client.get(f"/units/{unit_id}").text, "unit")

    assert "Late" not in card, f"permanent red on a leased unit, and no email is sent:\n{card}"
