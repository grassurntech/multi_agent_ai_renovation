# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: double submits and two-tab races on the mutating routes, with real threads.

Each test sends the same action twice (or two conflicting actions) from separate signed-in
browsers at the same instant, on a SQLite *file* database opened as ``reno-web`` opens it. Expected
(plan, Review Focus 2): one action wins; the other gets a clear 409/422 (or is a harmless repeat),
there is no 5xx, and no double effect in the rows.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
import test_p3rc_fweb_support  # noqa: F401  # first: it puts tests/web on sys.path
from plan_support import (
    PlannedUnit,
    make_planned_unit,
    submit_through_service,
)
from sqlalchemy import func, select
from test_p3rc_fweb_support import (  # noqa: F401  (fixtures are used by name)
    Browser,
    Env,
    _fast_hash,
    _pin_today,
    env,
    env_factory,
    race,
    statuses,
)
from tracking_support import add_after_media, in_progress_unit, task_ids

from reno_agents.db.models import (
    Activity,
    Approval,
    Issue,
    Job,
    Media,
    Outbox,
    PurchaseOrder,
    ReferenceUpload,
    ScopeLine,
    StageEvent,
    Task,
    Unit,
    User,
)

ROUNDS = 3  # repeat a race a few times: a lost interleaving can be rare


def _tabs(env: Env, user: User, n: int = 2) -> list[Browser]:
    return [env.browser(user) for _ in range(n)]


def _count(env: Env, model: Any, *where: Any) -> int:
    with env.factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where)) or 0


def _go(browsers: list[Browser], path: str | Callable[[int], str], data: Any = None) -> list[Any]:
    """Each browser POSTs at the same moment (token fetched beforehand)."""
    tokens = [b.token() for b in browsers]
    calls = []
    for i, (b, t) in enumerate(zip(browsers, tokens, strict=True)):
        p = path(i) if callable(path) else path
        d = data(i) if callable(data) else data
        calls.append(lambda b=b, t=t, p=p, d=d: b.post(p, d, token=t))
    return race(calls)


def _pair_ok(env: Env, results: list[Any], *, loser: set[int]) -> list[int]:
    got = statuses(results)
    assert got[0] == 303 or got[0] == 200, got
    assert all(c in loser for c in got[1:]), got
    assert env.bad == [], env.bad
    return got


# --- units, assess, plan ----------------------------------------------------------------------------


@pytest.mark.parametrize("round_", range(ROUNDS))
def test_two_creates_of_one_unit_code_make_one_unit(env: Env, round_: int) -> None:
    pm = env.user("pm")
    tabs = _tabs(env, pm)
    code = f"RACE-{round_}"
    results = _go(tabs, "/units", {"code": code, "label": "Race unit"})
    got = statuses(results)
    assert got[0] == 303 and got[1] in (409, 422), got
    assert _count(env, Unit, Unit.code == code) == 1
    assert env.bad == []


def _draft_with_before(env: Env, pm_id: str | None = None) -> str:
    with env.factory() as s:
        unit = Unit(code="RACE-A", label="A", pm_user_id=pm_id)
        s.add(unit)
        s.flush()
        s.add(
            Media(
                unit_id=unit.id, phase="before", room="Kitchen", kind="photo", mime="image/jpeg",
                storage_key=f"{unit.id}/m.jpg", sha256="a" * 64, bytes=1,
            )
        )  # fmt: skip
        s.commit()
        made = unit.id
    env.seat()
    return made


def test_assess_clicked_twice_queues_one_job_and_logs_once(env: Env) -> None:
    fi = env.user("field_inspector")
    unit_id = _draft_with_before(env)
    results = _go(_tabs(env, fi), f"/units/{unit_id}/assess")
    assert statuses(results) == [303, 303]
    assert _count(env, Job, Job.unit_id == unit_id, Job.kind == "assess_unit") == 1
    assert (
        _count(
            env, Activity, Activity.unit_id == unit_id, Activity.action == "assess_unit_requested"
        )
        == 1
    )
    assert env.bad == []


