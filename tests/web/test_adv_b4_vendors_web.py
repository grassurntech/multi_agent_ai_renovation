"""Adversarial QA, web layer, for batch 4 PR 2 (vendors and commissions).

Tests state the SAFE behaviour, so a failing test is a finding. ``test_held_*`` withstood.
"""

import re
import threading
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import LoginAs, csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import sample_settings
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import TODAY, in_progress_unit

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import (
    Approval,
    Baseline,
    Commission,
    Task,
    User,
)
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.commissions import task_plan_cost
from reno_agents.services.users import create_user
from reno_agents.services.vendors import VendorInput, add_vendor
from reno_agents.web.app import create_app

D = Decimal
XSS = '"><img src=x onerror=alert(1)><script>CANARY7f3a</script>'


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("routes.tracking", "routes.commissions", "routes.approvals", "unit_view"):
        monkeypatch.setattr(
            f"reno_agents.web.{module}.local_today", lambda settings: TODAY, raising=False
        )


def _post(client: TestClient, path: str, data=None):
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)})


class Scene:
    def __init__(self, factory, pm: User, unit_id: str, vendor_id: str) -> None:
        self.factory, self.pm, self.unit_id, self.vendor_id = factory, pm, unit_id, vendor_id
        with factory() as s:
            tasks = list(s.scalars(select(Task).where(Task.unit_id == unit_id)))
            self.plan = {t.id: task_plan_cost(s, t) for t in tasks}
        self.tasks = sorted(self.plan, key=lambda i: (-self.plan[i], i))

    def commissions(self) -> list[Commission]:
        with self.factory() as s:
            return list(s.scalars(select(Commission).order_by(Commission.created_at)))


def _scene(client, factory, login_as, name: str = "Bright Paint Co", **vendor) -> Scene:
    pm = login_as("pm")
    planned = in_progress_unit(factory, sample_settings(), pm_id=pm.id)
    with factory() as s:
        v = add_vendor(
            s,
            VendorInput(
                name,
                ("paint",),
                vendor.get("contact", ""),
                vendor.get("phone", ""),
                vendor.get("email", ""),
                vendor.get("note", ""),
            ),
            actor_id=pm.id,
        )
        s.commit()
        vid = v.id
    return Scene(factory, pm, planned.unit_id, vid)


def _give(client, scene: Scene, quote: str, tasks=None):
    return _post(
        client,
        f"/units/{scene.unit_id}/commissions",
        {"vendor_id": scene.vendor_id, "quote": quote, "task_id": tasks or scene.tasks[:1]},
    )


def _decide(client, approval_id: str, decision: str = "approve"):
    return _post(client, f"/approvals/{approval_id}/decide", {"decision": decision})


# --- what the asset manager is told ---------------------------------------------------------------


def test_the_inbox_states_what_approving_will_really_add_to_the_budget(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, make_user
) -> None:
    scene = _scene(client, factory, login_as)
    task = scene.tasks[0]
    plan = scene.plan[task]
    am = make_user("asset_manager")
    first = plan + 3000
    assert _give(client, scene, str(first), [task]).status_code == 303
    client.cookies.clear()
    assert login(client, am.email) == 303
    assert _decide(client, scene.commissions()[0].approval_id).status_code == 303

    client.cookies.clear()
    assert login(client, scene.pm.email) == 303
    cid = scene.commissions()[0].id
    r = _post(
        client,
        f"/units/{scene.unit_id}/commissions/{cid}/revise",
        {"quote": str(first + 500), "task_id": [task]},
    )
    assert r.status_code == 303

    client.cookies.clear()
    assert login(client, am.email) == 303
    page = client.get("/approvals").text
    shown = re.search(r"Approving adds \w+ ([\d,.]+) to the approved budget", page)
    assert shown
    with factory() as s:
        before = max(s.scalars(select(Baseline)), key=lambda b: b.version).approved_budget
    pending = [c for c in scene.commissions() if c.status == "pending"][0]
    assert _decide(client, pending.approval_id).status_code == 303
    with factory() as s:
        after = max(s.scalars(select(Baseline)), key=lambda b: b.version).approved_budget
    assert D(shown.group(1).replace(",", "")) == after - before, (
        f"inbox promised +{shown.group(1)}, approval added +{after - before}"
    )


