"""Issue review routes (Task 9): edit, remove, add, and the assessor / planner enqueue."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import utcnow
from reno_agents.db.models import (
    Activity,
    Issue,
    IssueEvidence,
    Job,
    Media,
    MediaFrame,
    Unit,
)
from reno_agents.domain.enums import Stage

URL = "/units/{unit}/issues"


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


def _make_unit(factory: sessionmaker[Session], stage: str, code: str = "U-ISS-1") -> str:
    with factory() as s:
        unit = Unit(code=code, label="Issue unit", stage=stage)
        s.add(unit)
        s.commit()
        return unit.id


def _issue(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    description: str = "Cracked tile",
    needs_review: bool = False,
    confidence: float = 0.9,
) -> str:
    with factory() as s:
        issue = Issue(
            unit_id=unit_id, room="Kitchen", category="flooring", description=description,
            severity="moderate", confidence=confidence, needs_review=needs_review,
            source="assessor",
        )  # fmt: skip
        s.add(issue)
        s.commit()
        return issue.id


def _before_media(factory: sessionmaker[Session], unit_id: str) -> None:
    with factory() as s:
        s.add(
            Media(
                unit_id=unit_id, phase="before", room="Kitchen", kind="photo", mime="image/jpeg",
                storage_key=f"{unit_id}/x.jpg", sha256="a" * 64, bytes=10,
            )
        )  # fmt: skip
        s.commit()


@pytest.fixture
def assessed(factory: sessionmaker[Session]) -> str:
    return _make_unit(factory, Stage.ASSESSED.value)


def _post(client: TestClient, path: str, data: dict[str, str], *, htmx: bool = False) -> object:
    headers = {"HX-Request": "true"} if htmx else {}
    return client.post(path, data={**data, "csrf_token": csrf(client)}, headers=headers)


# --- the page ---------------------------------------------------------------------------------


def test_issue_page_lists_issues_and_tags_low_confidence(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    _issue(factory, assessed, description="Cracked tile")
    _issue(factory, assessed, description="Stained ceiling", needs_review=True, confidence=0.3)
    login_as("field_inspector")
    page = client.get(URL.format(unit=assessed))
    assert page.status_code == 200
    assert "Cracked tile" in page.text and "Stained ceiling" in page.text
    assert page.text.count("needs a human look") == 1
    assert "uploads.css" in page.text


def test_issue_page_hides_removed_issues_and_escapes_text(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    _issue(factory, assessed, description="<script>alert(1)</script>")
    with factory() as s:
        s.add(
            Issue(
                unit_id=assessed, room="Bath 1", category="paint", description="Gone issue",
                severity="minor", confidence=0.9, source="assessor", removed=True,
            )
        )  # fmt: skip
        s.commit()
    login_as("pm")
    text = client.get(URL.format(unit=assessed)).text
    assert "<script>alert" not in text and "&lt;script&gt;" in text
    # A removed issue is not in the review list; it is only under "Left out".
    live, left_out = text.split('<details class="card left-out"')
    assert "Gone issue" not in live and "Gone issue" in left_out


# --- edit, remove, add --------------------------------------------------------------------------


def test_edit_changes_the_issue_and_marks_the_editor(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    user = login_as("field_inspector")
    resp = _post(
        client,
        f"/units/{assessed}/issues/{issue_id}/edit",
        {
            "description": "Cracked tile, two pieces", "severity": "major", "room": "Bath 1",
            "confirmed_quantity": "12.5", "quantity_unit": "sq_ft",
        },
    )  # fmt: skip
    assert resp.status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None
        assert issue.description == "Cracked tile, two pieces" and issue.severity == "major"
        assert issue.room == "Bath 1" and issue.confirmed_quantity == Decimal("12.50")
        assert issue.edited_by == user.id


def test_edit_over_htmx_returns_the_card_again(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    resp = _post(
        client, f"/units/{assessed}/issues/{issue_id}/edit", {"description": "New text"}, htmx=True
    )
    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert "New text" in resp.text  # type: ignore[attr-defined]
    assert "<html" not in resp.text  # type: ignore[attr-defined]


def test_edit_with_a_bad_value_is_422_and_keeps_the_card(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    resp = _post(
        client,
        f"/units/{assessed}/issues/{issue_id}/edit",
        {"confirmed_quantity": "lots", "quantity_unit": "sq_ft"},
        htmx=True,
    )
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert "quantity" in resp.text  # type: ignore[attr-defined]
    assert "Cracked tile" in resp.text  # type: ignore[attr-defined]


@pytest.mark.parametrize("stage", ["approved", "in_progress", "awaiting_am_approval", "draft"])
def test_issue_edit_after_approval_refused_409(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], stage: str
) -> None:
    unit_id = _make_unit(factory, stage)
    issue_id = _issue(factory, unit_id)
    login_as("pm")
    token = csrf(client)
    base = f"/units/{unit_id}/issues"
    edit = client.post(f"{base}/{issue_id}/edit", data={"description": "x", "csrf_token": token})
    remove = client.post(
        f"{base}/{issue_id}/remove", data={"reason": "duplicate", "csrf_token": token}
    )
    add = client.post(
        f"{base}/add",
        data={
            "room": "Kitchen", "category": "paint", "description": "Late find",
            "severity": "minor", "csrf_token": token,
        },
    )  # fmt: skip
    assert (edit.status_code, remove.status_code, add.status_code) == (409, 409, 409)
    assert "assessed or planned" in edit.text
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None and issue.description == "Cracked tile" and not issue.removed
        assert len(s.scalars(select(Issue).where(Issue.unit_id == unit_id)).all()) == 1


def test_remove_marks_the_issue_removed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    resp = _post(client, f"/units/{assessed}/issues/{issue_id}/remove", {"reason": "duplicate"})
    assert resp.status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None and issue.removed
        assert issue.removed_reason == "duplicate" and issue.removed_at is not None
        logged = s.scalars(select(Activity).where(Activity.action == "issue_removed")).one()
        assert logged.detail == {"issue_id": issue_id, "reason": "duplicate"}
    live = client.get(URL.format(unit=assessed)).text.split("Left out (")[0]
    assert "Cracked tile" not in live


def test_add_creates_a_manual_issue(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    user = login_as("field_inspector")
    resp = _post(
        client,
        f"/units/{assessed}/issues/add",
        {
            "room": "living room", "category": "electrical",
            "description": "Dead outlet by the window",
            "severity": "moderate", "confirmed_quantity": "2", "quantity_unit": "each",
        },
    )  # fmt: skip
    assert resp.status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        issue = s.scalars(select(Issue).where(Issue.unit_id == assessed)).one()
        assert (issue.source, issue.room, issue.category) == ("manual", "Living", "electrical")
        assert issue.edited_by == user.id and issue.confirmed_quantity == Decimal("2.00")


def test_add_issue_room_has_a_required_placeholder(
    client: TestClient, login_as: LoginAs, assessed: str
) -> None:
    login_as("pm")
    html = client.get(URL.format(unit=assessed)).text
    assert (
        '<select id="add-room" name="room" required>'
        '<option value="" selected>Choose a room</option>'
    ) in html


def test_add_issue_without_a_room_is_422_and_adds_nothing(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("pm")
    resp = _post(
        client,
        URL.format(unit=assessed) + "/add",
        {"room": "", "category": "paint", "description": "Scuffed wall", "severity": "minor"},
    )
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert "Choose a room" in resp.text  # type: ignore[attr-defined]
    with factory() as s:
        assert list(s.scalars(select(Issue).where(Issue.unit_id == assessed))) == []


def test_add_with_an_unknown_category_is_422(
    client: TestClient, login_as: LoginAs, assessed: str
) -> None:
    login_as("pm")
    resp = _post(
        client,
        f"/units/{assessed}/issues/add",
        {"room": "Kitchen", "category": "magic", "description": "x", "severity": "minor"},
    )
    assert resp.status_code == 422  # type: ignore[attr-defined]


def test_another_units_issue_is_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    other = _make_unit(factory, Stage.ASSESSED.value, code="U-ISS-2")
    foreign = _issue(factory, other, description="Someone else's")
    login_as("pm")
    for action in ("edit", "remove"):
        resp = _post(client, f"/units/{assessed}/issues/{foreign}/{action}", {"description": "x"})
        assert resp.status_code == 404  # type: ignore[attr-defined]
    with factory() as s:
        issue = s.get(Issue, foreign)
        assert issue is not None and issue.description == "Someone else's" and not issue.removed


def test_roles_that_may_not_edit_get_403(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("asset_manager")
    resp = _post(client, f"/units/{assessed}/issues/{issue_id}/remove", {})
    assert resp.status_code == 403  # type: ignore[attr-defined]


# --- assess and plan: enqueue only ---------------------------------------------------------------


@pytest.fixture
def no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("a request reached a model")

    monkeypatch.setattr("reno_agents.agents.runtime.build_model", boom)
    monkeypatch.setattr("reno_agents.agents.assessor.build_model", boom, raising=False)
    monkeypatch.setattr("reno_agents.agents.planner.build_model", boom, raising=False)


@pytest.mark.parametrize("stage", ["draft", "assessed"])
def test_assess_enqueues_only_never_calls_model(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    no_model: None,
    stage: str,
) -> None:
    unit_id = _make_unit(factory, stage)
    _before_media(factory, unit_id)
    user = login_as("field_inspector")
    resp = _post(client, f"/units/{unit_id}/assess", {})
    assert resp.status_code == 303  # type: ignore[attr-defined]
    again = _post(client, f"/units/{unit_id}/assess", {})  # a double tap
    assert again.status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        job = s.scalars(select(Job)).one()
        assert (job.kind, job.unit_id, job.status) == ("assess_unit", unit_id, "queued")
        assert job.payload == {"actor_id": user.id}
        unit = s.get(Unit, unit_id)
        assert unit is not None and unit.stage == stage  # the worker moves the stage, not us


def test_assess_over_htmx_returns_the_job_status(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], no_model: None
) -> None:
    unit_id = _make_unit(factory, "draft")
    _before_media(factory, unit_id)
    login_as("pm")
    resp = _post(client, f"/units/{unit_id}/assess", {}, htmx=True)
    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert 'hx-trigger="every 3s"' in resp.text  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("then", "landing"),
    [("issues", "/units/{id}/issues"), ("", "/units/{id}"), ("https://evil.test", "/units/{id}")],
)
def test_assess_can_open_the_issues_page_afterwards(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    no_model: None,
    then: str,
    landing: str,
) -> None:
    """The upload page's "Assess the unit". ``then`` is a fixed word, never a URL to follow."""
    unit_id = _make_unit(factory, "draft")
    _before_media(factory, unit_id)
    login_as("field_inspector")
    resp = _post(client, f"/units/{unit_id}/assess", {"then": then[:10]})
    assert resp.status_code == 303  # type: ignore[attr-defined]
    assert resp.headers["location"] == landing.format(id=unit_id)  # type: ignore[attr-defined]