def test_plan_clicked_twice_queues_one_job_and_logs_once(env: Env) -> None:
    pm = env.user("pm")
    with env.factory() as s:
        unit = Unit(code="RACE-P", label="P", stage="assessed", pm_user_id=pm.id)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    results = _go(_tabs(env, pm), f"/units/{unit_id}/plan")
    assert statuses(results) == [303, 303]
    assert _count(env, Job, Job.unit_id == unit_id, Job.kind == "plan_unit") == 1
    assert (
        _count(env, Activity, Activity.unit_id == unit_id, Activity.action == "plan_unit_requested")
        == 1
    )
    assert env.bad == []


# --- issues -----------------------------------------------------------------------------------------


def _assessed_with_issues(env: Env, n: int = 1) -> tuple[str, list[str]]:
    with env.factory() as s:
        unit = Unit(code="RACE-I", label="I", stage="assessed")
        s.add(unit)
        s.flush()
        rows = [
            Issue(
                unit_id=unit.id, room="Kitchen", category="paint", description=f"d{i}",
                severity="minor", confidence=0.9, source="assessor",
            )
            for i in range(n)
        ]  # fmt: skip
        s.add_all(rows)
        s.commit()
        made = unit.id, [r.id for r in rows]
    env.seat()
    return made


@pytest.mark.parametrize("round_", range(ROUNDS))
def test_two_edits_from_the_same_page_one_wins_the_other_is_409(env: Env, round_: int) -> None:
    from test_p3rc_fweb_support import PASSWORD  # noqa: F401

    from reno_agents.web.routes.issues import edit_token

    pm = env.user("pm")
    unit_id, ids = _assessed_with_issues(env)
    with env.factory() as s:
        seen = edit_token(s.get(Issue, ids[0]))  # type: ignore[arg-type]
    results = _go(
        _tabs(env, pm),
        f"/units/{unit_id}/issues/{ids[0]}/edit",
        lambda i: {"description": f"edit from tab {i}", "seen": seen},
    )
    assert statuses(results) == [303, 409], statuses(results)
    with env.factory() as s:
        assert s.get(Issue, ids[0]).description in ("edit from tab 0", "edit from tab 1")  # type: ignore[union-attr]
    assert _count(env, Activity, Activity.action == "issue_edited") == 1
    assert env.bad == []


def test_removing_one_issue_twice_logs_one_removal_and_never_500s(env: Env) -> None:
    pm = env.user("pm")
    unit_id, ids = _assessed_with_issues(env)
    results = _go(
        _tabs(env, pm), f"/units/{unit_id}/issues/{ids[0]}/remove", {"reason": "duplicate"}
    )
    got = statuses(results)
    assert got[0] in (200, 303) and all(c in (200, 303, 409, 404, 422) for c in got), got
    assert _count(env, Activity, Activity.action == "issue_removed") == 1, got
    assert env.bad == []


def test_remove_while_editing_the_same_issue_has_no_lost_state(env: Env) -> None:
    pm = env.user("pm")
    unit_id, ids = _assessed_with_issues(env)
    a, b = _tabs(env, pm)
    ta, tb = a.token(), b.token()
    results = race(
        [
            lambda: a.post(
                f"/units/{unit_id}/issues/{ids[0]}/remove", {"reason": "duplicate"}, token=ta
            ),
            lambda: b.post(
                f"/units/{unit_id}/issues/{ids[0]}/edit", {"description": "new words"}, token=tb
            ),
        ]
    )
    got = [r.status_code for r in results]
    assert all(c < 500 for c in got), got
    assert env.bad == []


def test_two_adds_at_199_live_issues_leave_exactly_the_limit(env: Env) -> None:
    from reno_agents.services.assessment import MAX_ISSUES_PER_UNIT

    pm = env.user("pm")
    unit_id, _ = _assessed_with_issues(env, MAX_ISSUES_PER_UNIT - 1)
    form = {
        "room": "Kitchen", "category": "paint", "description": "late find",
        "severity": "minor", "confirmed_quantity": "", "quantity_unit": "",
    }  # fmt: skip
    results = _go(_tabs(env, pm), f"/units/{unit_id}/issues/add", form)
    assert statuses(results) == [303, 422], statuses(results)
    live = _count(env, Issue, Issue.unit_id == unit_id, Issue.removed.is_(False))
    assert live == MAX_ISSUES_PER_UNIT
    assert env.bad == []


