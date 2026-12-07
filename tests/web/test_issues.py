"""Issue review routes (Task 9): edit, remove, add, and the assessor / planner enqueue."""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import utcnow
from reno_agents.db.models import Activity, Issue, Job, Media, Unit
from reno_agents.domain.enums import Stage

URL = "/units/{unit}/issues"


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