# --- stored XSS -------------------------------------------------------------------------------


def test_held_vendor_fields_are_escaped_on_every_page(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, make_user
) -> None:
    scene = _scene(
        client,
        factory,
        login_as,
        name=XSS,
        contact=XSS,
        note=XSS,
        email="a<script>@example.com",
        phone="<script>1</script>",
    )
    assert _give(client, scene, "999999").status_code == 303  # pending: shows in the inbox
    assert _give(client, scene, "0", scene.tasks[1:2]).status_code == 303
    pages = [
        "/vendors",
        f"/units/{scene.unit_id}",
        f"/units/{scene.unit_id}/tracking",
        "/",
    ]
    bodies = {p: client.get(p) for p in pages}
    am = make_user("asset_manager")
    client.cookies.clear()
    assert login(client, am.email) == 303
    bodies["/approvals"] = client.get("/approvals")
    for path, resp in bodies.items():
        assert resp.status_code == 200, path
        assert "<script>CANARY7f3a" not in resp.text, path
        assert "<img src=x" not in resp.text, path
        assert "<script>1</script>" not in resp.text, path


# --- CSRF, authorisation, cross-unit ids ------------------------------------------------------


def test_held_every_new_post_needs_the_csrf_token(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs
) -> None:
    scene = _scene(client, factory, login_as)
    assert _give(client, scene, "0").status_code == 303
    cid = scene.commissions()[0].id
    u = scene.unit_id
    for path in (
        "/vendors",
        f"/vendors/{scene.vendor_id}",
        f"/vendors/{scene.vendor_id}/active",
        f"/units/{u}/commissions",
        f"/units/{u}/commissions/{cid}/revise",
        f"/units/{u}/commissions/{cid}/cancel",
        f"/units/{u}/commissions/{cid}/invoices",
    ):
        assert client.post(path, data={"quote": "1"}).status_code == 403, path
        assert client.post(path, data={"csrf_token": "forged"}).status_code == 403, path
    assert [c.status for c in scene.commissions()] == ["committed"]


def test_held_other_pm_and_cross_unit_ids(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, make_user
) -> None:
    scene = _scene(client, factory, login_as)
    assert _give(client, scene, "0").status_code == 303
    cid = scene.commissions()[0].id
    other = make_user("pm")
    theirs = in_progress_unit(factory, sample_settings(), pm_id=other.id, code="U-OTHER-9")
    client.cookies.clear()
    assert login(client, other.email) == 303
    u, o = scene.unit_id, theirs.unit_id
    with factory() as s:
        their_task = s.scalars(select(Task.id).where(Task.unit_id == o)).first()
    attempts = [
        (f"/units/{u}/commissions/{cid}/cancel", {}),
        (f"/units/{o}/commissions/{cid}/cancel", {}),
        (f"/units/{o}/commissions/{cid}/revise", {"quote": "0", "task_id": their_task}),
        (f"/units/{o}/commissions/{cid}/invoices", {"invoice_ref": "x", "total": "1"}),
        (
            f"/units/{o}/commissions",
            {"vendor_id": scene.vendor_id, "quote": "0", "task_id": scene.tasks[1]},
        ),
        (
            f"/units/{o}/commissions",
            {"vendor_id": scene.vendor_id, "quote": "0", "task_id": [their_task, scene.tasks[1]]},
        ),
    ]
    for path, data in attempts:
        assert _post(client, path, data).status_code in (403, 404), (path, data)
    assert [c.status for c in scene.commissions()] == ["committed"]


@pytest.mark.parametrize("role", ["field_inspector", "asset_manager", "qa_reviewer", "leasing"])
def test_held_vendor_list_is_closed_to_other_roles(
    client: TestClient, login_as: LoginAs, role: str
) -> None:
    login_as(role)
    assert client.get("/vendors").status_code == 403
    assert _post(client, "/vendors", {"name": "X", "trades": "paint"}).status_code == 403