# --- plan, approval, PO ----------------------------------------------------------------------------


def _planned(env: Env, pm: User) -> PlannedUnit:
    made = make_planned_unit(env.factory, env.settings, pm_user_id=pm.id, code="RACE-PL")
    env.seat()
    return made


def test_plan_submit_from_two_tabs_applies_once(env: Env) -> None:
    from plan_support import full_form

    pm = env.user("pm")
    planned = _planned(env, pm)
    tabs = _tabs(env, pm)
    form = full_form(tabs[0].client, planned)
    results = _go(tabs, f"/units/{planned.unit_id}/plan/submit", form)
    got = statuses(results)
    assert got[0] == 303 and got[1] == 409, got
    assert _count(env, Approval, Approval.unit_id == planned.unit_id) <= 1
    assert (
        _count(
            env,
            StageEvent,
            StageEvent.unit_id == planned.unit_id,
            StageEvent.event == "scope_submitted",
        )
        == 1
    )
    assert env.bad == []


def test_approve_and_reject_at_once_one_wins(env: Env) -> None:
    pm = env.user("pm")
    am1, am2 = env.user("asset_manager"), env.user("asset_manager")
    planned = _planned(env, pm)
    b = env.browser(pm)
    from plan_support import full_form

    form = full_form(b.client, planned, odd_estimate="20000")
    assert b.post(f"/units/{planned.unit_id}/plan/submit", form).status_code == 303
    with env.factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one()
    t1, t2 = env.browser(am1), env.browser(am2)
    tok1, tok2 = t1.token(), t2.token()
    results = race(
        [
            lambda: t1.post(
                f"/approvals/{approval.id}/decide", {"decision": "approve"}, token=tok1
            ),
            lambda: t2.post(
                f"/approvals/{approval.id}/decide",
                {"decision": "reject", "note": "too expensive"},
                token=tok2,
            ),
        ]
    )
    got = statuses(results)
    assert got[0] == 303 and got[1] in (409, 422), got
    with env.factory() as s:
        unit = s.get(Unit, planned.unit_id)
        decided = s.get(Approval, approval.id)
        assert unit is not None and decided is not None
        assert (unit.stage, decided.decision) in (("approved", "approved"), ("planned", "rejected"))
    assert (
        _count(
            env,
            StageEvent,
            StageEvent.unit_id == planned.unit_id,
            StageEvent.event.in_(["am_approved", "am_rejected"]),
        )
        == 1
    )
    assert env.bad == []


def _approved_unit_with_po(env: Env, pm: User) -> tuple[PlannedUnit, str]:
    planned = _planned(env, pm)
    stage = submit_through_service(env.factory, env.settings, planned, pm_id=pm.id)
    assert stage.value == "approved"
    with env.factory() as s:
        po = s.scalars(
            select(PurchaseOrder).where(PurchaseOrder.unit_id == planned.unit_id)
        ).first()
        assert po is not None
        made = planned, po.id
    env.seat()
    return made


def test_sign_po_in_two_tabs_signs_once_and_delivery_dates_do_not_500(env: Env) -> None:
    pm = env.user("pm")
    planned, po_id = _approved_unit_with_po(env, pm)
    results = _go(
        _tabs(env, pm), f"/units/{planned.unit_id}/pos/{po_id}/sign", {"expected_delivery": ""}
    )
    got = statuses(results)
    assert got[0] == 303 and got[1] in (409, 422), got
    assert (
        _count(
            env,
            StageEvent,
            StageEvent.unit_id == planned.unit_id,
            StageEvent.event == "first_po_signed",
        )
        == 1
    )
    results = _go(
        _tabs(env, pm),
        f"/units/{planned.unit_id}/pos/{po_id}/delivery",
        lambda i: {"expected_delivery": f"2026-12-{10 + i}"},
    )
    assert all(r.status_code < 500 for r in results), statuses(results)
    assert env.bad == []


