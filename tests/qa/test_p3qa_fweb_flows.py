# ruff: noqa: F811  (pytest fixtures imported from test_p3qa_fweb_support)
"""P3QA-FWEB: plan → approval → PO → change request flows over HTTP, at their boundaries.

A planned unit is built directly (no model): one priced paint line and one procurement line whose
estimate the test picks, so the scope total lands exactly where the test needs it. "Today" is
pinned in the route modules so the sample catalog is in date.
"""

import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_fweb_support import (  # noqa: F401  (fixtures are used by name)
    login,
    post,
    qa_app,
    qa_client,
    qa_factory,
    qa_fast_hashing,
    qa_make_user,
    qa_settings,
)

from reno_agents.calc.costing import line_cost
from reno_agents.config import Settings
from reno_agents.db.models import (
    Approval,
    Issue,
    Media,
    PurchaseOrder,
    ScopeLine,
    Unit,
    User,
)
from reno_agents.domain.enums import Event, Severity
from reno_agents.reference import load_reference
from reno_agents.services.scope_edit import line_version
from reno_agents.services.units import apply_event

TODAY = date(2026, 12, 1)
MakeUser = Callable[..., User]
_HIDDEN = re.compile(
    r'<input type="hidden" name="(stage_seen|lines_seen|choices_seen)" value="([^"]*)"'
)


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("plan", "approvals", "pos", "tracking", "changes"):
        monkeypatch.setattr(f"reno_agents.web.routes.{module}.local_today", lambda _s: TODAY)


def _planned_unit(
    factory: sessionmaker[Session], settings: Settings, pm_id: str, code: str = "FLOW-1"
) -> dict[str, Any]:
    ref = load_reference(settings)
    with factory() as s:
        unit = Unit(code=code, label="Flow unit", pm_user_id=pm_id)
        s.add(unit)
        s.flush()
        apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
        apply_event(s, unit.id, Event.PLANNER_RUN, actor_id=None)
        issues = {}
        for room in ("Kitchen", "Bath 1"):
            issue = Issue(
                unit_id=unit.id,
                room=room,
                category="paint",
                description=f"problem in {room}",
                severity=Severity.MODERATE.value,
                confidence=0.9,
                source="assessor",
            )
            s.add(issue)
            s.flush()
            issues[room] = issue
        pick = ref.catalog.pick("PAINT-INT-WALL", settings.preferred_grade, TODAY)
        assert pick is not None
        labor = ref.labor["L-PNT-WALL"]
        cost = line_cost(Decimal("420"), pick.primary, labor)
        paint = ScopeLine(
            unit_id=unit.id,
            issue_id=issues["Kitchen"].id,
            room="Kitchen",
            tier="high",
            description="Repaint kitchen walls",
            task_code="L-PNT-WALL",
            substitution_group="PAINT-INT-WALL",
            primary_sku=pick.primary.sku,
            fallback_skus=[i.sku for i in pick.fallbacks],
            fallback_shortfall=pick.fallback_shortfall,
            measured_qty=Decimal("420"),
            qty_unit="sq_ft",
            purchase_qty=cost.purchase_qty,
            materials=cost.materials,
            labor=cost.labor,
            total=cost.total,
            procurement_needed=False,
            flags=[],
            included=True,
            status="proposed",
        )
        odd = ScopeLine(
            unit_id=unit.id,
            issue_id=issues["Bath 1"].id,
            room="Bath 1",
            tier="medium",
            description="Custom vanity",
            labor_rate=Decimal("0"),
            measured_qty=Decimal("1"),
            qty_unit="each",
            materials=Decimal("0"),
            labor=Decimal("0"),
            total=Decimal("0"),
            procurement_needed=True,
            procurement_note="custom part",
            flags=[],
            included=True,
            status="proposed",
        )
        s.add_all([paint, odd])
        s.commit()
        return {"unit": unit.id, "paint": paint.id, "odd": odd.id, "paint_total": cost.total}


def _tokens(client: TestClient, unit_id: str) -> dict[str, str]:
    page = client.get(f"/units/{unit_id}/plan")
    assert page.status_code == 200, page.text[:300]
    found = dict(_HIDDEN.findall(page.text))
    assert set(found) == {"stage_seen", "lines_seen", "choices_seen"}
    return found