def test_held_pm_cannot_deactivate(client: TestClient, factory, login_as: LoginAs) -> None:
    scene = _scene(client, factory, login_as)
    r = _post(client, f"/vendors/{scene.vendor_id}/active", {"active": "0"})
    assert r.status_code == 403


# --- input abuse: nothing is a 500 --------------------------------------------------------------

MONEY = [
    "", " ", "$", ",", ".", "-1", "-0", "1e9", "NaN", "inf", "0x10", "١٢", "１２", "1.234",
    "9" * 13, "9" * 12, "9" * 41, "100000000.01", "1 2", "1 2", "\x00", "💰",
    "' OR 1=1--", "../../etc/passwd",
]  # fmt: skip


def test_held_hostile_amounts_and_ids_never_500(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs
) -> None:
    scene = _scene(client, factory, login_as)
    assert _give(client, scene, "0").status_code == 303
    cid = scene.commissions()[0].id
    u = scene.unit_id
    seen: list[tuple[str, int]] = []
    for amount in MONEY:
        for path, data in (
            (f"/units/{u}/commissions", {"vendor_id": scene.vendor_id, "quote": amount,
                                         "task_id": scene.tasks[1]}),
            (f"/units/{u}/commissions/{cid}/invoices", {"invoice_ref": amount, "total": amount}),
        ):  # fmt: skip
            r = _post(client, path, data)
            seen.append((repr(amount), r.status_code))
            if r.status_code == 303 and path.rsplit("/", 1)[-1] == "commissions":
                for c in scene.commissions():
                    if c.id != cid and c.status in ("pending", "committed"):
                        _post(client, f"/units/{u}/commissions/{c.id}/cancel")
    for data in (
        {},
        {"vendor_id": "nope", "quote": "1", "task_id": scene.tasks[1]},
        {"vendor_id": scene.vendor_id, "quote": "1", "task_id": "nope"},
        {"vendor_id": scene.vendor_id, "quote": "1", "task_id": ["x" * 5000]},
        {"vendor_id": scene.vendor_id, "quote": "1", "task_id": [scene.tasks[1]] * 900},
        {"vendor_id": scene.vendor_id, "quote": "1", "task_id": [scene.tasks[1]] * 5000},
    ):
        seen.append((str(data)[:40], _post(client, f"/units/{u}/commissions", data).status_code))
    for data in (
        {},
        {"name": "x" * 3000, "trades": "paint"},
        {"name": "\x00‮​", "trades": "paint"},
        {"name": "ok", "trades": "<script>"},
        {"name": "ok2", "trades": ["paint"] * 900},
        {"name": "ok3", "trades": "paint", "email": "@"},
        {"name": "ß" * 120, "trades": "paint"},
    ):
        seen.append((str(data)[:40], _post(client, "/vendors", data).status_code))
        seen.append((str(data)[:40], _post(client, "/vendors/nope", data).status_code))
    assert not [x for x in seen if x[1] >= 500], [x for x in seen if x[1] >= 500]
    for path in ("/", "/vendors", f"/units/{u}", f"/units/{u}/tracking", "/approvals"):
        assert client.get(path).status_code == 200, path


def test_held_enormous_vendor_invoices_do_not_break_pages(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs
) -> None:
    scene = _scene(client, factory, login_as)
    assert _give(client, scene, "0").status_code == 303
    cid = scene.commissions()[0].id
    u = scene.unit_id
    for n in range(5):
        r = _post(
            client,
            f"/units/{u}/commissions/{cid}/invoices",
            {"invoice_ref": f"BIG-{n}", "total": "999999999999.99"},
        )
        assert r.status_code == 303
    for path in ("/", f"/units/{u}", f"/units/{u}/tracking"):
        assert client.get(path).status_code == 200, path


# --- stale forms and double submits -------------------------------------------------------------