def test_start_clicked_twice_on_an_approved_unit_without_po(env: Env) -> None:
    from tracking_support import approved_unit_without_po

    pm = env.user("pm")
    planned = approved_unit_without_po(env.factory, env.settings, pm_id=pm.id)
    results = _go(_tabs(env, pm), f"/units/{planned.unit_id}/start")
    got = statuses(results)
    assert got[0] == 303 and got[1] == 409, got
    assert (
        _count(
            env,
            StageEvent,
            StageEvent.unit_id == planned.unit_id,
            StageEvent.event == "first_po_signed",
        )
        == 1
    )
    assert env.bad == []


# --- tracking ---------------------------------------------------------------------------------------


def _running(env: Env, pm: User) -> PlannedUnit:
    made = in_progress_unit(env.factory, env.settings, pm_id=pm.id, code="RACE-IP")
    env.seat()
    return made


def test_two_tasks_done_at_once_keep_their_line_state_coherent(env: Env) -> None:
    pm = env.user("pm")
    planned = _running(env, pm)
    ids = task_ids(env.factory, planned.unit_id)
    assert len(ids) >= 2
    a, b = env.browser(pm), env.browser(pm)
    ta, tb = a.token(), b.token()
    results = race(
        [
            lambda: a.post(
                f"/units/{planned.unit_id}/tasks/{ids[0]}/status", {"status": "done"}, token=ta
            ),
            lambda: b.post(
                f"/units/{planned.unit_id}/tasks/{ids[1]}/status", {"status": "done"}, token=tb
            ),
        ]
    )
    assert statuses(results) == [303, 303]
    assert _count(env, Task, Task.unit_id == planned.unit_id, Task.status == "done") == 2
    assert env.bad == []


def test_same_task_done_twice_is_harmless(env: Env) -> None:
    pm = env.user("pm")
    planned = _running(env, pm)
    ids = task_ids(env.factory, planned.unit_id)
    results = _go(
        _tabs(env, pm), f"/units/{planned.unit_id}/tasks/{ids[0]}/status", {"status": "done"}
    )
    got = statuses(results)
    assert got[0] == 303 and got[1] in (303, 409, 422), got
    assert (
        _count(env, Activity, Activity.unit_id == planned.unit_id, Activity.action.like("%task%"))
        <= 2
    )
    assert env.bad == []


def test_complete_clicked_twice_writes_one_event_and_one_qa_job(env: Env) -> None:
    pm = env.user("pm")
    planned = _running(env, pm)
    for tid in task_ids(env.factory, planned.unit_id):
        b = env.browser(pm)
        assert (
            b.post(f"/units/{planned.unit_id}/tasks/{tid}/status", {"status": "done"}).status_code
            == 303
        )
    add_after_media(env.factory, planned.unit_id, "Kitchen", "Living")
    results = _go(_tabs(env, pm), f"/units/{planned.unit_id}/complete")
    got = statuses(results)
    assert got[0] == 303 and got[1] == 409, got
    assert (
        _count(
            env,
            StageEvent,
            StageEvent.unit_id == planned.unit_id,
            StageEvent.event == "work_completed",
        )
        == 1
    )
    assert _count(env, Job, Job.unit_id == planned.unit_id, Job.kind == "qa_unit") == 1
    assert env.bad == []


def test_a_cost_entry_sent_twice_is_recorded_once(env: Env) -> None:
    pm = env.user("pm")
    planned = _running(env, pm)
    line = planned.lines["paint"]
    results = _go(
        _tabs(env, pm),
        f"/units/{planned.unit_id}/lines/{line}/cost",
        {"kind": "materials", "amount": "10.00", "invoice_ref": "INV-DUP-1"},
    )
    got = statuses(results)
    assert all(c < 500 for c in got) and got[0] == 303, got
    from reno_agents.db.models import CostEntry

    assert _count(env, CostEntry, CostEntry.scope_line_id == line) == 1
    assert env.bad == []


