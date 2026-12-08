"""Adversarial QA for the testing follow-ups (b995c55..b03db8e), over HTTP."""

import re
from datetime import date
from urllib.parse import quote

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from upload_helpers import jpeg, post_upload

from reno_agents.db.models import Activity, DailySummary, Job, Media, Unit, User

CANARY = "CANARY-7f3a"
XSS = '"><script>alert(1)</script></textarea></summary></pre><img src=x onerror=alert(2)>{{7*7}}'
OTHER_ROLES = ["asset_manager", "qa_reviewer", "leasing", "admin"]


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


def _unit(factory: sessionmaker[Session], stage: str = "assessed", code: str = "U-ADV-1") -> str:
    with factory() as s:
        unit = Unit(code=code, label="Adv unit", stage=stage)
        s.add(unit)
        s.commit()
        return unit.id


def _before(factory: sessionmaker[Session], unit_id: str, n: int = 1) -> None:
    with factory() as s:
        for i in range(n):
            s.add(
                Media(
                    unit_id=unit_id, phase="before", room="Kitchen", kind="photo",
                    mime="image/jpeg", storage_key=f"{unit_id}/{i}.jpg",
                    sha256=f"{i:064d}", bytes=10,
                )
            )  # fmt: skip
        s.commit()


def _get(factory: sessionmaker[Session], unit_id: str) -> Unit:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        s.expunge(unit)
        return unit


def _jobs(factory: sessionmaker[Session]) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(Job)) or 0


# --- the note: stored XSS, input abuse, CSRF and roles ------------------------------------------


@pytest.mark.parametrize("stage", ["draft", "assessed", "planned"])
def test_a_script_note_is_inert_on_every_page_that_shows_it(
    stage: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory, "assessed")
    login_as("pm")
    assert (
        client.post(
            f"/units/{unit_id}/ignore", data={"note": XSS, "csrf_token": csrf(client)}
        ).status_code
        == 303
    )
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.stage = stage
        s.commit()
    for url in (
        f"/units/{unit_id}/issues",
        f"/upload?unit_id={unit_id}",
        f"/units/{unit_id}",
        f"/units/{unit_id}/_audit",
        "/",
    ):
        resp = client.get(url)
        assert resp.status_code == 200, (url, resp.status_code)
        assert "<script>alert" not in resp.text and "<img src=x" not in resp.text, url
        assert "49" not in re.findall(r"onerror=alert\(2\)&gt;(\d+)", resp.text), url


@pytest.mark.parametrize(
    "raw",
    [
        "note=%00%01%02abc",
        "note=%ED%A0%80%FF%FE",
        "note=a&note=b",
        "note[]=a",
        "note=" + quote("\U0001f600" * 500),
        "note=" + quote("‮evil‬ ‍"),
        "note=%ZZ%",
    ],
)
def test_malformed_note_bodies_never_cause_a_500(
    raw: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    login_as("pm")
    resp = client.post(
        f"/units/{unit_id}/ignore",
        content=raw,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "X-CSRF-Token": csrf(client),
        },
    )
    assert resp.status_code in (303, 422), resp.status_code
    note = _get(factory, unit_id).ignore_note
    assert len(note) <= 500
    assert not any(ord(c) < 32 for c in note)
    assert client.get(f"/units/{unit_id}/issues").status_code == 200


