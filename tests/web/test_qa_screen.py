"""The QA review screen: what it shows, who may decide, re-runs and stale decisions (Task 13)."""

from collections.abc import Callable
from decimal import Decimal

import pytest
from conftest import LoginAs, csrf, login
from fastapi.testclient import TestClient
from qa_support import HOSTILE, QaWorld, make_qa_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Job, Media, QaReport, Task, Unit, User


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


# --- who sees it ------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["qa_reviewer", "pm", "asset_manager"])
def test_qa_page_roles_that_may_see_it(client: TestClient, login_as: LoginAs, world: QaWorld,
                                       role: str) -> None:  # fmt: skip
    login_as(role)
    assert client.get(f"/units/{world.unit_id}/qa").status_code == 200


@pytest.mark.parametrize("role", ["field_inspector", "leasing", "admin"])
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


def test_page_shows_result_four_figures_and_flags(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Flagged" in html
    for figure in ("100.00%", "0.00%", "5.00%", "12.50%"):
        assert figure in html
    for name in ("Scope", "Photos", "Budget", "Timeline"):
        assert name in html
    assert "Over 10%" in html  # the flagged figure(s)
    assert "Kitchen paint done; the dishwasher is missing." in html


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
    assert f'href="{base}{world.media["before_kitchen"]}"' in html
    assert f'href="{base}{world.media["after_kitchen"]}"' in html
    assert f'href="{base}{world.media["before_living"]}#t=4.5"' in html  # a video jumps to its time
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


def test_rerun_by_another_pm_is_403(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, world: QaWorld
) -> None:
    login_as("pm")  # a PM, but not this unit's
    resp = client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
    assert resp.status_code == 403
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