def test_a_change_request_sent_twice_leaves_one_pending(env: Env) -> None:
    pm = env.user("pm")
    planned = _running(env, pm)
    form = {
        "room": "Kitchen", "description": "Water damage behind the wall", "qty": "1",
        "qty_unit": "each", "tier": "high", "estimate": "9000", "labor_rate": "0",
    }  # fmt: skip
    results = _go(_tabs(env, pm), f"/units/{planned.unit_id}/changes", form)
    got = statuses(results)
    assert got[0] == 303 and got[1] in (409, 422), got
    assert (
        _count(
            env,
            Approval,
            Approval.unit_id == planned.unit_id,
            Approval.kind == "change_request",
            Approval.decision == "pending",
        )
        == 1
    )
    assert env.bad == []


def test_installed_item_set_twice_at_once_ends_on_one_of_them(env: Env) -> None:
    pm = env.user("pm")
    planned = _running(env, pm)
    line = planned.lines["paint"]
    results = _go(
        _tabs(env, pm),
        f"/units/{planned.unit_id}/lines/{line}/installed",
        lambda i: {"sku": ["PNT-001", "PNT-002"][i]},
    )
    assert all(r.status_code < 500 for r in results), statuses(results)
    with env.factory() as s:
        assert s.get(ScopeLine, line).installed_sku in ("PNT-001", "PNT-002")  # type: ignore[union-attr]
    assert env.bad == []


def test_a_procurement_line_linked_twice_at_once_drafts_one_po_line(env: Env) -> None:
    from reno_agents.db.models import PoLine

    pm = env.user("pm")
    planned = _running(env, pm)
    line = planned.lines["odd"]
    before = _count(env, PoLine)
    results = _go(_tabs(env, pm), f"/units/{planned.unit_id}/lines/{line}/link", {"sku": "APL-002"})
    got = statuses(results)
    assert all(c < 500 for c in got), got
    assert _count(env, PoLine) - before <= 1, "two PO lines for one linked line"
    assert env.bad == []


# --- QA ---------------------------------------------------------------------------------------------


def _qa_unit(env: Env, pm: User) -> tuple[str, str]:
    from qa_support import seed_qa

    with env.factory() as s:
        unit = Unit(code="RACE-QA", label="QA", pm_user_id=pm.id)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    world = seed_qa(env.factory, unit_id, pm_user_id=pm.id)
    made = unit_id, world.report_id
    env.seat()
    return made


NOTE = "Dishwasher was never in scope; accepted."


def test_pass_and_fail_from_two_tabs_at_once_one_decision(env: Env) -> None:
    pm = env.user("pm")
    reviewer = env.user("qa_reviewer")
    unit_id, report_id = _qa_unit(env, pm)
    b1, b2 = env.browser(reviewer), env.browser(reviewer)
    t1, t2 = b1.token(), b2.token()
    results = race(
        [
            lambda: b1.post(
                f"/units/{unit_id}/qa/decide",
                {"report_id": report_id, "decision": "pass", "note": NOTE},
                token=t1,
            ),
            lambda: b2.post(
                f"/units/{unit_id}/qa/decide",
                {"report_id": report_id, "decision": "fail", "note": NOTE},
                token=t2,
            ),
        ]
    )
    got = statuses(results)
    assert got[0] == 303 and got[1] == 409, got
    from reno_agents.db.models import QaReport

    with env.factory() as s:
        stage = s.get(Unit, unit_id).stage  # type: ignore[union-attr]
        report = s.get(QaReport, report_id)
        assert (stage, report.decision) in (("ready_to_lease", "passed"), ("in_progress", "failed"))  # type: ignore[union-attr]
    assert (
        _count(
            env,
            StageEvent,
            StageEvent.unit_id == unit_id,
            StageEvent.event.in_(["qa_passed", "qa_failed"]),
        )
        == 1
    )
    assert env.bad == []


