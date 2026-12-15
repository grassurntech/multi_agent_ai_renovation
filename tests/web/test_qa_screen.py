"""The QA review screen: what it shows, who may decide, re-runs and stale decisions (Task 13)."""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from assign_support import assign, seated
from conftest import LoginAs, csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pdf_text import pdf_text
from qa_support import HOSTILE, QaWorld, make_qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import (
    IssueEvidence,
    Job,
    Media,
    QaReport,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def pm(make_user: Callable[..., User]) -> User:
    return make_user("pm")


@pytest.fixture
def world(factory: sessionmaker[Session], pm: User) -> QaWorld:
    return make_qa_unit(factory, pm_user_id=pm.id)


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


def _decide(client: TestClient, world: QaWorld, **data: str) -> object:
    form = {"report_id": world.report_id, "decision": "pass", "note": "", **data}
    return client.post(
        f"/units/{world.unit_id}/qa/decide", data={**form, "csrf_token": csrf(client)}
    )


_CARD = re.compile(
    r'<div class="qa-figure( is-flagged)?">\s*<dt>([^<]+)</dt>\s*<dd>([^<]+)</dd>(.*?)</div>', re.S
)
_REWORK_ITEM = re.compile(r"<li><strong>([^<]*)</strong>: ([^<]*?) <span")


def _figures(html: str) -> dict[str, tuple[bool, str, bool]]:
    """The latest report's figure cards: ``name -> (is-flagged class, value, has a danger tag)``."""
    latest = html.split('<h2 class="qa-h2">Earlier reports')[0]
    return {
        name: (bool(flagged), value, 'class="tag danger"' in rest)
        for flagged, name, value, rest in _CARD.findall(latest)
    }


def _rework_items(html: str) -> set[str]:
    """The descriptions listed under "Recommended rework"."""
    body = html[html.index(">Recommended rework<") :]
    body = body.split("<form")[0].split('<h2 class="qa-h2">Earlier')[0]
    return {m.group(2) for m in _REWORK_ITEM.finditer(body)}


# --- who sees it ------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["qa_reviewer", "pm", "asset_manager"])
def test_qa_page_roles_that_may_see_it(
    client: TestClient,
    login_as: LoginAs,
    world: QaWorld,
    factory: sessionmaker[Session],
    role: str,
) -> None:
    assign(factory, world.unit_id, login_as(role))
    assert client.get(f"/units/{world.unit_id}/qa").status_code == 200


@pytest.mark.parametrize("role", ["field_inspector", "leasing"])
def test_qa_page_other_roles_403(client: TestClient, login_as: LoginAs, world: QaWorld,
                                 role: str) -> None:  # fmt: skip
    login_as(role)
    assert client.get(f"/units/{world.unit_id}/qa").status_code == 403


def test_unknown_unit_is_404(client: TestClient, login_as: LoginAs) -> None:
    login_as("qa_reviewer")
    assert client.get("/units/no-such-unit/qa").status_code == 404


def test_pm_of_unit_sees_but_cannot_decide_403(
    client: TestClient, factory: sessionmaker[Session], pm: User, world: QaWorld
) -> None:
    assert login(client, pm.email) == 303
    page = client.get(f"/units/{world.unit_id}/qa")
    assert page.status_code == 200
    assert "Decide this report" not in page.text  # no form for someone who can't use it
    assert _decide(client, world).status_code == 403  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "qa_review"


def test_reviewer_who_is_also_the_units_pm_is_refused_by_the_service(
    client: TestClient, factory: sessionmaker[Session], make_user: Callable[..., User]
) -> None:
    both = make_user("pm", "qa_reviewer")
    world = make_qa_unit(factory, pm_user_id=both.id, code="U-QA-BOTH")
    assert login(client, both.email) == 303
    page = client.get(f"/units/{world.unit_id}/qa")
    assert "Decide this report" not in page.text
    assert _decide(client, world, note="fine by me").status_code == 403  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "qa_review"


# --- what the page shows ----------------------------------------------------------------------


def test_page_shows_result_and_the_four_figures(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Flagged" in html
    assert {name: value for name, (_f, value, _t) in _figures(html).items()} == {
        "Scope": "100.00%",
        "Photos": "0.00%",
        "Budget": "5.00%",
        "Timeline": "12.50%",
    }
    assert "Kitchen paint done; the dishwasher is missing." in html


def test_only_stored_flags_mark_a_figure_exactly_at_and_over_the_limit(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, pm: User
) -> None:
    """10.00 is not over the 10% limit, 10.01 is: the flag comes from the stored report."""
    world = make_qa_unit(
        factory, pm_user_id=pm.id, code="U-LIMIT", scope_pct="10.00", photo_pct="0.00",
        budget_pct="10.01", timeline_pct="9.99", report_flags=("budget",),
    )  # fmt: skip
    login_as("qa_reviewer")
    cards = _figures(client.get(f"/units/{world.unit_id}/qa").text)
    assert cards == {
        "Scope": (False, "10.00%", False),
        "Photos": (False, "0.00%", False),
        "Budget": (True, "10.01%", True),
        "Timeline": (False, "9.99%", False),
    }


def test_page_names_the_current_threshold_and_does_not_claim_a_historical_one(
    client: TestClient, app: FastAPI, login_as: LoginAs, world: QaWorld
) -> None:
    """The setting may have changed since the report: say so, and keep the stored flags."""
    app.state.settings = app.state.settings.model_copy(update={"qa_deviation_pct": Decimal("50")})
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Flag threshold now: 50%" in html
    assert "Over 50%" not in html and "Over 10%" not in html
    assert _figures(html)["Scope"][:3:2] == (True, True)  # still flagged by what was stored


def test_rework_section_lists_deviating_lines_and_matches_what_a_fail_creates(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, pm: User
) -> None:
    world = make_qa_unit(factory, pm_user_id=pm.id, code="U-REWORK", with_mismatch=True)
    login_as("qa_reviewer")
    listed = _rework_items(client.get(f"/units/{world.unit_id}/qa").text)
    assert listed == {"Replace trim", "Install the dishwasher", "Swap the faucet"}
    assert "Paint the walls" not in listed  # done as specified
    assert _decide(client, world, decision="fail", note="Redo the three").status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        created = {
            s.get(ScopeLine, t.scope_line_id).description  # type: ignore[union-attr]
            for t in s.scalars(select(Task).where(Task.unit_id == world.unit_id, Task.rework))
        }
    assert created == listed


def test_rework_skips_lines_the_service_would_skip(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    """``decide_qa`` makes no task for a line that is no longer approved or done."""
    with factory() as s:
        line = s.get(ScopeLine, world.lines["dish"])
        assert line is not None
        line.status = "proposed"
        s.commit()
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    listed = _rework_items(html)
    assert listed == {"Replace trim"}
    assert _decide(client, world, decision="fail", note="Redo the trim").status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        tasks = s.scalars(select(Task).where(Task.unit_id == world.unit_id, Task.rework)).all()
        assert {t.scope_line_id for t in tasks} == {world.lines["trim"]}


def test_page_shows_money_to_the_cent_whatever_the_stored_scale(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        report.budget_spent = Decimal("840")
        report.budget_approved = Decimal("800.000000")
        s.commit()
    login_as("qa_reviewer")
    assert "Spent 840.00 of 800.00 approved" in client.get(f"/units/{world.unit_id}/qa").text


def test_page_lists_line_verdicts_not_verifiable_and_rework(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        report.not_verifiable = 1
        report.not_verifiable_line_ids = [world.lines["paint"]]
        s.commit()
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Paint the walls" in html and "Replace trim" in html and "Install the dishwasher" in html
    assert "Done as specified" in html and "Partial" in html and "Missing" in html
    assert "Not verifiable" in html
    assert "Recommended rework" in html


def test_page_links_evidence_side_by_side_and_only_this_units_media(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    with factory() as s:
        other = Unit(code="U-OTHER", label="Other")
        s.add(other)
        s.flush()
        stray = Media(
            unit_id=other.id, phase="after", room="Kitchen", kind="photo", mime="image/jpeg",
            storage_key="x", sha256="f" * 64, bytes=1,
        )  # fmt: skip
        s.add(stray)
        s.commit()
        stray_id = stray.id
    html = client.get(f"/units/{world.unit_id}/qa").text
    base = f"/units/{world.unit_id}/media/"
    assert f'href="{base}{world.media["before_kitchen"]}/view?back=qa"' in html
    assert f'href="{base}{world.media["after_kitchen"]}/view?back=qa"' in html
    # a video jumps to its time
    assert f'href="{base}{world.media["before_living"]}/view?back=qa&amp;t=4.5"' in html
    assert stray_id not in html


def test_page_explains_the_zero_cost_scope_figure(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "no cost" in html.lower()
    assert "zero-cost" in html.lower() or "zero cost" in html.lower()


def test_earlier_reports_are_collapsed_and_include_superseded(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Earlier reports" in html
    assert "Superseded" in html
    assert "Earlier run, replaced." in html
    assert "<details" in html


def test_hostile_text_is_escaped_on_the_page(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, pm: User
) -> None:
    world = make_qa_unit(
        factory, pm_user_id=pm.id, code="U-HOSTILE", summary=HOSTILE,
        description_of_trim=HOSTILE,
    )  # fmt: skip
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_page_without_a_report_says_so(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs
) -> None:
    with factory() as s:
        unit = Unit(code="U-NOQA", label="No QA yet", stage="complete")
        s.add(unit)
        s.commit()
        unit_id = unit.id
    login_as("qa_reviewer")
    resp = client.get(f"/units/{unit_id}/qa")
    assert resp.status_code == 200
    assert "No QA report yet" in resp.text


def test_decide_form_shown_to_a_reviewer_with_the_report_id(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Decide this report" in html
    assert f'name="report_id" value="{world.report_id}"' in html


# --- deciding ---------------------------------------------------------------------------------


def test_pass_flagged_needs_note_422(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = _decide(client, world, decision="pass", note="")
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert "note" in resp.text.lower()  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "qa_review"
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None and report.decision == "pending"


def test_pass_flagged_with_a_note_goes_to_ready_to_lease(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    reviewer = login_as("qa_reviewer")
    resp = _decide(client, world, decision="pass", note="Dishwasher was never in scope; accepted.")
    assert resp.status_code == 303  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "ready_to_lease"
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        assert report.decision == "passed" and report.reviewer_id == reviewer.id


def test_pass_clean_report_needs_no_note(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, pm: User
) -> None:
    world = make_qa_unit(
        factory, pm_user_id=pm.id, code="U-CLEAN", result="pass", report_flags=(),
        scope_pct="0.00",
        verdicts={"paint": "done_as_specified", "trim": "done_as_specified",
                  "dish": "done_as_specified"},
    )  # fmt: skip
    login_as("qa_reviewer")
    assert _decide(client, world).status_code == 303  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "ready_to_lease"


def test_fail_sends_the_unit_back_with_rework_tasks(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = _decide(client, world, decision="fail", note="Trim and dishwasher need redoing.")
    assert resp.status_code == 303  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "in_progress"
    with factory() as s:
        rework = s.scalars(select(Task).where(Task.unit_id == world.unit_id, Task.rework)).all()
        assert {t.scope_line_id for t in rework} == {world.lines["trim"], world.lines["dish"]}


def test_decide_on_superseded_report_409(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = _decide(client, world, report_id=world.old_report_id, note="looks fine to me")
    assert resp.status_code == 409  # type: ignore[attr-defined]
    assert "reload" in resp.text.lower()  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "qa_review"


def test_a_rerun_after_the_page_was_loaded_makes_the_decision_409(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    """The reviewer loads the page; a re-run supersedes the report; their decision is refused."""
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert world.report_id in html
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        report.decision = "superseded"
        s.commit()
    assert _decide(client, world, note="accepted anyway").status_code == 409  # type: ignore[attr-defined]


def test_a_second_decision_on_the_same_report_is_409(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    assert _decide(client, world, note="accepted as is").status_code == 303  # type: ignore[attr-defined]
    assert _decide(client, world, note="accepted as is").status_code == 409  # type: ignore[attr-defined]


@pytest.mark.parametrize("decision", ["", "approve", "PASS", "pass,fail"])
def test_decision_must_be_pass_or_fail(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld,
    decision: str,
) -> None:  # fmt: skip
    login_as("qa_reviewer")
    assert _decide(client, world, decision=decision, note="a real note").status_code == 422  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "qa_review"


def test_overlong_note_is_refused(client: TestClient, login_as: LoginAs, world: QaWorld) -> None:
    login_as("qa_reviewer")
    assert _decide(client, world, note="x" * 5000).status_code == 422  # type: ignore[attr-defined]


def test_decide_with_no_csrf_token_is_403(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = client.post(
        f"/units/{world.unit_id}/qa/decide",
        data={"report_id": world.report_id, "decision": "pass", "note": "fine"},
    )
    assert resp.status_code == 403


def test_form_is_hidden_from_the_reviewer_who_marked_the_work_complete(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    reviewer = login_as("qa_reviewer")
    with factory() as s:
        s.add(
            StageEvent(
                unit_id=world.unit_id, event="work_completed", from_stage="in_progress",
                to_stage="complete", actor_user_id=reviewer.id,
            )
        )  # fmt: skip
        s.commit()
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Decide this report" not in html
    assert "You marked this work complete, so another reviewer must decide" in html
    assert _decide(client, world, note="my own work, fine").status_code == 403  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "note", ["ok\x00bad", "accepted\x07note", "fine\x1b[31m", "accepted\x7fnote", "line\u0085break"]
)
def test_review_note_with_control_characters_is_refused(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld,
    note: str,
) -> None:  # fmt: skip
    login_as("qa_reviewer")
    assert _decide(client, world, note=note).status_code == 422  # type: ignore[attr-defined]
    assert _stage(factory, world.unit_id) == "qa_review"


def test_review_note_keeps_newlines_and_tabs(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    resp = _decide(client, world, note="Accepted.\r\n\tPunch list attached.")
    assert resp.status_code == 303  # type: ignore[attr-defined]
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None and "Punch list attached." in (report.review_note or "")


def test_malformed_stored_json_does_not_break_the_page_or_downloads(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    kitchen, living = world.issues["Kitchen"], world.issues["Living"]
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        report.line_verdicts = [
            None, "x", 5, {"line_id": ["a"], "verdict": 7},
            {"line_id": world.lines["trim"], "verdict": "partial", "note": 12},
            {"line_id": world.lines["paint"], "verdict": "done_as_specified", "note": None},
        ]  # fmt: skip
        report.not_verifiable_line_ids = [1, None, {"a": 1}, world.lines["paint"]]
        report.photo_results = [
            {"issue_id": kitchen, "resolved_as_planned": "yes", "note": ["x"]},
            {"issue_id": living, "resolved_as_planned": 1},
            "junk", None,
        ]  # fmt: skip
        report.flags = [1, None, "scope"]
        s.commit()
    login_as("qa_reviewer")
    base = f"/units/{world.unit_id}/qa"
    page = client.get(base)
    assert page.status_code == 200
    assert "Resolved as planned" not in page.text  # "yes" and 1 are not real booleans
    assert "Paint the walls" in page.text
    assert client.get(f"{base}/{world.report_id}/pdf").status_code == 200
    assert client.get(f"{base}/{world.report_id}/bundle.zip").status_code == 200


@pytest.mark.parametrize("field", ["line_verdicts", "photo_results", "not_verifiable_line_ids",
                                   "flags"])  # fmt: skip
@pytest.mark.parametrize("junk", ["garbage", 7, {"a": 1}])
def test_stored_json_of_the_wrong_type_does_not_break_the_page(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld,
    field: str, junk: object,
) -> None:  # fmt: skip
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        setattr(report, field, junk)
        s.commit()
    login_as("qa_reviewer")
    base = f"/units/{world.unit_id}/qa"
    assert client.get(base).status_code == 200
    assert client.get(f"{base}/{world.report_id}/pdf").status_code == 200
    assert client.get(f"{base}/{world.report_id}/bundle.zip").status_code == 200


def test_report_date_is_in_the_company_time_zone(
    client: TestClient, app: FastAPI, factory: sessionmaker[Session], login_as: LoginAs,
    world: QaWorld,
) -> None:  # fmt: skip
    with factory() as s:
        report = s.get(QaReport, world.report_id)
        assert report is not None
        report.created_at = datetime(2026, 11, 22, 23, 30, tzinfo=UTC)
        s.commit()
    app.state.settings = app.state.settings.model_copy(update={"timezone": "Asia/Tokyo"})
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "2026-11-23 08:30" in html
    assert "2026-11-22 23:30" not in html
    pdf = client.get(f"/units/{world.unit_id}/qa/{world.report_id}/pdf")
    assert "2026-11-23 08:30" in pdf_text(pdf.content)


# --- re-run -----------------------------------------------------------------------------------


def _qa_jobs(factory: sessionmaker[Session], unit_id: str) -> list[Job]:
    with factory() as s:
        return list(s.scalars(select(Job).where(Job.unit_id == unit_id, Job.kind == "qa_unit")))


def test_rerun_from_qa_review_enqueues(
    client: TestClient,
    factory: sessionmaker[Session],
    login_as: LoginAs,
    world: QaWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_model(*args: object, **kwargs: object) -> None:
        raise AssertionError("a request must never call a model")

    monkeypatch.setattr("reno_agents.services.qa_review.build_qa_agent", no_model)
    reviewer = login_as("qa_reviewer")
    resp = client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/units/{world.unit_id}/qa"
    jobs = _qa_jobs(factory, world.unit_id)
    assert len(jobs) == 1 and jobs[0].status == "queued"
    assert jobs[0].payload == {"requested_by": reviewer.id}


def test_rerun_twice_does_not_queue_two_jobs(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    for _ in range(2):
        client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
    assert len(_qa_jobs(factory, world.unit_id)) == 1


def test_rerun_by_the_units_pm_is_allowed(
    client: TestClient, factory: sessionmaker[Session], pm: User, world: QaWorld
) -> None:
    assert login(client, pm.email) == 303
    resp = client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
    assert resp.status_code == 303
    assert len(_qa_jobs(factory, world.unit_id)) == 1


def test_rerun_by_another_pm_is_refused(
    app: FastAPI, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):  # neither is this unit's PM
        with TestClient(app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = other.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(other)})
        assert resp.status_code == status, roles
    assert _qa_jobs(factory, world.unit_id) == []


def test_rerun_outside_qa_review_is_409(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    with factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.stage = "ready_to_lease"
        s.commit()
    login_as("qa_reviewer")
    resp = client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
    assert resp.status_code == 409
    assert _qa_jobs(factory, world.unit_id) == []


def test_rerun_for_other_roles_is_403(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("asset_manager")
    resp = client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
    assert resp.status_code == 403


@pytest.mark.parametrize("role", ["qa_reviewer", "admin"])
def test_before_links_open_with_the_issue_box(
    client: TestClient,
    factory: sessionmaker[Session],
    login_as: LoginAs,
    world: QaWorld,
    role: str,
) -> None:
    photo = world.media["before_kitchen"]
    with factory() as s:
        row = s.scalars(select(IssueEvidence).where(IssueEvidence.media_id == photo)).one()
        row.box_x1, row.box_y1, row.box_x2, row.box_y2 = (0.25, 0.25, 0.5, 0.5)
        s.commit()
        ev = row.id
    login_as(role)

    page = client.get(f"/units/{world.unit_id}/qa")

    assert page.status_code == 200
    assert f'href="/units/{world.unit_id}/media/{photo}/view?back=qa&amp;ev={ev}"' in page.text
    unit_page = client.get(f"/units/{world.unit_id}").text
    assert f'href="/units/{world.unit_id}/qa"' in unit_page


def test_an_admin_reads_the_qa_review_but_is_offered_no_decision(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("admin")

    html = client.get(f"/units/{world.unit_id}/qa").text

    assert "Line verdicts" in html
    assert 'name="decision"' not in html and "/qa/rerun" not in html
    assert "/pdf" not in html and "bundle.zip" not in html  # the files stay as they were