@pytest.mark.parametrize(
    ("note", "status"),
    [
        ("x" * 500, 303),
        ("x" * 501, 422),
        ("x\r\n" * 250, 303),
        (" " * 1999 + "x", 303),
        ("x" * 2001, 422),
        ("x" * 1_100_000, 413),
    ],
)
def test_note_length_limits(
    note: str,
    status: int,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    unit_id = _unit(factory)
    login_as("pm")
    resp = client.post(f"/units/{unit_id}/ignore", data={"note": note, "csrf_token": csrf(client)})
    assert resp.status_code == status
    assert len(_get(factory, unit_id).ignore_note) <= 500


def test_a_file_sent_as_the_note_is_refused(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    login_as("pm")
    resp = client.post(
        f"/units/{unit_id}/ignore",
        files={"note": ("n.txt", b"hi")},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("path", ["ignore", "assess"])
@pytest.mark.parametrize("token", [None, "", "forged"])
def test_state_changes_need_the_session_token(
    path: str,
    token: str | None,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
) -> None:
    unit_id = _unit(factory)
    _before(factory, unit_id)
    login_as("pm")
    data = {"note": CANARY, "then": "issues"}
    if token is not None:
        data["csrf_token"] = token
    assert client.post(f"/units/{unit_id}/{path}", data=data).status_code == 403
    assert client.get(f"/units/{unit_id}/{path}").status_code in (404, 405)
    assert _get(factory, unit_id).ignore_note == "" and _jobs(factory) == 0


@pytest.mark.parametrize("role", OTHER_ROLES)
def test_other_roles_can_neither_write_the_note_nor_assess(
    role: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    _before(factory, unit_id)
    login_as(role)
    token = csrf(client)
    for path in ("ignore", "assess"):
        resp = client.post(
            f"/units/{unit_id}/{path}",
            data={"note": CANARY, "then": "issues", "csrf_token": token},
        )
        assert resp.status_code == 403, path
    assert client.get(f"/upload?unit_id={unit_id}").status_code == 403
    assert _get(factory, unit_id).ignore_note == "" and _jobs(factory) == 0


@pytest.mark.parametrize("stage", ["planned", "approved", "in_progress", "ready_to_lease"])
def test_the_note_cannot_change_and_nothing_is_queued_after_assessed(
    stage: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory, stage)
    _before(factory, unit_id)
    login_as("pm")
    token = csrf(client)
    for path in ("ignore", "assess"):
        resp = client.post(
            f"/units/{unit_id}/{path}",
            data={"note": CANARY, "then": "issues", "csrf_token": token},
        )
        assert resp.status_code == 409, path
    assert _get(factory, unit_id).ignore_note == "" and _jobs(factory) == 0


# --- then= and redirects ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "then", ["issues ", "ISSUES", "//evil.test", "/\\evil.test", "x\r\nSet-Cookie:a", "%2F%2Fevil"]
)
def test_then_is_a_fixed_word(
    then: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    _before(factory, unit_id)
    login_as("pm")
    resp = client.post(f"/units/{unit_id}/assess", data={"then": then, "csrf_token": csrf(client)})
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{unit_id}"


@pytest.mark.parametrize(
    "referer",
    ["https://evil.test//evil.test/x", "https://evil.test/\\evil.test", "//evil.test",
     "javascript:alert(1)", "https://evil.test"],
)  # fmt: skip
def test_assess_and_ignore_never_redirect_off_site(
    referer: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    _before(factory, unit_id)
    login_as("pm")
    token = csrf(client)
    for path in ("ignore", "assess"):
        resp = client.post(
            f"/units/{unit_id}/{path}",
            data={"csrf_token": token},
            headers={"referer": referer},
        )
        location = resp.headers["location"]
        assert location.startswith("/") and not location.startswith(("//", "/\\")), location


def test_pressing_assess_many_times_queues_one_job(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    _before(factory, unit_id)
    login_as("pm")
    token = csrf(client)
    for _ in range(10):
        client.post(f"/units/{unit_id}/assess", data={"then": "issues", "csrf_token": token})
    assert _jobs(factory) == 1


# --- the daily summary by other routes ----------------------------------------------------------


@pytest.mark.parametrize("role", ["pm", "field_inspector", "asset_manager", "qa_reviewer",
                                  "leasing"])  # fmt: skip
def test_no_page_a_non_admin_can_open_carries_the_daily_summary(
    role: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory)
    with factory() as s:
        s.add(DailySummary(run_date=date(2026, 12, 7), highlights=CANARY, body=CANARY + "\n"))
        s.commit()
    login_as(role)
    urls = [
        "/", "/?page=2", "/?stage=assessed", "/?pm=none", "/?at_risk=true", "/?summary=1",
        "/leasing", "/upload", f"/upload?unit_id={unit_id}", f"/units/{unit_id}",
        f"/units/{unit_id}/issues", f"/units/{unit_id}/_audit", f"/units/{unit_id}/_jobs",
        "/admin/outbox", "/admin/settings", "/jobs", "/approvals", "/pos",
    ]  # fmt: skip
    for url in urls:
        assert CANARY not in client.get(url).text, url
        assert CANARY not in client.get(url, headers={"HX-Request": "true"}).text, url
    for url in ("/admin/outbox", "/jobs"):
        assert client.get(url).status_code == 403, url


def test_losing_the_admin_role_hides_the_summary_on_the_next_request(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        s.add(DailySummary(run_date=date(2026, 12, 7), highlights="h", body=CANARY + "\n"))
        s.commit()
    user = login_as("pm", "admin")
    assert CANARY in client.get("/").text
    with factory() as s:
        row = s.get(User, user.id)
        assert row is not None
        row.roles = ["pm"]
        s.commit()
    assert CANARY not in client.get("/").text


# --- the activity log ---------------------------------------------------------------------------


def test_a_long_note_does_not_push_the_rooms_out_of_the_audit_line(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """FINDING: the audit line is cut at 160 characters with keys in alphabetical order, so a
    note longer than about 100 characters hides which rooms were ticked."""
    unit_id = _unit(factory)
    login_as("pm")
    client.post(
        f"/units/{unit_id}/ignore",
        data={"note": "n" * 200, "room": "Bath 1", "category": "paint",
              "csrf_token": csrf(client)},
    )  # fmt: skip
    with factory() as s:
        row = s.scalars(select(Activity).where(Activity.action == "ignore_list_changed")).one()
        assert row.detail["rooms"] == ["Bath 1"]  # stored in full
    line = client.get(f"/units/{unit_id}/_audit").text
    assert "Bath 1" in line


# --- buttons ------------------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="open QA finding: Reload links to the POST-only upload URL")
def test_the_result_page_assess_error_does_not_link_back_to_the_post_only_upload_url(
    app: FastAPI, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """FINDING (no-JS only): "Assess the unit" on the upload result page is posted from the
    ``/units/{id}/media?csrf_token=...`` address. If the run is refused with 409, the error page's
    "Reload" link is that address, token included, and opening it is a 405."""
    unit_id = _unit(factory, "draft")
    login_as("pm")
    token = csrf(client)
    shown = post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=token, htmx=False)
    assert "Assess the unit" in shown.text
    with factory() as s:  # someone else moved the unit on meanwhile
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.stage = "approved"
        s.commit()
    result_url = f"http://testserver/units/{unit_id}/media?csrf_token={token}"
    refused = client.post(
        f"/units/{unit_id}/assess",
        data={"then": "issues", "csrf_token": token},
        headers={"referer": result_url},
    )
    assert refused.status_code == 409
    assert "/media?csrf_token=" not in refused.text


@pytest.mark.parametrize("stage", ["planned", "in_progress", "qa_review"])
def test_no_assess_button_on_the_result_page_outside_draft_and_assessed(
    stage: str, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _unit(factory, stage)
    _before(factory, unit_id)
    login_as("pm")
    shown = post_upload(
        client, unit_id, [("a.jpg", jpeg(3))], csrf=csrf(client), htmx=False, phase="after"
    )
    assert shown.status_code == 200
    assert "Assess the unit" not in shown.text and "assess-form" not in shown.text


def test_another_units_before_file_does_not_offer_assess(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    mine = _unit(factory, "draft")
    other = _unit(factory, "draft", code="U-ADV-2")
    _before(factory, other)
    login_as("pm")
    html = client.get(f"/upload?unit_id={mine}").text
    tag = re.search(r'<button[^>]*id="assess-send"[^>]*>', html)
    assert tag and " hidden" in tag.group(0)


# --- saving the list from a form that has no note -----------------------------------------------


def test_a_save_from_a_form_without_the_note_field_keeps_the_note(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """FINDING (hardening): a tab opened before this change (or any client that omits ``note``)
    silently clears the stored note, because "absent" and "emptied" are the same value."""
    unit_id = _unit(factory)
    login_as("pm")
    token = csrf(client)
    client.post(f"/units/{unit_id}/ignore", data={"note": "cabinets stay", "csrf_token": token})
    client.post(f"/units/{unit_id}/ignore", data={"category": "paint", "csrf_token": token})
    assert _get(factory, unit_id).ignore_note == "cabinets stay"