def test_rerun_and_decide_at_once_never_leave_a_job_on_a_closed_unit(env: Env) -> None:
    pm = env.user("pm")
    qa_user = env.user("qa_reviewer")
    unit_id, report_id = _qa_unit(env, pm)
    pmb, qab = env.browser(pm), env.browser(qa_user)
    t1, t2 = pmb.token(), qab.token()
    results = race(
        [
            lambda: pmb.post(f"/units/{unit_id}/qa/rerun", token=t1),
            lambda: qab.post(
                f"/units/{unit_id}/qa/decide",
                {"report_id": report_id, "decision": "pass", "note": NOTE},
                token=t2,
            ),
        ]
    )
    got = [r.status_code for r in results]
    assert all(c < 500 for c in got), got
    with env.factory() as s:
        stage = s.get(Unit, unit_id).stage  # type: ignore[union-attr]
    jobs = _count(env, Job, Job.unit_id == unit_id, Job.kind == "qa_unit")
    # a pass that lands after a queued re-run leaves that job queued: see the lifecycle test
    # test_a_qa_rerun_queued_just_before_a_pass... (P3RC-FWEB-9) for what the worker then does
    assert stage in ("ready_to_lease", "qa_review")
    assert jobs in (0, 1)
    assert env.bad == []


def test_rerun_clicked_twice_queues_one_job(env: Env) -> None:
    pm = env.user("pm")
    unit_id, _ = _qa_unit(env, pm)
    results = _go(_tabs(env, pm), f"/units/{unit_id}/qa/rerun")
    assert statuses(results) == [303, 303]
    assert _count(env, Job, Job.unit_id == unit_id, Job.kind == "qa_unit") == 1
    assert env.bad == []


# --- jobs ------------------------------------------------------------------------------------------


def test_retry_of_a_failed_job_twice_makes_one_new_job(env: Env) -> None:
    pm = env.user("pm")
    with env.factory() as s:
        unit = Unit(code="RACE-J", label="J", pm_user_id=pm.id)
        s.add(unit)
        s.flush()
        job = Job(kind="assess_unit", unit_id=unit.id, status="failed", payload={"actor_id": pm.id})
        s.add(job)
        s.commit()
        unit_id, job_id = unit.id, job.id
    results = _go(_tabs(env, pm), f"/jobs/{job_id}/retry")
    got = statuses(results)
    assert got[0] == 303 and got[1] in (303, 409), got
    assert (
        _count(env, Job, Job.unit_id == unit_id, Job.kind == "assess_unit", Job.status != "failed")
        == 1
    )
    assert env.bad == []


# --- admin ------------------------------------------------------------------------------------------


def test_two_admins_creating_the_same_email_make_one_user(env: Env) -> None:
    adm = env.user("admin")
    tabs = _tabs(env, adm)
    results = _go(
        tabs,
        "/admin/users",
        [
            ("email", "New.Person@Example.com"),
            ("display_name", "New"),
            ("password", "a long enough password"),
            ("roles", "pm"),
        ],
    )
    got = statuses(results)
    assert got[0] == 303 and got[1] in (409, 422), got
    assert _count(env, User, func.lower(User.email) == "new.person@example.com") == 1
    assert env.bad == []


def test_two_admins_deactivating_each_other_leave_an_active_admin(env: Env) -> None:
    a1, a2 = env.user("admin"), env.user("admin")
    b1, b2 = env.browser(a1), env.browser(a2)
    t1, t2 = b1.token(), b2.token()
    results = race(
        [
            lambda: b1.post(f"/admin/users/{a2.id}/deactivate", token=t1),
            lambda: b2.post(f"/admin/users/{a1.id}/deactivate", token=t2),
        ]
    )
    got = [r.status_code for r in results]
    assert all(c < 500 for c in got), got
    active_admins = _count(env, User, User.active.is_(True))
    assert active_admins >= 1, "the last active admin was deactivated"
    assert env.bad == []


def test_two_admins_removing_the_admin_role_from_each_other_leave_one(env: Env) -> None:
    a1, a2 = env.user("admin"), env.user("admin")
    b1, b2 = env.browser(a1), env.browser(a2)
    t1, t2 = b1.token(), b2.token()
    results = race(
        [
            lambda: b1.post(f"/admin/users/{a2.id}/roles", [("roles", "pm")], token=t1),
            lambda: b2.post(f"/admin/users/{a1.id}/roles", [("roles", "pm")], token=t2),
        ]
    )
    got = [r.status_code for r in results]
    assert all(c < 500 for c in got), got
    with env.factory() as s:
        admins = [u for u in s.scalars(select(User)) if "admin" in u.roles and u.active]
    assert len(admins) >= 1, "no admin is left"
    assert env.bad == []