def _estimate(client: TestClient, world: dict[str, Any], estimate: str) -> None:
    """The materials estimate on the procurement line, as saving it in its panel stores it."""
    with client.app.state.factory() as s:  # type: ignore[attr-defined]
        line = s.get(ScopeLine, world["odd"])
        if line.status == "proposed":
            line.pm_estimate = line.materials = line.total = Decimal(estimate)
            s.commit()


def _submit(client: TestClient, world: dict[str, Any], estimate: str, **tokens: str) -> Any:
    """Submit both lines. With ``tokens`` (a page read earlier) nothing is stored first."""
    if not tokens:
        _estimate(client, world, estimate)
        tokens = _tokens(client, world["unit"])
    form = {**tokens, "include": [world["paint"], world["odd"]]}
    return post(client, f"/units/{world['unit']}/plan/submit", form)


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


@pytest.mark.parametrize(
    "over_by, stage", [(Decimal("0"), "approved"), (Decimal("0.01"), "awaiting_am_approval")]
)
def test_threshold_is_strictly_greater_than(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
    over_by: Decimal,
    stage: str,
) -> None:
    pm = qa_make_user("pm")
    world = _planned_unit(qa_factory, qa_settings, pm.id)
    estimate = qa_settings.approval_threshold - world["paint_total"] + over_by
    assert login(qa_client, pm.email).status_code == 303
    _estimate(qa_client, world, f"{estimate:.2f}")
    total = post(
        qa_client,
        f"/units/{world['unit']}/plan/_total",
        {"include": [world["paint"], world["odd"]]},
    )
    assert total.status_code == 200
    assert f"{qa_settings.approval_threshold + over_by:,.2f}" in total.text
    resp = _submit(qa_client, world, f"{estimate:.2f}")
    assert resp.status_code == 303, resp.text[:300]
    assert _stage(qa_factory, world["unit"]) == stage


def test_reject_then_stale_tab_then_resubmit(
    qa_app: FastAPI,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    pm = qa_make_user("pm")
    am = qa_make_user("asset_manager")
    world = _planned_unit(qa_factory, qa_settings, pm.id)
    with (
        TestClient(qa_app, follow_redirects=False) as pm_c,
        TestClient(qa_app, follow_redirects=False) as am_c,
    ):
        assert login(pm_c, pm.email).status_code == 303
        assert login(am_c, am.email).status_code == 303
        _estimate(pm_c, world, "20000")
        old_tokens = _tokens(pm_c, world["unit"])
        assert _submit(pm_c, world, "20000", **old_tokens).status_code == 303
        inbox = am_c.get("/approvals").text
        approval_id = re.search(r'action="/approvals/([^"/]+)/decide"', inbox)
        assert approval_id
        resp = post(
            am_c,
            f"/approvals/{approval_id.group(1)}/decide",
            {"decision": "reject", "note": "too dear <b>now</b>"},
        )
        assert resp.status_code == 303
        assert _stage(qa_factory, world["unit"]) == "planned"
        plan_page = pm_c.get(f"/units/{world['unit']}/plan").text
        assert "too dear &lt;b&gt;now&lt;/b&gt;" in plan_page
        # the tab opened before the rejection: same stage (planned) but stale → 409
        stale = _submit(pm_c, world, "20000", **old_tokens)
        assert stale.status_code == 409
        assert _stage(qa_factory, world["unit"]) == "planned"
        assert _submit(pm_c, world, "20000").status_code == 303
        assert _stage(qa_factory, world["unit"]) == "awaiting_am_approval"
        inbox = am_c.get("/approvals").text
        assert len(re.findall(r'action="/approvals/[^"/]+/decide"', inbox)) == 1
        # the rejected approval can't be decided again
        again = post(am_c, f"/approvals/{approval_id.group(1)}/decide", {"decision": "approve"})
        assert again.status_code == 409


def test_pm_who_is_also_asset_manager_cannot_approve_own_scope(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    both = qa_make_user("pm", "asset_manager")
    world = _planned_unit(qa_factory, qa_settings, both.id)
    assert login(qa_client, both.email).status_code == 303
    assert _submit(qa_client, world, "20000").status_code == 303
    inbox = qa_client.get("/approvals").text
    assert "This is your own request" in inbox
    assert 'action="/approvals/' not in inbox
    with qa_factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == world["unit"])).one()
    resp = post(qa_client, f"/approvals/{approval.id}/decide", {"decision": "approve"})
    assert resp.status_code == 403
    assert _stage(qa_factory, world["unit"]) == "awaiting_am_approval"