def test_held_stale_approval_form_after_the_pm_changed_the_quote(
    client: TestClient, factory: sessionmaker[Session], login_as: LoginAs, make_user
) -> None:
    scene = _scene(client, factory, login_as)
    assert _give(client, scene, "9000").status_code == 303
    old = scene.commissions()[0]
    r = _post(
        client,
        f"/units/{scene.unit_id}/commissions/{old.id}/revise",
        {"quote": "99000", "task_id": scene.tasks[:1]},
    )
    assert r.status_code == 303
    am = make_user("asset_manager")
    client.cookies.clear()
    assert login(client, am.email) == 303
    assert _decide(client, old.approval_id).status_code == 409
    assert not [c for c in scene.commissions() if c.status == "committed"]


# --- real concurrency on a file database --------------------------------------------------------


def _file_world(tmp_path: Path, web_settings):
    engine = make_engine(f"sqlite:///{tmp_path}/race.db")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    app: FastAPI = create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))
    with factory() as s:
        users = {
            role: create_user(
                s, email=f"{role}@example.com", display_name=role, roles=[role],
                password="correct horse battery",
            )
            for role in ("pm", "asset_manager")
        }  # fmt: skip
        s.commit()
    planned = in_progress_unit(factory, sample_settings(), pm_id=users["pm"].id)
    with factory() as s:
        v = add_vendor(
            s, VendorInput("Race Co", ("paint",), "", "", "", ""), actor_id=users["pm"].id
        )
        s.commit()
    return app, factory, users, planned.unit_id, v.id


def _together(calls):
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, call):
        barrier.wait()
        out[i] = call()

    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


@pytest.mark.parametrize("attempt", range(5))
def test_held_concurrent_requests(tmp_path: Path, web_settings, attempt: int) -> None:
    app, factory, users, unit_id, vendor_id = _file_world(tmp_path, web_settings)
    with factory() as s:
        task = sorted(
            s.scalars(select(Task).where(Task.unit_id == unit_id)),
            key=lambda t: (-task_plan_cost(s, t), t.id),
        )[0]
        plan = task_plan_cost(s, task)
        task_id = task.id

    def signed_in(role):
        c = TestClient(app, follow_redirects=False)
        assert login(c, f"{role}@example.com") == 303
        return c, csrf(c)

    pms = [signed_in("pm") for _ in range(6)]
    am = [signed_in("asset_manager") for _ in range(2)]

    def post(who, path, data):
        client, token = who
        return lambda: client.post(path, data={**data, "csrf_token": token}).status_code

    create = {"vendor_id": vendor_id, "quote": str(plan), "task_id": task_id}
    codes = _together([post(p, f"/units/{unit_id}/commissions", create) for p in pms])
    assert codes.count(303) == 1, codes
    with factory() as s:
        c = s.scalars(select(Commission)).one()
    base = f"/units/{unit_id}/commissions/{c.id}"
    dearer = {"quote": str(plan + 100), "task_id": task_id}
    codes = _together([post(p, f"{base}/revise", dearer) for p in pms])
    assert codes.count(303) == 1, codes
    with factory() as s:
        pending = s.scalars(select(Commission).where(Commission.status == "pending")).one()
    # approve, cancel and revise all at once
    codes = _together(
        [
            post(am[0], f"/approvals/{pending.approval_id}/decide", {"decision": "approve"}),
            post(am[1], f"/approvals/{pending.approval_id}/decide", {"decision": "approve"}),
            post(pms[0], f"{base}/cancel", {}),
            post(pms[1], f"/units/{unit_id}/commissions/{pending.id}/revise", dearer),
        ]
    )
    assert all(x < 500 for x in codes), codes
    with factory() as s:
        committed = list(s.scalars(select(Commission).where(Commission.status == "committed")))
        assert len(committed) <= 1
        for row in committed:
            if row.quote > plan:
                # Approved itself, or an unchanged price carried over from an approved version.
                step = row
                while step.approval_id is None:
                    assert step.replaces_id is not None, "over plan and never approved"
                    step = s.get_one(Commission, step.replaces_id)
                a = s.get_one(Approval, step.approval_id)
                assert a.decision == "approved" and step.quote >= row.quote
        raises = sum((x.budget_raise for x in s.scalars(select(Commission))), D("0"))
        assert raises in (0, D("100")), raises