def test_assess_needs_before_media_and_a_stage_that_allows_it(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], no_model: None
) -> None:
    empty = _make_unit(factory, "draft")
    approved = _make_unit(factory, "approved", code="U-ISS-9")
    _before_media(factory, approved)
    login_as("pm")
    assert _post(client, f"/units/{empty}/assess", {}).status_code == 422  # type: ignore[attr-defined]
    assert _post(client, f"/units/{approved}/assess", {}).status_code == 409  # type: ignore[attr-defined]
    with factory() as s:
        assert s.scalars(select(Job)).all() == []


def test_plan_enqueues_only_for_the_pm(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    assessed: str,
    no_model: None,
    make_user: Callable[..., object],
) -> None:
    login_as("field_inspector")
    assert _post(client, f"/units/{assessed}/plan", {}).status_code == 403  # type: ignore[attr-defined]
    with TestClient(client.app, follow_redirects=False) as other:
        login_as("pm", on=other)
        resp = _post(other, f"/units/{assessed}/plan", {})
        assert resp.status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        job = s.scalars(select(Job)).one()
        assert (job.kind, job.unit_id) == ("plan_unit", assessed)


def test_plan_from_a_stage_that_cannot_plan_is_409(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], no_model: None
) -> None:
    draft = _make_unit(factory, "draft")
    login_as("pm")
    assert _post(client, f"/units/{draft}/plan", {}).status_code == 409  # type: ignore[attr-defined]