def test_decide_bad_input(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    pm = qa_make_user("pm")
    am = qa_make_user("asset_manager")
    world = _planned_unit(qa_factory, qa_settings, pm.id)
    assert login(qa_client, pm.email).status_code == 303
    assert _submit(qa_client, world, "20000").status_code == 303
    with qa_factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == world["unit"])).one()
    assert login(qa_client, am.email).status_code == 303
    path = f"/approvals/{approval.id}/decide"
    assert post(qa_client, path, {"decision": "maybe"}).status_code == 422
    assert post(qa_client, path, {}).status_code == 422
    assert post(qa_client, "/approvals/nope/decide", {"decision": "approve"}).status_code == 404
    assert post(qa_client, path, {"decision": "approve", "note": "x" * 301}).status_code == 422
    assert _stage(qa_factory, world["unit"]) == "awaiting_am_approval"


def test_other_pm_cannot_submit_or_sign(
    qa_app: FastAPI,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    owner = qa_make_user("pm")
    other = qa_make_user("pm")
    world = _planned_unit(qa_factory, qa_settings, owner.id)
    with TestClient(qa_app, follow_redirects=False) as c:
        assert login(c, owner.email).status_code == 303
        owner_tokens = _tokens(c, world["unit"])
        assert login(c, other.email).status_code == 303
        assert 'name="stage_seen"' not in c.get(f"/units/{world['unit']}/plan").text
        assert _submit(c, world, "100", **owner_tokens).status_code == 404
        assert login(c, owner.email).status_code == 303
        assert _submit(c, world, "100").status_code == 303
        assert _stage(qa_factory, world["unit"]) == "approved"
        with qa_factory() as s:
            po = s.scalars(
                select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])
            ).one()
        assert login(c, other.email).status_code == 303
        assert "Purchase orders to sign" in c.get("/approvals").text
        assert po.id not in c.get("/approvals").text  # another PM's PO isn't listed
        assert post(c, f"/units/{world['unit']}/pos/{po.id}/sign").status_code == 404
        assert login(c, owner.email).status_code == 303
        assert po.id in c.get("/approvals").text
        assert post(c, f"/units/{world['unit']}/pos/{po.id}/sign").status_code == 303
        assert post(c, f"/units/{world['unit']}/pos/{po.id}/sign").status_code == 409
    assert _stage(qa_factory, world["unit"]) == "in_progress"


@pytest.mark.parametrize(
    "value, status",
    [
        ("", 422),
        ("2026-12-01", 303),
        ("2026-11-01", 303),  # 30 days back
        ("2026-10-31", 422),  # 31 days back
        ("2028-11-30", 303),  # 730 days ahead
        ("2028-12-01", 422),
        ("2026-02-30", 422),
        ("tomorrow", 422),
    ],
)
def test_delivery_date_window(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
    value: str,
    status: int,
) -> None:
    pm = qa_make_user("pm")
    world = _planned_unit(qa_factory, qa_settings, pm.id)
    assert login(qa_client, pm.email).status_code == 303
    assert _submit(qa_client, world, "100").status_code == 303
    with qa_factory() as s:
        po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])).one()
    assert post(qa_client, f"/units/{world['unit']}/pos/{po.id}/sign").status_code == 303
    resp = post(
        qa_client,
        f"/units/{world['unit']}/pos/{po.id}/delivery",
        {"expected_delivery": value},
    )
    assert resp.status_code == status, resp.text[:300]