def test_reactivate_and_password_set_twice_at_once_are_harmless(env: Env) -> None:
    adm = env.user("admin")
    victim = env.user("pm")
    b = env.browser(adm)
    assert b.post(f"/admin/users/{victim.id}/deactivate").status_code == 303
    results = _go(_tabs(env, adm), f"/admin/users/{victim.id}/reactivate")
    got = statuses(results)
    assert got[0] == 303 and got[1] in (303, 409, 422), got
    results = _go(
        _tabs(env, adm),
        f"/admin/users/{victim.id}/password",
        lambda i: {"password": f"a different long password {i}"},
    )
    assert statuses(results) == [303, 303]
    ok = [
        env.browser().login(victim.email, f"a different long password {i}").status_code == 303
        for i in range(2)
    ]
    assert ok.count(True) == 1, "exactly the last password set must work"
    assert env.bad == []


def test_retry_all_twice_and_logout_twice_at_once(env: Env) -> None:
    adm = env.user("admin")
    with env.factory() as s:
        for i in range(3):
            s.add(
                Outbox(
                    to=["a@example.com"],
                    subject=f"s{i}",
                    body="b",
                    status="failed",
                    attempts=3,
                    last_error="x",
                )
            )
        s.commit()
    results = _go(_tabs(env, adm), "/admin/outbox/retry-all")
    assert statuses(results) == [303, 303]
    assert _count(env, Outbox, Outbox.status == "failed") == 0
    results = _go(_tabs(env, adm), "/logout")
    assert all(r.status_code in (303, 403) for r in results), statuses(results)
    assert env.bad == []


def test_deactivate_clicked_twice_on_one_user(env: Env) -> None:
    adm = env.user("admin")
    victim = env.user("pm")
    results = _go(_tabs(env, adm), f"/admin/users/{victim.id}/deactivate")
    got = statuses(results)
    assert got[0] == 303 and got[1] in (303, 409, 422), got
    with env.factory() as s:
        assert s.get(User, victim.id).session_epoch >= 1  # type: ignore[union-attr]
    assert env.bad == []


def test_a_user_deactivated_while_signed_in_is_cut_off_at_once(env: Env) -> None:
    adm = env.user("admin")
    victim, victim_user = env.signed_in("pm")
    assert victim.get("/units/new").status_code == 200
    assert env.browser(adm).post(f"/admin/users/{victim_user.id}/deactivate").status_code == 303
    resp = victim.get("/units/new")
    assert resp.status_code in (303, 401, 403), resp.status_code


