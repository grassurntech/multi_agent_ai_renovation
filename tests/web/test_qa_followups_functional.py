"""Functional QA of the testing follow-ups: upload page "Assess the unit", the ignore note over
HTTP, and the admin-only daily summary."""

import asyncio
from datetime import date
from typing import Any

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from upload_helpers import jpeg, post_upload

from reno_agents.db.models import DailySummary, Job, Unit


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


def _unit(factory: sessionmaker[Session], stage: str = "draft") -> str:
    with factory() as s:
        unit = Unit(code="U-QF-1", label="Follow-up unit", stage=stage)
        s.add(unit)
        s.commit()
        return unit.id


def _post(client: TestClient, path: str, data: dict[str, Any], **kwargs: Any) -> Any:
    return client.post(path, data={**data, "csrf_token": csrf(client)}, **kwargs)


def _jobs(factory: sessionmaker[Session]) -> list[str]:
    with factory() as s:
        return [j.kind for j in s.scalars(select(Job))]


# --- "Assess the unit" ------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["field_inspector", "pm"])
def test_everyone_who_sees_the_assess_button_may_use_it_and_twice_queues_once(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], role: str
) -> None:
    unit_id = _unit(factory)
    login_as(role)
    post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=csrf(client))
    assert "Assess the unit" in client.get(f"/upload?unit_id={unit_id}").text

    referer = {"referer": f"http://testserver/upload?unit_id={unit_id}"}
    for _ in range(2):
        resp = _post(client, f"/units/{unit_id}/assess", {"then": "issues"}, headers=referer)
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/units/{unit_id}/issues"
    assert _jobs(factory) == ["assess_unit"]
    assert "Run assessor" in client.get(f"/units/{unit_id}/issues").text


@pytest.mark.parametrize("stage", ["planned", "in_progress", "qa_review"])
def test_no_assess_button_and_no_run_outside_draft_and_assessed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], stage: str
) -> None:
    unit_id = _unit(factory, stage)
    login_as("pm")
    post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=csrf(client))

    assert "assess-send" not in client.get(f"/upload?unit_id={unit_id}").text
    result = post_upload(client, unit_id, [("b.jpg", jpeg(2))], csrf=csrf(client), htmx=False)
    assert "Assess the unit" not in result.text
    assert _post(client, f"/units/{unit_id}/assess", {"then": "issues"}).status_code == 409
    assert _jobs(factory) == []


def test_htmx_upload_rows_never_carry_the_assess_form(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    login_as("pm")
    rows = post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=csrf(client))
    assert rows.status_code == 200
    assert "assess-form" not in rows.text and "Assess the unit" not in rows.text


def test_result_page_after_a_refused_file_still_offers_assess_when_the_unit_has_media(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    login_as("pm")
    post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=csrf(client))
    result = post_upload(client, unit_id, [("n.txt", b"hello")], csrf=csrf(client), htmx=False)
    assert result.status_code == 422
    assert "not stored" in result.text and "Assess the unit" in result.text


# --- the note over HTTP -----------------------------------------------------------------------


def test_a_full_length_note_with_browser_line_breaks_is_saved(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory, "assessed")
    login_as("pm")
    typed = "x\r\n" * 249 + "yy"  # 500 characters as a textarea counts them
    assert _post(client, f"/units/{unit_id}/ignore", {"note": typed}).status_code == 303
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None and unit.ignore_note == "x " * 249 + "yy"


@pytest.mark.parametrize("role", ["asset_manager", "qa_reviewer", "admin"])
def test_other_roles_cannot_write_the_note(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], role: str
) -> None:
    unit_id = _unit(factory, "assessed")
    login_as(role)
    assert _post(client, f"/units/{unit_id}/ignore", {"note": "mine"}).status_code == 403
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None and unit.ignore_note == ""


def test_audit_line_still_names_the_ticked_rooms_when_there_is_a_long_note(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory, "assessed")
    login_as("pm")
    data = {"room": ["Bath 1"], "note": "the kitchen cabinets are staying " * 6}
    assert _post(client, f"/units/{unit_id}/ignore", data).status_code == 303
    page = client.get(f"/units/{unit_id}").text
    audit = page.split('id="sec-audit"')[1].split("</section>")[0]
    assert "note: the kitchen cabinets" in audit  # the entry is there
    assert "Bath 1" in audit


# --- the daily summary ------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "reads"), [("pm", False), ("admin", True)])
def test_the_summary_table_is_read_for_admins_only(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    engine: Engine,
    role: str,
    reads: bool,
) -> None:
    with factory() as s:
        s.add(DailySummary(run_date=date(2026, 12, 7), highlights="h", body="BODY"))
        s.commit()
    login_as(role)
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert client.get("/").status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert any("FROM daily_summaries" in q for q in seen) is reads


# --- found while testing the result page (also true before this change) ------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "QA: the no-JS upload answer loads the unit on the event loop. On a SQLite file that is "
        "BEGIN IMMEDIATE there, so two uploads at once stall the whole server for 30 s and one "
        "gets 503 although its file was stored."
    ),
)
def test_the_no_js_upload_answer_runs_no_sql_on_the_event_loop(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], engine: Engine
) -> None:
    unit_id = _unit(factory)
    login_as("pm")
    token = csrf(client)
    on_loop: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # a worker thread: waiting there blocks nobody else
        on_loop.append(" ".join(statement.split())[:80])

    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=token, htmx=False)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.status_code == 200
    assert on_loop == []
