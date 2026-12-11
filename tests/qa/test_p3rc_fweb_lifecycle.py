# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: a unit from draft to ready_to_lease over HTTP on a migrated SQLite file, with the
paths the first QA pass did not walk: "needs evidence" (more after photos, a QA re-run), a failed
review (rework tasks, new after photos, a second completion, a second QA run) and the late upload
refused once the unit has passed.

Every human step is a POST as the right role. Model work only runs inside ``worker.run_once``.
"""

import io
import re
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
import test_p3rc_fweb_support  # noqa: F401  # first: it puts tests/web on sys.path
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from test_p3qa_fweb_e2e import (  # noqa: F401  (fixtures and helpers are used by name)
    PASSWORD,
    SUBFLOOR_ESTIMATE,
    Browser,
    Models,
    _before_media,
    _drain,
    _fast_hash,
    _media_of,
    _no_reno_env,
    _photo,
    _stage,
    engine,
    models,
    settings,
)

from reno_agents.config import Settings
from reno_agents.db.base import make_session_factory
from reno_agents.db.models import Issue, Job, QaReport, ScopeLine, StageEvent, Task, Unit, User
from reno_agents.jobs import worker
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import MemoryNotifier
from reno_agents.reference import load_reference
from reno_agents.timeutil import local_today
from reno_agents.web import cli as admin_cli
from reno_agents.web.app import create_app

NOTE = "Subfloor still soft; do it again."


def test_needs_evidence_then_failed_review_then_rework_then_pass(
    settings: Settings, engine: Any, models: Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in ("plan", "approvals", "pos", "tracking", "changes"):
        monkeypatch.setattr(
            f"reno_agents.web.routes.{module}.local_today",
            lambda _s: __import__("datetime").date(2026, 12, 1),
        )
    worker.load_handlers()
    factory: sessionmaker = make_session_factory(engine)
    store = LocalMediaStore(settings.media_root)
    app = create_app(settings, factory, store)
    ctx = worker.WorkerContext(
        settings=settings,
        store=store,
        ref=load_reference(settings),
        notifier=MemoryNotifier(),
        today=lambda: local_today(settings),
    )
    bad: list[str] = []
    browsers: list[Browser] = []

    def browser(email: str) -> Browser:
        b = Browser(app, bad)
        browsers.append(b)
        b.login(email)
        return b

    try:
        monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
        assert (
            admin_cli.main(
                [
                    "create-admin",
                    "--email",
                    "Admin@Example.com",
                    "--name",
                    "Admin",
                    "--password-stdin",
                ],
                settings=settings,
            )
            == 0
        )
        admin = browser("admin@example.com")
        for who, roles in {
            "pm": ["pm"], "am": ["asset_manager"], "qa": ["qa_reviewer"],
            "fi": ["field_inspector"], "lease": ["leasing"],
        }.items():  # fmt: skip
            resp = admin.post(
                "/admin/users",
                [("email", f"{who}@example.com"), ("display_name", who), ("password", PASSWORD),
                 *[("roles", r) for r in roles]],
            )  # fmt: skip
            assert resp.status_code == 303, resp.text[:300]
        pm, am, qa, fi, lease = (
            browser(f"{w}@example.com") for w in ("pm", "am", "qa", "fi", "lease")
        )

        unit_id = (
            pm.post("/units", {"code": "RC-LIFE-1", "label": "Lifecycle"})
            .headers["location"]
            .rsplit("/", 1)[-1]
        )

        with factory() as s:  # the inspector and the reviewer go on the unit
            unit = s.get(Unit, unit_id)
            assert unit is not None
            for column, email in (("inspector_user_id", "fi"), ("qa_user_id", "qa")):
                person = s.scalars(select(User).where(User.email == f"{email}@example.com")).one()
                setattr(unit, column, person.id)
            s.commit()

        # before photos, assess
        assert (
            fi.upload(
                unit_id,
                "before",
                [
                    ("Kitchen", "k.jpg", _photo((200, 180, 160))),
                    ("Bath 1", "b.jpg", _photo((90, 110, 130))),
                ],
            ).status_code
            == 200
        )
        assert fi.post(f"/units/{unit_id}/assess").status_code == 303
        with factory() as s:
            media = _before_media(s, unit_id)
        models.answer(
            "assessor",
            {"issues": [{"ref": "k1", "room": "Kitchen", "category": "paint", "description": "Scuffed walls", "severity": "moderate", "est_quantity": "400", "quantity_unit": "sq_ft", "confidence": 0.9, "evidence": [{"media_id": media["Kitchen"]}]}]},
            {"issues": [{"ref": "b1", "room": "Bath 1", "category": "structural", "description": "Soft subfloor", "severity": "major", "est_quantity": "1", "quantity_unit": "each", "confidence": 0.8, "evidence": [{"media_id": media["Bath 1"]}]}]},
            {"groups": []},
        )  # fmt: skip
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].status == "done", jobs[-1].error
        assert _stage(factory, unit_id) == "assessed"
        # a second "assess" click on an assessed unit is allowed (re-run); a completed unit's is not
        with factory() as s:
            issues = {
                i.room: i.id for i in s.scalars(select(Issue).where(Issue.unit_id == unit_id))
            }
        kitchen_id, bath_id = issues["Kitchen"], issues["Bath 1"]

        # plan
        assert pm.post(f"/units/{unit_id}/plan").status_code == 303
        models.answer(
            "planner",
            {"lines": [
                {"issue_id": kitchen_id, "description": "Repaint kitchen walls", "tier": "medium", "substitution_group": "PAINT-INT-WALL", "procurement_note": None, "task_code": "L-PNT-WALL", "measured_qty": "380", "qty_unit": "sq_ft"},
                {"issue_id": bath_id, "description": "Replace soft subfloor", "tier": "high", "substitution_group": None, "procurement_note": "Specialist", "task_code": None, "measured_qty": "1", "qty_unit": "each"},
            ]},
        )  # fmt: skip
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].kind == "plan_unit" and jobs[-1].status == "done", jobs[-1].error
        with factory() as s:
            lines = {
                ln.issue_id: ln.id
                for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id))
            }
        paint_id, floor_id = lines[kitchen_id], lines[bath_id]
        with factory() as s:  # no labor task: submit needs a rate on the line
            subfloor = s.get(ScopeLine, floor_id)
            assert subfloor is not None
            subfloor.labor_rate = Decimal("0")
            subfloor.pm_estimate = Decimal(SUBFLOOR_ESTIMATE)  # as saved in its panel
            s.commit()

        # submit (over the threshold), approve, sign
        page = pm.get(f"/units/{unit_id}/plan").text
        tokens = dict(
            re.findall(
                r'<input type="hidden" name="(stage_seen|lines_seen|choices_seen)" value="([^"]*)"',
                page,
            )
        )
        form = [
            ("stage_seen", tokens["stage_seen"]),
            ("lines_seen", tokens["lines_seen"]),
            ("choices_seen", tokens["choices_seen"]),
            ("include", paint_id),
            ("include", floor_id),
        ]
        assert pm.post(f"/units/{unit_id}/plan/submit", form).status_code == 303
        approval = re.search(r'action="/approvals/([^"/]+)/decide"', am.get("/approvals").text)
        assert approval
        assert (
            am.post(f"/approvals/{approval.group(1)}/decide", {"decision": "approve"}).status_code
            == 303
        )
        po = re.search(rf'href="/units/{unit_id}/pos/([^"/]+)"', pm.get("/approvals").text)
        assert po
        assert (
            pm.post(
                f"/units/{unit_id}/pos/{po.group(1)}/sign", {"expected_delivery": ""}
            ).status_code
            == 303
        )
        assert _stage(factory, unit_id) == "in_progress"
        with factory() as s:
            s.get(Unit, unit_id).ready_by = date(
                2027, 6, 30
            )  # work can't be marked complete without it
            s.commit()
        # uploads are still open in progress (progress + after phases)
        assert (
            fi.upload(unit_id, "progress", [("Kitchen", "p.jpg", _photo((1, 2, 3)))]).status_code
            == 200
        )

        def finish_tasks() -> None:
            with factory() as s:
                ids = [
                    t.id
                    for t in s.scalars(
                        select(Task).where(Task.unit_id == unit_id, Task.status != "done")
                    )
                ]
            for tid in ids:
                assert (
                    pm.post(f"/units/{unit_id}/tasks/{tid}/status", {"status": "done"}).status_code
                    == 303
                )

        finish_tasks()
        # completing without an after photo in a room: 409 that names what is missing
        resp = pm.post(f"/units/{unit_id}/complete")
        assert resp.status_code == 409 and "after" in resp.text.lower(), resp.text[:300]
        assert (
            fi.upload(
                unit_id,
                "after",
                [
                    ("Kitchen", "ka.jpg", _photo((240, 240, 235))),
                    ("Bath 1", "ba.jpg", _photo((210, 205, 200))),
                ],
            ).status_code
            == 200
        )
        assert pm.post(f"/units/{unit_id}/complete").status_code == 303
        assert pm.post(f"/units/{unit_id}/complete").status_code == 409

        # QA run 1: the subfloor "needs more evidence" (photo unclear)
        def qa_answer(floor_verdict: str, resolved: bool | None) -> dict[str, Any]:
            return {
                "lines": [
                    {"line_id": paint_id, "verdict": "done_as_specified", "note": ""},
                    {"line_id": floor_id, "verdict": floor_verdict, "note": "check"},
                ],
                "photos": [
                    {"issue_id": kitchen_id, "resolved_as_planned": True, "note": ""},
                    {"issue_id": bath_id, "resolved_as_planned": resolved, "note": "not clear"},
                ],
                "summary": "Subfloor not shown clearly.",
            }

        models.answer("qa", qa_answer("partial", None))
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].kind == "qa_unit" and jobs[-1].status == "done", jobs[-1].error
        assert _stage(factory, unit_id) == "qa_review"

        # more evidence: an after photo and a re-run; two clicks queue one job
        assert (
            pm.upload(
                unit_id, "after", [("Bath 1", "ba2.jpg", _photo((205, 200, 195)))]
            ).status_code
            == 200
        )
        assert pm.post(f"/units/{unit_id}/qa/rerun").status_code == 303
        assert qa.post(f"/units/{unit_id}/qa/rerun").status_code == 303
        with factory() as s:
            assert (
                len(
                    list(
                        s.scalars(
                            select(Job).where(
                                Job.unit_id == unit_id,
                                Job.kind == "qa_unit",
                                Job.status == "queued",
                            )
                        )
                    )
                )
                == 1
            )
        models.answer("qa", qa_answer("partial", False))
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].status == "done", jobs[-1].error
        with factory() as s:
            reports = list(
                s.scalars(
                    select(QaReport)
                    .where(QaReport.unit_id == unit_id)
                    .order_by(QaReport.created_at)
                )
            )
        assert [r.decision for r in reports] == ["superseded", "pending"], [
            r.decision for r in reports
        ]
        stale_report, report = reports

        # the reviewer's page from before the re-run is stale: 409; the current one is decided "fail"
        resp = qa.post(
            f"/units/{unit_id}/qa/decide",
            {"report_id": stale_report.id, "decision": "fail", "note": NOTE},
        )
        assert resp.status_code == 409
        resp = qa.post(
            f"/units/{unit_id}/qa/decide",
            {"report_id": report.id, "decision": "fail", "note": NOTE},
        )
        assert resp.status_code == 303, resp.text[:300]
        assert _stage(factory, unit_id) == "in_progress"
        assert (
            qa.post(
                f"/units/{unit_id}/qa/decide",
                {"report_id": report.id, "decision": "fail", "note": NOTE},
            ).status_code
            == 409
        )

        # rework: new tasks, new after photo, complete again, QA again, pass
        with factory() as s:
            todo = list(
                s.scalars(select(Task).where(Task.unit_id == unit_id, Task.status != "done"))
            )
        assert todo, "a failed review should reopen the partial line with a rework task"
        finish_tasks()
        assert (
            fi.upload(
                unit_id, "after", [("Bath 1", "ba3.jpg", _photo((200, 201, 202)))]
            ).status_code
            == 200
        )
        assert pm.post(f"/units/{unit_id}/complete").status_code == 303
        models.answer("qa", qa_answer("done_as_specified", True))
        jobs = _drain(factory, ctx, models)
        assert jobs[-1].status == "done", jobs[-1].error
        assert _stage(factory, unit_id) == "qa_review"
        with factory() as s:
            current = s.scalars(
                select(QaReport).where(QaReport.unit_id == unit_id, QaReport.decision == "pending")
            ).one()
        # the PM who completed the work cannot decide; the independent reviewer can
        assert (
            pm.post(
                f"/units/{unit_id}/qa/decide",
                {"report_id": current.id, "decision": "pass", "note": NOTE},
            ).status_code
            == 403
        )
        assert (
            qa.post(
                f"/units/{unit_id}/qa/decide",
                {"report_id": current.id, "decision": "pass", "note": ""},
            ).status_code
            == 303
        )
        assert _stage(factory, unit_id) == "ready_to_lease"

        # closed record: no more media, from either uploader, and leasing sees only the finished photos
        for who in (fi, pm):
            resp = who.upload(unit_id, "after", [("Kitchen", "late.jpg", _photo((9, 9, 9)))])
            assert resp.status_code == 409 and "QA has already passed" in resp.text
        assert lease.get("/leasing").status_code == 200
        with factory() as s:
            before = _media_of(s, unit_id, "before")
            after = _media_of(s, unit_id, "after")
        assert lease.get(f"/units/{unit_id}/media/{before['Kitchen']}").status_code == 404
        assert lease.get(f"/units/{unit_id}/media/{next(iter(after.values()))}").status_code == 200
        # the pass produced the PDF and bundle for every report
        assert qa.get(f"/units/{unit_id}/qa/{current.id}/pdf").status_code == 200
        assert qa.get(f"/units/{unit_id}/qa/{current.id}/bundle.zip").status_code == 200
        with factory() as s:
            events = [
                (e.event)
                for e in s.scalars(
                    select(StageEvent).where(StageEvent.unit_id == unit_id).order_by(StageEvent.at)
                )
            ]
            assert events.count("qa_failed") == 1 and events.count("qa_passed") == 1
            assert events.count("work_completed") == 2
            assert s.get(Unit, unit_id).stage == "ready_to_lease"  # type: ignore[union-attr]
            assert s.scalar(select(User.id).where(User.email == "admin@example.com"))
        assert models.refused == []
        assert bad == [], bad
    finally:
        for b in browsers:
            b.close()


@pytest.mark.xfail(
    strict=True,
    reason="P3RC-FWEB-9: a QA re-run queued just before a pass is retried three times by the worker against a ready_to_lease unit and ends as a failed job",
)
def test_a_qa_rerun_queued_just_before_a_pass_does_not_leave_a_failing_job_on_the_passed_unit(
    settings: Settings, engine: Any, models: Models
) -> None:
    """P3RC-FWEB-9: the PM clicks "re-run QA" (a job is queued, the report is still pending); the
    reviewer passes that report before the worker picks the job up. The queued job then runs
    against a ``ready_to_lease`` unit: it must be dropped quietly, not left as a failed job (it
    shows in the admin's failed-jobs list and offers a "retry")."""
    from qa_support import seed_qa

    from reno_agents.services.users import create_user

    worker.load_handlers()
    factory = make_session_factory(engine)
    store = LocalMediaStore(settings.media_root)
    app = create_app(settings, factory, store)
    ctx = worker.WorkerContext(
        settings=settings, store=store, ref=load_reference(settings), notifier=MemoryNotifier(),
        today=lambda: local_today(settings),
    )  # fmt: skip
    with factory() as s:
        pm = create_user(
            s, email="pm@example.com", display_name="pm", roles=["pm"], password=PASSWORD
        )
        qa = create_user(
            s, email="qa@example.com", display_name="qa", roles=["qa_reviewer"], password=PASSWORD
        )
        unit = Unit(code="RC-RERUN", label="r", pm_user_id=pm.id, qa_user_id=qa.id)
        s.add(unit)
        s.commit()
        unit_id, pm_email = unit.id, pm.email
    world = seed_qa(factory, unit_id, pm_user_id=pm.id)
    bad: list[str] = []
    pmb, qab = Browser(app, bad), Browser(app, bad)
    try:
        pmb.login(pm_email)
        qab.login("qa@example.com")
        assert pmb.post(f"/units/{unit_id}/qa/rerun").status_code == 303
        resp = qab.post(
            f"/units/{unit_id}/qa/decide",
            {
                "report_id": world.report_id,
                "decision": "pass",
                "note": "Dishwasher was never in scope; accepted.",
            },
        )
        assert resp.status_code in (303, 409), resp.status_code
        if resp.status_code == 409:
            return  # the decision was refused because a re-run is queued: also a clear outcome
        assert _stage(factory, unit_id) == "ready_to_lease"
        from datetime import timedelta

        from reno_agents.db.base import utcnow

        for _ in range(5):  # the worker retries a failing job after a back-off: skip the waits
            jobs = _drain(factory, ctx, models)
            with factory() as s:
                for j in s.scalars(select(Job).where(Job.status == "queued")):
                    j.run_after = utcnow() - timedelta(hours=1)
                s.commit()
        jobs = _drain(factory, ctx, models)
        qa_jobs = [j for j in jobs if j.kind == "qa_unit"]
        assert [j.status for j in qa_jobs] != ["failed"], (
            "a failed qa_unit job is left on a passed unit"
        )
        assert _stage(factory, unit_id) == "ready_to_lease"
        with factory() as s:
            assert (
                len(list(s.scalars(select(QaReport).where(QaReport.unit_id == unit_id)))) == 2
            )  # seeded two
    finally:
        pmb.close()
        qab.close()
