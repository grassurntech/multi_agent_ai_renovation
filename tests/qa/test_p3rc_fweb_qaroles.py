# ruff: noqa: E402, F811, E501
"""P3RC-FWEB: who may decide a unit's QA, seen over HTTP (the QA reviewer exclusion rules).

A reviewer must not have run the unit as its PM: not the unit's PM, and nobody behind the PM-only
events (scope submitted, first PO signed, work completed), a signed PO, a cost entry or a change
request, whoever the unit names as PM now. The screen and the service should agree.
"""

from datetime import UTC, datetime
from decimal import Decimal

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

from reno_agents.db.models import (
    Approval,
    CostEntry,
    PurchaseOrder,
    QaReport,
    ScopeLine,
    StageEvent,
    Unit,
    User,
)

NOTE = "Dishwasher was never in scope; accepted."


def _qa_unit(env: Env, pm: User | None, code: str = "QR-1") -> tuple[str, str]:
    with env.factory() as s:
        unit = Unit(code=code, label="QA roles", pm_user_id=pm.id if pm else None)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    world = seed_qa(env.factory, unit_id, pm_user_id=pm.id if pm else None)
    return unit_id, world.report_id


def _decide(browser, unit_id: str, report_id: str, decision: str = "pass"):  # noqa: ANN001, ANN202
    return browser.post(
        f"/units/{unit_id}/qa/decide", {"report_id": report_id, "decision": decision, "note": NOTE}
    )


def _stage(env: Env, unit_id: str) -> str:
    with env.factory() as s:
        return s.get(Unit, unit_id).stage  # type: ignore[union-attr]


def test_an_independent_reviewer_decides(env: Env) -> None:
    pm = env.user("pm")
    qa = env.user("qa_reviewer")
    unit_id, report_id = _qa_unit(env, pm)
    assert _decide(env.browser(qa), unit_id, report_id).status_code == 303
    assert _stage(env, unit_id) == "ready_to_lease"


def test_the_units_own_pm_with_a_reviewer_role_cannot_decide_and_is_not_offered_the_form(
    env: Env,
) -> None:
    both = env.user("pm", "qa_reviewer")
    unit_id, report_id = _qa_unit(env, both)
    b = env.browser(both)
    page = b.get(f"/units/{unit_id}/qa")
    assert page.status_code == 200
    assert 'name="report_id"' not in page.text
    assert _decide(b, unit_id, report_id).status_code == 403
    assert _stage(env, unit_id) == "qa_review"
    assert env.bad == []


def _as_pm_event(env: Env, unit_id: str, who: User, event: str) -> None:
    with env.factory() as s:
        s.add(
            StageEvent(
                unit_id=unit_id, event=event, from_stage="x", to_stage="y", actor_user_id=who.id,
                at=datetime.now(UTC),
            )
        )  # fmt: skip
        s.commit()


def _signed_po(env: Env, unit_id: str, who: User) -> None:
    with env.factory() as s:
        po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit_id)).first()
        assert po is not None
        po.signed_by = who.id
        s.commit()


def _cost_entry(env: Env, unit_id: str, who: User) -> None:
    with env.factory() as s:
        line = s.scalars(select(ScopeLine).where(ScopeLine.unit_id == unit_id)).first()
        assert line is not None
        s.add(
            CostEntry(
                scope_line_id=line.id, kind="materials", amount=Decimal("1.00"),
                invoice_ref="X-1", entered_by=who.id,
            )
        )  # fmt: skip
        s.commit()


def _change_request(env: Env, unit_id: str, who: User) -> None:
    with env.factory() as s:
        s.add(
            Approval(
                unit_id=unit_id, kind="change_request", decision="approved", requested_by=who.id,
                total=Decimal("1"),
            )
        )  # fmt: skip
        s.commit()


ACTS = {
    "scope_submitted": lambda e, u, w: _as_pm_event(e, u, w, "scope_submitted"),
    "first_po_signed": lambda e, u, w: _as_pm_event(e, u, w, "first_po_signed"),
    "work_completed": lambda e, u, w: _as_pm_event(e, u, w, "work_completed"),
    "signed_po": _signed_po,
    "cost_entry": _cost_entry,
    "change_request": _change_request,
}


