# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: forms, error pages and HTMX fragments as a person meets them: do they say what is
wrong in plain words, leak nothing, and keep what the person typed?
"""

import re
from typing import Any

import pytest
import test_p3rc_fweb_support  # noqa: F401  # first: it puts tests/web on sys.path
from qa_support import seed_qa
from sqlalchemy import select
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
)

from reno_agents.db.models import Issue, Job, Unit

HX = {"HX-Request": "true"}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _assessed_issue(env: Env) -> tuple[str, str]:
    with env.factory() as s:
        unit = Unit(code="FRM-1", label="Forms", stage="assessed")
        s.add(unit)
        s.flush()
        issue = Issue(
            unit_id=unit.id, room="Kitchen", category="paint", description="Original words",
            severity="minor", confidence=0.9, source="assessor",
        )  # fmt: skip
        s.add(issue)
        s.commit()
        made = unit.id, issue.id
    env.seat()
    return made


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-8: a failed HTMX issue edit is answered with the stored card: the typed text is lost",
)
def test_an_htmx_issue_edit_with_a_bad_value_is_a_422_card_and_keeps_what_was_typed(
    env: Env,
) -> None:
    """P3RC-FWEB-8: the failed edit is answered with the *stored* card, so the new description the
    person just typed is gone from the form."""
    pm = env.browser(env.user("pm"))
    unit_id, issue_id = _assessed_issue(env)
    resp = pm.post(
        f"/units/{unit_id}/issues/{issue_id}/edit",
        {
            "description": "My careful new description",
            "severity": "minor",
            "confirmed_quantity": "-5",
        },
        headers=HX,
    )
    assert resp.status_code == 422
    assert 'role="alert"' in resp.text or "alert" in resp.text
    assert "My careful new description" in resp.text, "the typed description was lost"
    assert env.bad == []


def test_an_htmx_issue_edit_that_succeeds_returns_the_card_with_the_new_words(env: Env) -> None:
    pm = env.browser(env.user("pm"))
    unit_id, issue_id = _assessed_issue(env)
    resp = pm.post(
        f"/units/{unit_id}/issues/{issue_id}/edit", {"description": "New words"}, headers=HX
    )
    assert resp.status_code == 200 and "New words" in resp.text
    assert "<html" not in resp.text  # a fragment, not a page


def test_a_stale_issue_edit_is_a_409_fragment_not_a_page_when_htmx(env: Env) -> None:
    pm = env.browser(env.user("pm"))
    unit_id, issue_id = _assessed_issue(env)
    resp = pm.post(
        f"/units/{unit_id}/issues/{issue_id}/edit",
        {"description": "x", "seen": "0" * 16},
        headers=HX,
    )
    assert resp.status_code == 409
    assert "<html" not in resp.text and "Reload" in resp.text


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-5: a stale edit/remove of a removed issue shows the raw issue id under 'Check what you entered'",
)
def test_editing_or_removing_a_removed_issue_does_not_show_a_database_id(env: Env) -> None:
    """P3RC-FWEB-5: the second tab's click is answered "Check what you entered" plus the raw id."""
    pm = env.browser(env.user("pm"))
    unit_id, issue_id = _assessed_issue(env)
    removal = {"reason": "duplicate"}
    assert pm.post(f"/units/{unit_id}/issues/{issue_id}/remove", removal).status_code == 303
    for path in (
        f"/units/{unit_id}/issues/{issue_id}/edit",
        f"/units/{unit_id}/issues/{issue_id}/remove",
    ):
        resp = pm.post(path, {"description": "again"})
        assert resp.status_code in (404, 409, 422)
        assert not UUID.search(resp.text), "a database id is shown to the person"
        assert "Check what you entered" not in resp.text, "a stale click is not a typing mistake"


def test_the_create_unit_form_keeps_what_was_typed_on_a_422(env: Env) -> None:
    pm = env.browser(env.user("pm"))
    assert pm.post("/units", {"code": "KEEP-1", "label": "first"}).status_code == 303
    resp = pm.post("/units", {"code": "KEEP-1", "label": "My typed label"})
    assert resp.status_code == 422
    assert "My typed label" in resp.text and "already exists" in resp.text


def test_the_login_form_keeps_the_email_and_never_says_which_half_was_wrong(env: Env) -> None:
    user = env.user("pm")
    b = env.browser()
    known = b.login(user.email, "wrong password!!")
    unknown = b.login("nobody@example.com", "wrong password!!")
    assert known.status_code == unknown.status_code == 401
    assert user.email in known.text

    def msg(r: object) -> str:
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text.split("<main")[1]))  # type: ignore[attr-defined]
        return text.replace(user.email, "EMAIL").replace("nobody@example.com", "EMAIL")

    assert msg(known) == msg(unknown)


@pytest.mark.parametrize(
    "form",
    [
        {"code": "", "label": "x"},
        {"code": "x" * 500, "label": "x"},
        {"code": "<script>alert(1)</script>", "label": "x"},
        {"code": "A B", "label": ""},
        {"code": "ok-1", "label": "x" * 5000},
        {"code": "line\nbreak", "label": "x"},
        {"code": "../../etc/passwd", "label": "x"},
    ],
)
def test_the_create_unit_form_never_500s_and_escapes(env: Env, form: dict[str, str]) -> None:
    pm = env.browser(env.user("pm"))
    resp = pm.post("/units", form)
    assert resp.status_code in (303, 422), resp.status_code
    assert "<script>alert(1)</script>" not in resp.text
    assert env.bad == []