def test_page_buttons_follow_the_stage_and_role(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("field_inspector")
    html = client.get(URL.format(unit=assessed)).text
    assert f"/units/{assessed}/assess" in html and f"/units/{assessed}/plan" not in html
    assert re.search(r'name="csrf_token"', html)


def test_an_edit_from_a_stale_tab_is_409_and_keeps_the_newer_edit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    page = client.get(URL.format(unit=assessed)).text
    seen = re.search(r'name="seen" value="([0-9a-f]+)"', page)
    assert seen
    url = f"/units/{assessed}/issues/{issue_id}/edit"
    first = client.post(
        url,
        data={"description": "Corrected by A", "seen": seen.group(1), "csrf_token": csrf(client)},
    )
    assert first.status_code == 303
    stale = client.post(
        url,
        data={"description": "Cracked tile", "severity": "major", "seen": seen.group(1),
              "csrf_token": csrf(client)},
    )  # fmt: skip
    assert stale.status_code == 409 and "changed by someone else" in stale.text
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None
        assert issue.description == "Corrected by A" and issue.severity == "moderate"


def test_two_edits_in_a_row_from_the_returned_card_both_succeed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    url = f"/units/{assessed}/issues/{issue_id}/edit"
    seen = re.search(r'name="seen" value="([0-9a-f]+)"', client.get(URL.format(unit=assessed)).text)
    assert seen
    data = {"description": "One", "confirmed_quantity": "12.5", "quantity_unit": "sq_ft"}
    first = client.post(
        url, data={**data, "seen": seen.group(1), "csrf_token": csrf(client)},
        headers={"HX-Request": "true"},
    )  # fmt: skip
    assert first.status_code == 200
    again = re.search(r'name="seen" value="([0-9a-f]+)"', first.text)
    assert again
    second = client.post(
        url, data={**data, "description": "Two", "seen": again.group(1), "csrf_token": csrf(client)}
    )
    assert second.status_code == 303  # not a false "changed by someone else"


# --- cost limits (H2/M4): a unit too large for one run is refused with a plain 422 ---------------


def test_assess_is_refused_when_the_unit_needs_too_many_model_batches(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    no_model: None,
    web_settings: object,
) -> None:

    unit_id = _make_unit(factory, "draft")
    _before_media(factory, unit_id)
    login_as("pm")
    settings = client.app.state.settings  # type: ignore[attr-defined]
    settings.batch_max_items = 1  # one file per batch ...
    settings.max_batches_per_run = 0  # ... and no batch allowed
    resp = _post(client, f"/units/{unit_id}/assess", {})
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert "RENO_MAX_BATCHES_PER_RUN" in resp.text  # type: ignore[attr-defined]
    with factory() as s:
        assert s.scalars(select(Job)).all() == []


def test_the_201st_issue_is_refused_with_a_422(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    assessed: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.services import assessment

    monkeypatch.setattr(assessment, "MAX_ISSUES_PER_UNIT", 2)
    _issue(factory, assessed)
    _issue(factory, assessed, description="Chipped sink")
    login_as("pm")
    resp = _post(
        client,
        f"/units/{assessed}/issues/add",
        {"room": "Kitchen", "category": "paint", "description": "one more", "severity": "minor"},
    )
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert "limit" in resp.text  # type: ignore[attr-defined]
    with factory() as s:
        assert len(s.scalars(select(Issue).where(Issue.unit_id == assessed)).all()) == 2


def test_upload_button_says_add_more_images_once_there_is_media(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("pm")
    html = client.get(URL.format(unit=assessed)).text
    assert ">Upload images<" in html and ">Add more images<" not in html
    _before_media(factory, assessed)
    html = client.get(URL.format(unit=assessed)).text
    assert ">Add more images<" in html and ">Upload images<" not in html


# --- removal reasons, Left out and the ignore list (user testing batch 2) ------------------------


def _left_out(page: str) -> str:
    return page.split('<details class="card left-out"')[1].split("</details>")[0]


def _stored(factory: sessionmaker[Session], issue_id: str) -> Issue:
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None
        return issue


@pytest.mark.parametrize(
    "data",
    [{}, {"reason": ""}, {"reason": "because"}, {"reason": "ignore_list"}, {"reason": "other"}],
)
def test_remove_without_a_valid_reason_is_refused(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    assessed: str,
    data: dict[str, str],
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    path = f"/units/{assessed}/issues/{issue_id}/remove"
    for htmx in (False, True):
        resp = _post(client, path, data, htmx=htmx)
        assert resp.status_code == 422  # type: ignore[attr-defined]
    assert not _stored(factory, issue_id).removed


def test_remove_other_needs_a_note_and_the_card_says_so(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    path = f"/units/{assessed}/issues/{issue_id}/remove"
    resp = _post(client, path, {"reason": "other", "note": "  "}, htmx=True)
    assert resp.status_code == 422  # type: ignore[attr-defined]
    body = resp.text  # type: ignore[attr-defined]
    assert f'id="issue-{issue_id}"' in body and "<details open>" in body
    assert 'role="alert"' in body and "note" in body
    assert re.search(r'value="other"[^>]* checked', body)
    # 200 characters with a line break arrive as 201 (CRLF) and still fit.
    note = "x" * 100 + "\r\n" + "y" * 99
    assert _post(client, path, {"reason": "other", "note": note}).status_code == 303  # type: ignore[attr-defined]
    assert _stored(factory, issue_id).removed_note == "x" * 100 + " " + "y" * 99


def test_remove_note_over_the_limit_is_refused(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    path = f"/units/{assessed}/issues/{issue_id}/remove"
    for note in ("x" * 201, "x" * 5000):
        resp = _post(client, path, {"reason": "other", "note": note}, htmx=True)
        assert resp.status_code == 422  # type: ignore[attr-defined]
    assert not _stored(factory, issue_id).removed


def test_the_card_offers_every_reason_a_person_may_give(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    _issue(factory, assessed)
    login_as("pm")
    page = client.get(URL.format(unit=assessed)).text
    offered = re.findall(r'<input type="radio" name="reason" value="([a-z_]+)"', page)
    assert offered == [
        "not_an_issue", "duplicate", "not_unit", "out_of_scope", "already_fixed", "other",
    ]  # fmt: skip
    assert 'name="note"' in page and 'maxlength="200"' in page
    assert "hx-confirm" not in page


def test_remove_with_reason_shows_in_left_out(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    name = login_as("pm").display_name
    assert "Left out (" not in client.get(URL.format(unit=assessed)).text
    _post(
        client,
        f"/units/{assessed}/issues/{issue_id}/remove",
        {"reason": "other", "note": "<b>landlord</b>"},
    )
    page = client.get(URL.format(unit=assessed)).text
    assert "Left out (1)" in page
    section = _left_out(page)
    assert "Cracked tile" in section and "Kitchen" in section and "Other" in section
    assert "&lt;b&gt;landlord&lt;/b&gt;" in section and "<b>landlord" not in page
    assert name in section and re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d", section)


def test_left_out_names_the_ignore_list_and_old_removals(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    listed = _issue(factory, assessed, description="Old oven")
    old = _issue(factory, assessed, description="Removed long ago")
    with factory() as s:
        one, two = s.get(Issue, listed), s.get(Issue, old)
        assert one is not None and two is not None
        one.removed, one.removed_reason, one.removed_at = True, "ignore_list", utcnow()
        two.removed = True  # before batch 2: no reason, no time
        s.commit()
    login_as("field_inspector")
    section = _left_out(client.get(URL.format(unit=assessed)).text)
    assert "Ignore list" in section and "No reason recorded" in section
    assert section.index("Old oven") < section.index("Removed long ago")


def test_safety_tag_on_card(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue_id = _issue(factory, assessed)
    login_as("pm")
    assert "On the ignore list" not in client.get(URL.format(unit=assessed)).text
    with factory() as s:
        issue = s.get(Issue, issue_id)
        assert issue is not None
        issue.kept_despite_ignore = True
        s.commit()
    assert "On the ignore list, kept: safety" in client.get(URL.format(unit=assessed)).text


def _ignore_post(
    client: TestClient, unit_id: str, data: dict[str, Any], referer: str | None = None
) -> Any:
    headers = {"referer": referer} if referer else {}
    return client.post(
        f"/units/{unit_id}/ignore", data={**data, "csrf_token": csrf(client)}, headers=headers
    )


def _lists(factory: sessionmaker[Session], unit_id: str) -> tuple[list[str], list[str]]:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.ignore_categories, unit.ignore_rooms


def test_ignore_form_saves_and_redirects(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("field_inspector")
    resp = _ignore_post(client, assessed, {"category": ["appliance"], "room": ["Bath 2"]})
    assert resp.status_code == 303
    assert resp.headers["location"] == URL.format(unit=assessed)
    assert _lists(factory, assessed) == (["appliance"], ["Bath 2"])
    page = client.get(URL.format(unit=assessed)).text
    assert re.search(r'name="category" value="appliance"[^>]* checked', page)
    assert re.search(r'name="room" value="Bath 2"[^>]* checked', page)
    assert not re.search(r'name="category" value="paint"[^>]* checked', page)
    with factory() as s:
        logged = s.scalars(select(Activity).where(Activity.action == "ignore_list_changed")).one()
        assert logged.detail == {"categories": ["appliance"], "rooms": ["Bath 2"]}
    # Back to the page the form was on; nothing ticked clears the list.
    upload = f"/upload?unit_id={assessed}"
    resp = _ignore_post(client, assessed, {}, referer=f"http://testserver{upload}")
    assert resp.headers["location"] == upload
    assert _lists(factory, assessed) == ([], [])


@pytest.mark.parametrize(
    "data",
    [{"category": ["boats"]}, {"room": ["Garage"]}, {"category": ["paint"] * 60}],
)
def test_ignore_form_refuses_unknown_values(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    assessed: str,
    data: dict[str, Any],
) -> None:
    login_as("pm")
    assert _ignore_post(client, assessed, data).status_code == 422
    assert _lists(factory, assessed) == ([], [])


def test_ignore_form_refused_when_planned(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _make_unit(factory, Stage.PLANNED.value)
    login_as("pm")
    assert _ignore_post(client, unit_id, {"category": ["paint"]}).status_code == 409
    assert _lists(factory, unit_id) == ([], [])
    page = client.get(URL.format(unit=unit_id)).text
    assert f'action="/units/{unit_id}/ignore"' not in page


def test_ignore_form_needs_a_csrf_token_and_a_known_unit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("pm")
    assert client.post(f"/units/{assessed}/ignore", data={"category": "paint"}).status_code == 403
    assert _ignore_post(client, "nope", {}).status_code == 404
    assert _lists(factory, assessed) == ([], [])


@pytest.mark.parametrize(
    "stage, shown",
    [("draft", True), ("assessed", True), ("planned", False), ("approved", False),
     ("ready_to_lease", False)],
)  # fmt: skip
def test_ignore_form_on_upload_page_only_in_draft_or_assessed(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    stage: str,
    shown: bool,
) -> None:
    unit_id = _make_unit(factory, stage)
    login_as("field_inspector")
    page = client.get(f"/upload?unit_id={unit_id}").text
    assert (f'action="/units/{unit_id}/ignore"' in page) is shown
    assert "Not being renovated" not in client.get("/upload").text


def _note_of(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.ignore_note


def test_ignore_form_saves_the_written_note_and_shows_it_escaped(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("field_inspector")
    typed = "Cabinets stay\r\n</textarea><script>x()</script>"
    assert _ignore_post(client, assessed, {"note": typed}).status_code == 303
    assert _note_of(factory, assessed) == "Cabinets stay </textarea><script>x()</script>"
    for url in (URL.format(unit=assessed), f"/upload?unit_id={assessed}"):
        page = client.get(url).text
        assert "Anything else not being renovated?" in page
        assert "<script>x()</script>" not in page and "&lt;/textarea&gt;&lt;script&gt;" in page
        assert 'maxlength="500"' in page
    with factory() as s:
        logged = s.scalars(select(Activity).where(Activity.action == "ignore_list_changed")).one()
        assert logged.detail["written_note"] == _note_of(factory, assessed)
    emptied = {"note": "", "note_shown": "1"}  # as the form sends an emptied box
    assert _ignore_post(client, assessed, emptied).status_code == 303
    assert _note_of(factory, assessed) == ""


def test_ignore_form_refuses_a_note_that_is_too_long(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("pm")
    assert _ignore_post(client, assessed, {"note": "x" * 501}).status_code == 422
    assert _note_of(factory, assessed) == ""


def test_the_note_is_shown_once_the_list_can_no_longer_be_changed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = _make_unit(factory, Stage.PLANNED.value)
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.ignore_note = "Floors are staying"
        s.commit()
    login_as("pm")
    assert "Not being renovated: Floors are staying" in client.get(URL.format(unit=unit_id)).text


# --- boxes on cards and the photo picker on Add issue -----------------------------------------


def _photo(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    phase: str = "before",
    kind: str = "photo",
    n: int = 0,
) -> str:
    with factory() as s:
        media = Media(
            unit_id=unit_id, phase=phase, room="Kitchen", kind=kind,
            mime="video/mp4" if kind == "video" else "image/jpeg",
            storage_key=f"{unit_id}/p{n}-{phase}-{kind}.jpg", sha256=uuid4().hex * 2, bytes=10,
            created_at=datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=n),
        )  # fmt: skip
        s.add(media)
        s.commit()
        return media.id


def _review_list(text: str) -> str:
    """The page above the Add issue form (the form has its own, empty, box layer)."""
    return text.split('class="add-issue')[0]


def _evidence_for(
    factory: sessionmaker[Session],
    issue_id: str,
    media_id: str,
    *,
    ts: str | None = None,
    box: tuple[float, float, float, float] | None = (0.25, 0.25, 0.5, 0.5),
) -> str:
    with factory() as s:
        ev = IssueEvidence(issue_id=issue_id, media_id=media_id, ts_s=Decimal(ts) if ts else None)
        if box is not None:
            ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2 = box
        s.add(ev)
        s.commit()
        return ev.id


def test_card_shows_a_boxed_thumbnail(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue = _issue(factory, assessed)
    photo = _photo(factory, assessed)
    ev = _evidence_for(factory, issue, photo)
    login_as("pm")
    text = _review_list(client.get(URL.format(unit=assessed)).text)
    assert f'src="/units/{assessed}/media/{photo}/thumb"' in text
    assert text.count('<svg class="box-layer"') == 1
    assert 'x="250" y="250" width="250" height="250"' in text
    link = f"/units/{assessed}/media/{photo}/view?back=issues&amp;ev={ev}"
    assert text.count(f'href="{link}"') == 2  # the thumbnail and the evidence link


def test_card_without_a_box_has_no_thumbnail(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue = _issue(factory, assessed)
    photo = _photo(factory, assessed)
    _evidence_for(factory, issue, photo, box=None)
    login_as("pm")
    text = _review_list(client.get(URL.format(unit=assessed)).text)
    assert 'class="issue-thumb' not in text and '<svg class="box-layer"' not in text
    assert f'href="/units/{assessed}/media/{photo}/view?back=issues"' in text


def test_video_card_thumbnail_is_the_cited_frame_or_nothing(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    issue = _issue(factory, assessed)
    video = _photo(factory, assessed, kind="video")
    ev = _evidence_for(factory, issue, video, ts="4.5")
    login_as("pm")
    assert 'class="issue-thumb' not in client.get(URL.format(unit=assessed)).text
    with factory() as s:
        frame = MediaFrame(media_id=video, ts_s=Decimal("4.5"), storage_key=f"{assessed}/f.jpg")
        s.add(frame)
        s.commit()
        frame_id = frame.id
    text = client.get(URL.format(unit=assessed)).text
    assert f'src="/units/{assessed}/media/{video}/frames/{frame_id}"' in text
    links = re.findall(rf'href="(/units/{assessed}/media/{video}/view\?[^"]*)"', text)
    assert len(links) == 2 and len(set(links)) == 1, links  # thumbnail and evidence link agree
    assert re.search(rf"\?back=issues&amp;t=4\.50*&amp;ev={ev}$", links[0]), links


def test_add_issue_form_offers_before_photos_newest_first(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    old = _photo(factory, assessed, n=1)
    new = _photo(factory, assessed, n=2)
    after = _photo(factory, assessed, phase="after", n=3)
    video = _photo(factory, assessed, kind="video", n=4)
    other = _photo(factory, _make_unit(factory, Stage.ASSESSED.value, "U-OTHER-P"), n=5)
    login_as("pm")
    text = client.get(URL.format(unit=assessed)).text
    offered = re.findall(r'name="photo_id" value="([^"]*)"', text)
    assert offered == ["", new, old]  # "no photo" first, then newest first
    assert after not in offered and video not in offered and other not in offered
    assert f'href="/upload?unit_id={assessed}">Upload more photos</a>' in text
    assert "issue-box.js" in text
    for name in ("box_x1", "box_y1", "box_x2", "box_y2"):
        assert f'type="hidden" name="{name}"' in text


def test_add_issue_form_offers_at_most_60_photos(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    ids = [_photo(factory, assessed, n=n) for n in range(62)]
    login_as("pm")
    text = client.get(URL.format(unit=assessed)).text
    offered = re.findall(r'name="photo_id" value="([^"]+)"', text)
    assert offered == ids[:1:-1]  # the 60 newest


def _add_form(**extra: str) -> dict[str, str]:
    return {
        "room": "Kitchen",
        "category": "paint",
        "description": "Scuffed wall",
        "severity": "minor",
        **extra,
    }


def _added(factory: sessionmaker[Session], unit_id: str) -> list[tuple[Issue, list[IssueEvidence]]]:
    with factory() as s:
        return [
            (i, list(s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id == i.id))))
            for i in s.scalars(select(Issue).where(Issue.unit_id == unit_id))
        ]


def test_add_issue_with_photo_and_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    photo = _photo(factory, assessed)
    login_as("field_inspector")
    resp = _post(
        client,
        URL.format(unit=assessed) + "/add",
        _add_form(photo_id=photo, box_x1="0.1", box_y1="0.2", box_x2="0.3", box_y2="0.4"),
    )
    assert resp.status_code == 303
    [(_issue_row, [ev])] = _added(factory, assessed)
    assert ev.media_id == photo
    assert (ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2) == (0.1, 0.2, 0.3, 0.4)


def test_add_issue_with_photo_and_no_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    """What the form sends without the script, or after "Clear box": four empty fields."""
    photo = _photo(factory, assessed)
    login_as("pm")
    blank = {"box_x1": "", "box_y1": "", "box_x2": "", "box_y2": ""}
    resp = _post(client, URL.format(unit=assessed) + "/add", _add_form(photo_id=photo, **blank))
    assert resp.status_code == 303
    [(_issue_row, [ev])] = _added(factory, assessed)
    assert ev.media_id == photo and ev.box_x1 is None and ev.box_y2 is None


@pytest.mark.parametrize(
    "fields",
    [
        {"box_x1": "0.1", "box_y1": "0.1"},
        {"box_x1": "0.1", "box_y1": "0.1", "box_x2": "1.5", "box_y2": "0.4"},
        {"box_x1": "nan", "box_y1": "0.1", "box_x2": "0.2", "box_y2": "0.4"},
        {"box_x1": "inf", "box_y1": "0.1", "box_x2": "0.2", "box_y2": "0.4"},
        {"box_x1": "left", "box_y1": "0.1", "box_x2": "0.2", "box_y2": "0.4"},
        {"box_x1": "0.5", "box_y1": "0.1", "box_x2": "0.2", "box_y2": "0.4"},
        {"box_x1": "0.1", "box_y1": "0.1", "box_x2": "0.1", "box_y2": "0.4"},
        {"box_x1": "0." + "1" * 60, "box_y1": "0.1", "box_x2": "0.2", "box_y2": "0.4"},
    ],
    ids=["two-of-four", "past-the-edge", "nan", "inf", "word", "inverted", "thin", "too-long"],
)
def test_add_issue_refuses_bad_box_fields(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    assessed: str,
    fields: dict[str, str],
) -> None:
    photo = _photo(factory, assessed)
    login_as("pm")
    resp = _post(client, URL.format(unit=assessed) + "/add", _add_form(photo_id=photo, **fields))
    assert resp.status_code == 422
    assert _added(factory, assessed) == []


def test_add_issue_box_without_photo_is_refused(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    login_as("pm")
    resp = _post(
        client,
        URL.format(unit=assessed) + "/add",
        _add_form(box_x1="0.1", box_y1="0.2", box_x2="0.3", box_y2="0.4"),
    )
    assert resp.status_code == 422
    assert _added(factory, assessed) == []


def test_add_issue_photo_from_another_unit_is_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    theirs = _photo(factory, _make_unit(factory, Stage.ASSESSED.value, "U-OTHER-Q"))
    login_as("pm")
    for photo in (theirs, "nope"):
        resp = _post(client, URL.format(unit=assessed) + "/add", _add_form(photo_id=photo))
        assert resp.status_code == 404
    assert _added(factory, assessed) == []


@pytest.mark.parametrize(("phase", "kind"), [("after", "photo"), ("before", "video")])
def test_add_issue_refuses_media_the_picker_does_not_offer(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    assessed: str,
    phase: str,
    kind: str,
) -> None:
    media = _photo(factory, assessed, phase=phase, kind=kind)
    login_as("pm")
    resp = _post(client, URL.format(unit=assessed) + "/add", _add_form(photo_id=media))
    assert resp.status_code == 422
    assert _added(factory, assessed) == []


# --- an issue removed without a page load still shows under "Left out" ------------------------


def test_htmx_remove_updates_left_out_on_the_page(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], assessed: str
) -> None:
    first = _issue(factory, assessed, description="First to go")
    second = _issue(factory, assessed, description="Second to go")
    login_as("pm")
    page = client.get(URL.format(unit=assessed)).text
    assert page.count('<div id="left-out">') == 1  # there to be replaced, even with nothing in it
    assert "Left out (" not in page
    for n, (issue, name) in enumerate(((first, "First to go"), (second, "Second to go")), 1):
        resp = _post(
            client,
            URL.format(unit=assessed) + f"/{issue}/remove",
            {"reason": "duplicate"},
            htmx=True,
        )
        assert resp.status_code == 200
        # The card is replaced by nothing, and the Left out section is swapped in place.
        assert resp.text.strip().startswith('<div id="left-out" hx-swap-oob="true">')
        assert f"Left out ({n})" in resp.text and name in resp.text
        assert "issue-card" not in resp.text


@pytest.mark.parametrize(("stage", "guarded"), [("draft", True), ("planned", False)])
def test_pages_with_the_ignore_form_guard_unsaved_changes(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    stage: str,
    guarded: bool,
) -> None:
    """A run costs money: it must not start while the list has changes nobody saved."""
    unit_id = _make_unit(factory, stage)
    login_as("pm")
    for url in (URL.format(unit=unit_id), f"/upload?unit_id={unit_id}"):
        page = client.get(url).text
        assert ("ignore-guard.js" in page) is guarded, url
        warning = re.search(r"<p[^>]*data-unsaved[^>]*>", page)
        assert (warning is not None) is guarded, url
        assert warning is None or " hidden" in warning.group(0)


def test_every_form_that_starts_an_assessor_run_is_marked_for_the_guard(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    """The run button on both pages and the Retry of a failed assessor run, not the planner's."""
    unit_id = _make_unit(factory, "draft")
    _before_media(factory, unit_id)
    with factory() as s:
        jobs = {
            kind: Job(kind=kind, unit_id=unit_id, status="failed", attempts=3)
            for kind in ("assess_unit", "plan_unit")
        }
        s.add_all(jobs.values())
        s.commit()
        ids = {kind: job.id for kind, job in jobs.items()}
    login_as("admin", "pm")
    issues = client.get(URL.format(unit=unit_id)).text
    for page in (issues, client.get(f"/upload?unit_id={unit_id}").text):
        run = re.search(rf'<form[^>]*action="/units/{unit_id}/assess"[^>]*>', page)
        assert run is not None and "data-assessor-run" in run.group(0)
    status = client.get(f"/units/{unit_id}/_jobs").text
    retry = {
        kind: re.search(rf'<form[^>]*action="/jobs/{job_id}/retry"[^>]*>', status)
        for kind, job_id in ids.items()
    }
    assert all(retry.values()), status
    assert "data-assessor-run" in retry["assess_unit"].group(0)
    assert "data-assessor-run" not in retry["plan_unit"].group(0)