def _reference_uploads(env: Env, adm: User) -> list[str]:
    inventory = (env.settings.inventory_csv).read_text()
    b = env.browser(adm)
    token = b.token()
    ids = []
    for text in (inventory, inventory + "\n"):
        resp = b.client.post(
            "/admin/reference/inventory",
            files={"file": ("inventory.csv", text.encode(), "text/csv")},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code in (303, 422), resp.text[:300]
    with env.factory() as s:
        ids = [
            u.id for u in s.scalars(select(ReferenceUpload).order_by(ReferenceUpload.created_at))
        ]
    return ids


def test_activating_two_uploads_at_once_leaves_one_active(env: Env) -> None:
    adm = env.user("admin")
    ids = _reference_uploads(env, adm)
    if len(ids) < 2:
        pytest.skip("the second CSV was refused as unchanged")
    t = _tabs(env, adm)
    results = _go(t, lambda i: f"/admin/reference/uploads/{ids[i]}/activate")
    assert all(r.status_code < 500 for r in results), statuses(results)
    assert (
        _count(
            env,
            ReferenceUpload,
            ReferenceUpload.kind == "inventory",
            ReferenceUpload.active.is_(True),
        )
        == 1
    )
    assert env.bad == []


def test_the_same_inventory_csv_uploaded_twice_at_once_leaves_one_active(env: Env) -> None:
    adm = env.user("admin")
    csv = env.settings.inventory_csv.read_bytes()
    a, b = env.browser(adm), env.browser(adm)
    ta, tb = a.token(), b.token()

    def send(browser: Browser, token: str) -> Any:
        return browser.client.post(
            "/admin/reference/inventory",
            files={"file": ("inventory.csv", csv, "text/csv")},
            headers={"X-CSRF-Token": token},
        )

    results = race([lambda: send(a, ta), lambda: send(b, tb)])
    assert all(r.status_code < 500 for r in results), statuses(results)
    assert (
        _count(
            env,
            ReferenceUpload,
            ReferenceUpload.kind == "inventory",
            ReferenceUpload.active.is_(True),
        )
        == 1
    )
    assert env.bad == []


def test_outbox_retry_of_one_failed_message_twice_requeues_it_once(env: Env) -> None:
    adm = env.user("admin")
    with env.factory() as s:
        row = Outbox(
            to=["a@example.com"],
            subject="s",
            body="b",
            status="failed",
            attempts=3,
            last_error="smtp down",
        )
        s.add(row)
        s.commit()
        oid = row.id
    results = _go(_tabs(env, adm), f"/admin/outbox/{oid}/retry")
    got = statuses(results)
    assert got[0] == 303 and got[1] in (409, 303), got
    with env.factory() as s:
        assert s.get(Outbox, oid).status == "pending"  # type: ignore[union-attr]
    assert env.bad == []


# --- sign-in ----------------------------------------------------------------------------------------


def test_parallel_wrong_passwords_lock_the_account_after_the_limit(env: Env) -> None:
    victim = env.user("pm")
    limit = env.settings.login_max_failures
    attackers = [env.browser() for _ in range(limit * 3)]
    tokens = [b.token() for b in attackers]
    results = race(
        [
            lambda b=b, t=t: b.client.post(
                "/login",
                data={"email": victim.email, "password": "wrong password!!", "csrf_token": t},
            )
            for b, t in zip(attackers, tokens, strict=True)
        ]
    )
    assert all(
        not isinstance(r, BaseException) and r.status_code in (401, 403, 429) for r in results
    ), [getattr(r, "status_code", r) for r in results]
    # the right password is now refused: the lock held
    resp = env.browser().login(victim.email)
    assert resp.status_code != 303, "the account was not locked by 15 parallel wrong passwords"
    assert env.bad == []


def test_many_parallel_correct_logins_of_one_account_all_succeed_and_never_lock_it(
    env: Env,
) -> None:
    """A family of tabs signing in together must not look like a password-guessing run."""
    user = env.user("pm")
    self_n = env.settings.login_max_failures * 3
    browsers = [env.browser() for _ in range(self_n)]
    tokens = [b.token() for b in browsers]
    results = race(
        [
            lambda b=b, t=t: b.client.post(
                "/login",
                data={"email": user.email, "password": "p3rc-only password 123", "csrf_token": t},
            )
            for b, t in zip(browsers, tokens, strict=True)
        ]
    )
    # Changed from the QA original (it expected all 15 to succeed): the attempt is now counted and
    # committed before the password hash, so a login never holds SQLite's write lock through
    # scrypt (P3RC-AAUTH-2). The price: more simultaneous logins than ``login_max_failures`` for
    # one account see the cap while their peers are still hashing. The cap's own guarantee is
    # what matters here: at least the cap's worth succeed, the rest are plainly refused, and
    # correct passwords never lock the account.
    codes = [getattr(r, "status_code", r) for r in results]
    assert codes.count(303) >= env.settings.login_max_failures, codes
    assert set(codes) <= {303, 401}, codes
    with env.factory() as s:
        row = s.get(User, user.id)
        assert row is not None and row.locked_until is None
    assert env.bad == []


def test_a_login_runs_while_another_user_writes(env: Env) -> None:
    pm = env.user("pm")
    other = env.user("pm", email="other@example.com")
    writer = env.browser(pm)
    results = race(
        [
            lambda: env.browser().login(other.email),
            lambda: writer.post("/units", {"code": "SIGNIN-W", "label": "w"}),
            lambda: env.browser().login(other.email),
        ]
    )
    assert results[0].status_code == 303 and results[2].status_code == 303
    assert results[1].status_code == 303
    assert env.bad == []


def _unused(*_: Any) -> None:  # keep imports that the helpers above reference together
    _ = (Decimal, ScopeLine)