def test_a_hostile_unit_code_that_is_accepted_stays_safe_in_the_bundle_and_pdf_names(
    env: Env,
) -> None:
    pm = env.browser(env.user("pm"))
    qa = env.browser(env.user("qa_reviewer"))
    made = None
    for code in ('A"B', "A;B", "A/B", "A\\B", "Ünit-é", "A B", "A,B", "A%0d%0aX: y"):
        resp = pm.post("/units", {"code": code, "label": "hostile"})
        if resp.status_code != 303:
            continue
        unit_id = resp.headers["location"].rsplit("/", 1)[-1]
        world = seed_qa(env.factory, unit_id, pm_user_id=None)
        env.seat()
        for suffix in ("pdf", "bundle.zip"):
            r = qa.get(f"/units/{unit_id}/qa/{world.report_id}/{suffix}")
            assert r.status_code == 200, (code, suffix, r.status_code)
            disposition = r.headers.get("content-disposition", "")
            assert "\n" not in disposition and "\r" not in disposition
            fname = re.search(r'filename="([^"]*)"', disposition)
            if fname:
                assert not any(c in fname.group(1) for c in '"/\\;\r\n'), (code, disposition)
        made = code
    assert made is not None
    assert env.bad == []


def test_the_job_status_fragment_stops_polling_when_nothing_is_running(env: Env) -> None:
    pm = env.browser(env.user("pm"))
    unit_id, _ = _assessed_issue(env)
    quiet = pm.get(f"/units/{unit_id}/_jobs", headers=HX)
    assert quiet.status_code == 200 and "every 3s" not in quiet.text
    with env.factory() as s:
        s.add(Job(kind="plan_unit", unit_id=unit_id, status="queued", payload={}))
        s.commit()
    busy = pm.get(f"/units/{unit_id}/_jobs", headers=HX)
    assert "every 3s" in busy.text


def test_a_failed_job_shows_its_error_to_admins_only(env: Env) -> None:
    pm = env.browser(env.user("pm"))
    adm = env.browser(env.user("admin"))
    unit_id, _ = _assessed_issue(env)
    with env.factory() as s:
        s.add(
            Job(
                kind="plan_unit", unit_id=unit_id, status="failed", payload={},
                error="ValueError: secret internal detail /srv/app/x.py",
            )
        )  # fmt: skip
        s.commit()
    page = pm.get(f"/units/{unit_id}/_jobs", headers=HX)
    assert "secret internal detail" not in page.text
    assert "/srv/app" not in page.text
    assert "secret internal detail" in adm.get("/jobs?status=failed").text


def test_every_error_status_is_a_page_with_the_security_headers_and_no_stack(env: Env) -> None:
    fi = env.browser(env.user("field_inspector"))
    probes: list[Any] = [
        fi.get("/nope"),
        fi.get("/units/nope"),
        fi.get("/admin/users"),
        fi.client.post("/units", data={"code": "x", "label": "y"}),  # no CSRF token
        fi.client.request("PUT", "/units"),
        fi.client.request("DELETE", "/login"),
        fi.get("/units/%00"),
        fi.get("/units/" + "a" * 3000),
        fi.get("/static/../../etc/passwd"),
        fi.get("/static/%2e%2e/%2e%2e/etc/passwd"),
    ]
    for resp in probes:
        assert resp.status_code in (303, 400, 403, 404, 405, 422), (
            resp.request.url,
            resp.status_code,
        )
        assert "Traceback" not in resp.text and "/Users/" not in resp.text
    assert env.bad == []


def test_changing_an_issues_room_on_a_planned_unit_moves_its_scope_lines_too(env: Env) -> None:
    """M11: completion (after media per room) and QA (batches per room) read the line's room."""
    from plan_support import make_planned_unit

    from reno_agents.db.models import ScopeLine

    pm = env.user("pm")
    planned = make_planned_unit(env.factory, env.settings, pm_user_id=pm.id, code="RM-1")
    b = env.browser(pm)
    with env.factory() as s:
        line = s.get(ScopeLine, planned.lines["paint"])
        assert line is not None and line.issue_id
        issue_id, old_room = line.issue_id, line.room
        siblings = [
            ln.id for ln in s.scalars(select(ScopeLine).where(ScopeLine.issue_id == issue_id))
        ]
    assert old_room != "Bath 1"
    resp = b.post(f"/units/{planned.unit_id}/issues/{issue_id}/edit", {"room": "Bath 1"})
    assert resp.status_code == 303, resp.text[:300]
    with env.factory() as s:
        rooms = {s.get(ScopeLine, i).room for i in siblings}  # type: ignore[union-attr]
        assert rooms == {"Bath 1"}, rooms
    # a room the catalogue does not know is stored in its normalised form, never raw script text
    resp = b.post(f"/units/{planned.unit_id}/issues/{issue_id}/edit", {"room": "<b>Attic</b>"})
    assert resp.status_code in (303, 422)
    assert "<b>Attic</b>" not in b.get(f"/units/{planned.unit_id}/issues").text