def test_plan_submit_rejects_foreign_and_missing_estimates(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    pm = qa_make_user("pm")
    world = _planned_unit(qa_factory, qa_settings, pm.id)
    other = _planned_unit(qa_factory, qa_settings, pm.id, code="FLOW-2")
    assert login(qa_client, pm.email).status_code == 303
    tokens = _tokens(qa_client, world["unit"])
    path = f"/units/{world['unit']}/plan/submit"
    foreign = post(qa_client, path, {**tokens, "include": [world["paint"], other["paint"]]})
    assert foreign.status_code == 422
    assert other["paint"] not in foreign.text
    missing = post(qa_client, path, {**tokens, "include": [world["odd"]]})
    assert missing.status_code == 422 and "estimate" in missing.text.lower()
    empty = post(qa_client, path, {**tokens})
    assert empty.status_code == 422
    # an estimate is typed in the line's panel, which refuses what can't be an amount
    panel = f"/units/{world['unit']}/plan/lines/{world['odd']}"
    with qa_factory() as s:
        version = line_version(s.get(ScopeLine, world["odd"]))
    for bad in ("-5", "999999999999"):
        fields = {
            "line_seen": version, "description": "Custom vanity", "room": "Kitchen",
            "tier": "medium", "quantity": "1", "qty_unit": "each", "supply": "install",
            "estimate": bad, "labor_rate": "0",
        }  # fmt: skip
        resp = post(qa_client, panel, fields)
        assert resp.status_code == 422 and "Enter an amount" in resp.text, resp.text[:400]
    assert _stage(qa_factory, world["unit"]) == "planned"


def test_change_request_over_http_to_inbox_and_completion_room(
    qa_app: FastAPI,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    qa_settings: Settings,
) -> None:
    pm = qa_make_user("pm")
    am = qa_make_user("asset_manager")
    world = _planned_unit(qa_factory, qa_settings, pm.id)
    unit_id = world["unit"]
    with (
        TestClient(qa_app, follow_redirects=False) as pm_c,
        TestClient(qa_app, follow_redirects=False) as am_c,
    ):
        assert login(pm_c, pm.email).status_code == 303
        assert login(am_c, am.email).status_code == 303
        assert _submit(pm_c, world, "100").status_code == 303
        with qa_factory() as s:
            po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit_id)).one()
        assert post(pm_c, f"/units/{unit_id}/pos/{po.id}/sign").status_code == 303
        assert pm_c.get(f"/units/{unit_id}/changes/new").status_code == 200
        # no issue and no room: refused, nothing stored
        bad = post(
            pm_c,
            f"/units/{unit_id}/changes",
            {"description": "Water damage", "qty": "1", "qty_unit": "each", "tier": "high",
             "estimate": "9000"},
        )  # fmt: skip
        assert bad.status_code == 422 and "room" in bad.text.lower()
        good = post(
            pm_c,
            f"/units/{unit_id}/changes",
            {"description": "Water damage behind the wall", "room": "Living", "qty": "1",
             "qty_unit": "each", "tier": "high", "estimate": "9000", "labor_rate": "0"},
        )  # fmt: skip
        assert good.status_code == 303, good.text[:400]
        assert "change_pending" in good.headers["location"]
        # only one change request can wait at a time
        assert pm_c.get(f"/units/{unit_id}/changes/new").status_code == 200
        again = post(
            pm_c,
            f"/units/{unit_id}/changes",
            {"description": "More", "room": "Living", "qty": "1", "qty_unit": "each",
             "tier": "high", "estimate": "10", "labor_rate": "0"},
        )  # fmt: skip
        assert again.status_code == 422
        # complete is refused while the change waits
        assert post(pm_c, f"/units/{unit_id}/complete").status_code in (409, 422)
        inbox = am_c.get("/approvals").text
        assert "Change request" in inbox
        approval_id = re.search(r'action="/approvals/([^"/]+)/decide"', inbox)
        assert approval_id
        resp = post(am_c, f"/approvals/{approval_id.group(1)}/decide", {"decision": "approve"})
        assert resp.status_code == 303, resp.text[:300]
        with qa_factory() as s:
            approval = s.get(Approval, approval_id.group(1))
            assert approval is not None and approval.decision == "approved"
            for room in ("Kitchen", "Bath 1"):
                s.add(
                    Media(
                        unit_id=unit_id,
                        phase="after",
                        room=room,
                        kind="photo",
                        mime="image/jpeg",
                        storage_key=f"{unit_id}/after-{room}.jpg",
                        sha256=(room.replace(" ", "") * 64)[:64],
                        bytes=1,
                    )
                )
            s.commit()
        # the change line's room (Living) still has no after photo
        resp = post(pm_c, f"/units/{unit_id}/complete")
        assert resp.status_code == 409
        assert "Living" in resp.text
        assert _stage(qa_factory, unit_id) == "in_progress"