@pytest.mark.parametrize("act", list(ACTS))
def test_someone_who_ran_the_unit_as_pm_cannot_decide_its_qa(env: Env, act: str) -> None:
    """Even when the unit names someone else as PM now (it may name none)."""
    other_pm = env.user("pm")
    former = env.user("pm", "qa_reviewer")
    unit_id, report_id = _qa_unit(env, other_pm)
    ACTS[act](env, unit_id, former)
    resp = _decide(env.browser(former), unit_id, report_id)
    assert resp.status_code == 403, (act, resp.status_code, resp.text[:200])
    assert _stage(env, unit_id) == "qa_review"
    assert env.bad == []
    # and an independent reviewer still can
    assert _decide(env.browser(env.user("qa_reviewer")), unit_id, report_id).status_code == 303


@pytest.mark.parametrize(
    "act",
    [
        pytest.param(
            a,
            marks=pytest.mark.xfail(
                strict=True,
                reason=f"P3RC-FWEB-7: the QA page offers a decide form the service refuses ({a})",
            ),
        )
        if a != "work_completed"
        else a
        for a in ACTS
    ],
)
def test_the_screen_does_not_offer_the_decide_form_to_a_reviewer_the_service_refuses(
    env: Env, act: str
) -> None:
    """P3RC-FWEB-7: the page decides who sees the form from the unit's PM and the completion event
    only; the service refuses a wider set. The person fills in the form and is told "Your
    account can't do this" without a reason."""
    other_pm = env.user("pm")
    former = env.user("pm", "qa_reviewer")
    unit_id, report_id = _qa_unit(env, other_pm)
    ACTS[act](env, unit_id, former)
    b = env.browser(former)
    page = b.get(f"/units/{unit_id}/qa")
    refused = _decide(b, unit_id, report_id).status_code == 403
    offered = 'name="report_id"' in page.text
    assert refused
    assert not offered, f"the QA page offers a decide form that the service refuses ({act})"


def test_a_pure_asset_manager_who_also_reviews_is_not_excluded(env: Env) -> None:
    """The rule is about PM work only: an approver may review (documented behaviour)."""
    pm = env.user("pm")
    am_qa = env.user("asset_manager", "qa_reviewer")
    unit_id, report_id = _qa_unit(env, pm)
    _as_pm_event(env, unit_id, am_qa, "am_approved")
    assert _decide(env.browser(am_qa), unit_id, report_id).status_code == 303


def test_a_deactivated_reviewer_cannot_decide(env: Env) -> None:
    pm = env.user("pm")
    qa = env.user("qa_reviewer")
    unit_id, report_id = _qa_unit(env, pm)
    b = env.browser(qa)
    adm = env.browser(env.user("admin"))
    assert adm.post(f"/admin/users/{qa.id}/deactivate").status_code == 303
    resp = _decide(b, unit_id, report_id)
    assert resp.status_code in (303, 401, 403)
    if resp.status_code == 303:
        assert "/login" in resp.headers["location"]
    assert _stage(env, unit_id) == "qa_review"


def test_a_reviewer_who_loses_the_role_mid_session_cannot_decide(env: Env) -> None:
    pm = env.user("pm")
    qa = env.user("qa_reviewer")
    unit_id, report_id = _qa_unit(env, pm)
    b = env.browser(qa)
    adm = env.browser(env.user("admin"))
    assert adm.post(f"/admin/users/{qa.id}/roles", [("roles", "leasing")]).status_code == 303
    assert _decide(b, unit_id, report_id).status_code in (303, 403)
    assert _stage(env, unit_id) == "qa_review"


def test_a_decision_on_a_superseded_or_foreign_report_is_refused(env: Env) -> None:
    pm = env.user("pm")
    qa = env.user("qa_reviewer")
    u1, r1 = _qa_unit(env, pm, "QR-A")
    u2, r2 = _qa_unit(env, pm, "QR-B")
    b = env.browser(qa)
    assert _decide(b, u1, r2).status_code in (404, 409, 422)  # a report of another unit
    assert _decide(b, u1, "no-such-report").status_code in (404, 409, 422)
    assert _stage(env, u1) == "qa_review" and _stage(env, u2) == "qa_review"
    with env.factory() as s:
        assert all(
            r.decision == "pending"
            for r in s.scalars(select(QaReport).where(QaReport.decision != "superseded"))
        )
