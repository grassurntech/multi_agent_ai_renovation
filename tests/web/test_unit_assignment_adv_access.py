"""Adversarial: reading or changing a unit that is not yours (design: unit-assignment).

``test_*auto*`` cover the design line "A plan that was approved automatically does not count";
the rest sweep every unit route for existence leaks and cross-unit sub-ids.
No model is called.
"""

import re
from collections.abc import Callable
from decimal import Decimal

import pytest
from assign_support import put
from conftest import PASSWORD, csrf, login
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from plan_support import (
    TODAY,
    pin_today,  # noqa: F401  (fixture)
    reference,
)
from qa_support import QaWorld, make_qa_unit
from seed_units import add_frame, add_media, add_task, add_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tracking_support import in_progress_unit, pin_tracking_today

from reno_agents.config import Settings
from reno_agents.db.base import Base
from reno_agents.db.models import (
    Approval,
    Commission,
    Job,
    PurchaseOrder,
    TaskLink,
    Unit,
    User,
    Vendor,
)
from reno_agents.domain.enums import Tier
from reno_agents.services.coordination import ChangeLine, submit_change_request

pytestmark = pytest.mark.usefixtures("pin_today", "pin_tracking_today")
_ = pin_tracking_today

MakeUser = Callable[..., User]
Factory = sessionmaker[Session]


def _reassign_pm(client: TestClient, unit_id: str, old: str, new: str) -> None:
    resp = client.post(
        f"/units/{unit_id}/people",
        data={"was_pm": old, "pm": new, "csrf_token": csrf(client)},
    )
    assert resp.status_code == 303, resp.text[:300]


def _sign_in(client: TestClient, user: User) -> None:
    client.cookies.clear()
    assert login(client, user.email, PASSWORD) == 303


# --- automatic approvals must not make the submitter an "asset manager who decided" -------------


def test_auto_approved_plan_does_not_keep_a_former_pm_on_the_unit(
    client: TestClient, factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    old = make_user("pm", "asset_manager")
    new, admin = make_user("pm"), make_user("admin")
    planned = in_progress_unit(factory, web_settings, pm_id=old.id, code="AUTO-SECRET-1")
    with factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).one()
        assert approval.decision == "auto"

    _sign_in(client, admin)
    _reassign_pm(client, planned.unit_id, old.id, new.id)

    with factory() as s:
        po_id = s.scalars(
            select(PurchaseOrder.id).where(PurchaseOrder.unit_id == planned.unit_id)
        ).first()
    photo = add_media(factory, client.app.state.store, planned.unit_id)

    _sign_in(client, old)
    seen = {
        path.replace(planned.unit_id, "U"): client.get(path).status_code
        for path in (
            f"/units/{planned.unit_id}",
            f"/units/{planned.unit_id}/plan",
            f"/units/{planned.unit_id}/tracking",
            f"/units/{planned.unit_id}/pos/{po_id}/pdf",
            f"/units/{planned.unit_id}/media/{photo}",
        )
    }
    listed = "AUTO-SECRET-1" in client.get("/").text
    assert (set(seen.values()), listed) == ({404}, False), (seen, listed)


def test_auto_approved_change_request_does_not_keep_a_former_pm_on_the_unit(
    client: TestClient, factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    first, second = make_user("pm"), make_user("pm", "asset_manager")
    third, admin = make_user("pm"), make_user("admin")
    planned = in_progress_unit(factory, web_settings, pm_id=first.id, code="AUTO-CR-1")
    _sign_in(client, admin)
    _reassign_pm(client, planned.unit_id, first.id, second.id)
    line = ChangeLine(
        issue_id=None, description="Small patch", substitution_group=None, task_code=None,
        measured_qty=Decimal("1"), qty_unit="each", tier=Tier.LOW, estimate=Decimal("10"),
        room="Kitchen", labor_rate=Decimal("0"),
    )  # fmt: skip
    with factory() as s:
        approval = submit_change_request(
            s, planned.unit_id, [line], actor_id=second.id, settings=web_settings,
            ref=reference(web_settings), today=TODAY,
        )  # fmt: skip
        assert approval.decision == "auto"
        s.commit()
    _reassign_pm(client, planned.unit_id, second.id, third.id)

    _sign_in(client, second)
    assert client.get(f"/units/{planned.unit_id}").status_code == 404


def test_a_pm_later_made_asset_manager_does_not_see_past_auto_approved_units(
    client: TestClient, factory: Factory, make_user: MakeUser, web_settings: Settings
) -> None:
    old, new, admin = make_user("pm"), make_user("pm"), make_user("admin")
    planned = in_progress_unit(factory, web_settings, pm_id=old.id, code="AUTO-PROMO-1")
    _sign_in(client, admin)
    _reassign_pm(client, planned.unit_id, old.id, new.id)
    _sign_in(client, old)
    assert client.get(f"/units/{planned.unit_id}").status_code == 404
    with factory() as s:
        stored = s.get(User, old.id)
        assert stored is not None
        stored.roles = ["asset_manager"]
        s.commit()
    assert client.get(f"/units/{planned.unit_id}").status_code == 404


# --- someone else's unit answers exactly like a unit that does not exist -------------------------


def _world(factory: Factory, app: FastAPI, owner: User, code: str) -> dict[str, str]:
    qa: QaWorld = make_qa_unit(factory, code=code, pm_user_id=owner.id)
    store = app.state.store
    media_id = add_media(factory, store, qa.unit_id, phase="after")
    video_id = add_media(factory, store, qa.unit_id, kind="video")
    frame_id = add_frame(factory, store, video_id, qa.unit_id)
    task_id = add_task(factory, qa.unit_id, qa.lines["paint"])
    other_task_id = add_task(factory, qa.unit_id, qa.lines["paint"])
    with factory() as s:
        approval = Approval(unit_id=qa.unit_id, kind="scope", total=Decimal("1"),
                            decision="approved", decided_by=owner.id)  # fmt: skip
        job = Job(kind="assess_unit", unit_id=qa.unit_id, status="failed", payload={})
        vendor = Vendor(name=f"{code} Works", name_key=f"{code} works".casefold(), trades=["paint"])
        s.add_all([approval, job, vendor])
        s.flush()
        commission = Commission(unit_id=qa.unit_id, vendor_id=vendor.id, quote=Decimal("1"),
                                plan_cost=Decimal("1"), status="committed")  # fmt: skip
        link = TaskLink(unit_id=qa.unit_id, before_task_id=other_task_id, after_task_id=task_id)
        s.add_all([commission, link])
        s.commit()
        job_id, approval_id, commission_id, link_id = job.id, approval.id, commission.id, link.id
    return {
        "unit_id": qa.unit_id,
        "media_id": media_id,
        "video_id": video_id,
        "frame_id": frame_id,
        "issue_id": qa.issues["Kitchen"],
        "line_id": qa.lines["paint"],
        "task_id": task_id,
        "po_id": qa.po_id,
        "report_id": qa.report_id,
        "job_id": job_id,
        "approval_id": approval_id,
        "commission_id": commission_id,
        "link_id": link_id,
        "section": "budget",
    }


def _unit_routes(app: FastAPI) -> list[tuple[str, str]]:
    found = []
    for route in _walk(app.routes):
        if "{unit_id}" in route.path or "{job_id}" in route.path:
            found += [(m, route.path) for m in route.methods if m != "HEAD"]
    return found


def _walk(routes: list) -> list[APIRoute]:
    out: list[APIRoute] = []
    for r in routes:
        if isinstance(r, APIRoute):
            out.append(r)
        inner = getattr(r, "original_router", None)
        if inner is not None:
            out += _walk(inner.routes)
    return out


FORM = {
    "description": "x", "severity": "minor", "room": "Kitchen", "category": "paint",
    "decision": "pass", "report_id": "x", "note": "note here", "sku": "PNT-002", "kind": "labor",
    "amount": "1", "total": "1", "status": "done", "qty": "1", "reason": "duplicate",
    "was_inspector": "", "inspector": "", "was_pm": "", "pm": "", "was_qa": "", "qa": "",
}  # fmt: skip


def _fill(template: str, ids: dict[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: ids[m.group(1)], template)


def _ask(client: TestClient, method: str, path: str, token: str, htmx: bool) -> tuple:
    headers = {"X-CSRF-Token": token}
    if htmx:
        headers["HX-Request"] = "true"
    if method == "GET":
        r = client.get(path, headers=headers)
    elif path.endswith("/media"):
        r = client.post(path, headers=headers, files={"file": ("a.jpg", b"x", "image/jpeg")},
                        data={"phase": "before"})  # fmt: skip
    else:
        r = client.post(path, headers=headers, data=FORM)
    body = r.text.replace(token, "TOKEN")
    body = body.replace(path.split("?")[0], "PATH")
    return r.status_code, body, sorted(k for k in r.headers if k != "content-length")


def _snapshot(factory: Factory) -> dict[str, list[str]]:
    with factory() as s:
        return {
            t.name: sorted(str(tuple(row)) for row in s.execute(select(t)))
            for t in Base.metadata.sorted_tables
            if t.name != "users"
        }


@pytest.mark.parametrize(
    "roles",
    [("pm",), ("field_inspector",), ("qa_reviewer",),
     ("pm", "field_inspector", "qa_reviewer"), ("leasing",), ("asset_manager",)],
)  # fmt: skip
def test_not_yours_is_indistinguishable_from_missing_and_writes_nothing(
    client: TestClient,
    app: FastAPI,
    factory: Factory,
    make_user: MakeUser,
    roles: tuple[str, ...],
) -> None:
    owner, stranger = make_user("pm"), make_user(*roles)
    real = _world(factory, app, owner, "SECRET-CANARY-7f3a")
    ghost = {k: (v if k == "section" else "00000000-0000-0000-0000-000000000000")
             for k, v in real.items()}  # fmt: skip
    routes = _unit_routes(app)
    assert len(routes) > 30, routes
    _sign_in(client, stranger)
    token = csrf(client)
    before = _snapshot(factory)
    differences = []
    posted: dict[int, int] = {}
    for method, template in routes:
        mixes = [real]
        for media_key in ("video_id",):
            mixes.append({**real, "media_id": real[media_key]})
        for ids in mixes:
            for htmx in (False, True):
                a = _ask(client, method, _fill(template, ids), token, htmx)
                b = _ask(client, method, _fill(template, ghost), token, htmx)
                if method == "POST":
                    posted[a[0]] = posted.get(a[0], 0) + 1
                assert "This form has expired" not in a[1]  # CSRF must pass, or this proves nothing
                if a != b or a[0] < 400 or "CANARY" in a[1]:
                    differences.append((method, template, htmx, a[0], b[0]))
    assert not differences, differences
    if "pm" in roles:
        assert posted.get(404, 0) >= 20, posted
    print(roles, "routes", len(routes), "POST statuses", posted)
    assert _snapshot(factory) == before
    for page in ("/", "/upload", "/approvals", "/leasing", "/jobs"):
        assert "CANARY" not in client.get(page).text, page


def test_another_units_sub_ids_under_my_own_unit_change_nothing(
    client: TestClient, app: FastAPI, factory: Factory, make_user: MakeUser
) -> None:
    owner = make_user("pm")
    me = make_user("pm", "field_inspector", "qa_reviewer")
    theirs = _world(factory, app, owner, "SECRET-CANARY-7f3a")
    mine = add_unit(factory, "MINE-1", stage="in_progress", pm_user_id=me.id)
    _sign_in(client, me)
    token = csrf(client)
    before = _snapshot(factory)
    mixed = {**theirs, "unit_id": mine}
    ghost = {k: (v if k in ("section", "unit_id") else "0" * 36) for k, v in mixed.items()}
    sub = ("{media_id}", "{issue_id}", "{line_id}", "{task_id}", "{po_id}", "{report_id}",
           "{commission_id}", "{link_id}")  # fmt: skip
    bad = []
    for method, template in _unit_routes(app):
        if not any(part in template for part in sub):
            continue
        a = _ask(client, method, _fill(template, mixed), token, False)
        b = _ask(client, method, _fill(template, ghost), token, False)
        if a[0] < 400 or a[0] != b[0] or "CANARY" in a[1]:
            bad.append((method, template, a[0], b[0]))
    # ids carried in form fields rather than the path
    for path, data in (
        (f"/units/{mine}/invoices",
         {f"split_{theirs['line_id']}": "1", "total": "1", "invoice_ref": "r", "kind": "labor"}),
        (f"/units/{mine}/issues/add",
         {"room": "Kitchen", "category": "paint", "description": "d", "severity": "minor",
          "photo_id": theirs["media_id"]}),
    ):  # fmt: skip
        r = client.post(path, data={**data, "csrf_token": token})
        if r.status_code < 400:
            bad.append(("POST", path, r.status_code))
    assert not bad, bad
    assert _snapshot(factory) == before


def test_dashboard_filters_and_counts_say_nothing_about_other_units(
    client: TestClient, app: FastAPI, factory: Factory, make_user: MakeUser
) -> None:
    owner, stranger = make_user("pm"), make_user("pm", "field_inspector")
    _sign_in(client, stranger)
    empty = {q: client.get(q).text for q in _queries(owner.id)}
    _world(factory, app, owner, "SECRET-CANARY-7f3a")
    for query, text in empty.items():
        now = client.get(query).text
        assert now == text, query


def _queries(owner_id: str) -> list[str]:
    return [
        "/",
        f"/?pm={owner_id}",
        "/?pm=unassigned",
        "/?stage=qa_review",
        "/?at_risk=1",
        "/?needs=1",
        "/?page=2",
        "/upload",
        "/leasing",
    ]


def test_someone_taken_off_a_unit_loses_every_page_on_the_next_request(
    client: TestClient, app: FastAPI, factory: Factory, make_user: MakeUser
) -> None:
    owner = make_user("pm")
    inspector = make_user("field_inspector")
    world = _world(factory, app, owner, "OFF-1")
    put(factory, world["unit_id"], inspector=inspector)
    _sign_in(client, inspector)
    base = f"/units/{world['unit_id']}"
    paths = [base, f"{base}/issues", f"{base}/media/{world['media_id']}",
             f"{base}/media/{world['media_id']}/thumb", f"/upload?unit_id={world['unit_id']}",
             f"{base}/_jobs"]  # fmt: skip
    assert [client.get(p).status_code for p in paths] == [200] * len(paths)
    put(factory, world["unit_id"], inspector=None)
    assert [client.get(p).status_code for p in paths] == [404] * len(paths)
    with factory() as s:
        assert s.get(Unit, world["unit_id"]) is not None


@pytest.mark.parametrize(
    "roles", [("leasing",), ("leasing", "field_inspector"), ("pm",), ("asset_manager",)]
)
def test_a_ready_unit_gives_only_leasing_the_finished_photos(
    client: TestClient,
    app: FastAPI,
    factory: Factory,
    make_user: MakeUser,
    roles: tuple[str, ...],
) -> None:
    owner, stranger = make_user("pm"), make_user(*roles)
    world = _world(factory, app, owner, "READY-CANARY-7f3a")
    before = add_media(factory, app.state.store, world["unit_id"], phase="before")
    video = add_media(factory, app.state.store, world["unit_id"], phase="after", kind="video")
    frame = add_frame(factory, app.state.store, video, world["unit_id"])
    with factory() as s:
        unit = s.get(Unit, world["unit_id"])
        assert unit is not None
        unit.stage = "ready_to_lease"
        s.commit()
    _sign_in(client, stranger)
    base = f"/units/{world['unit_id']}"
    done = f"{base}/media/{world['media_id']}"
    allowed = 200 if "leasing" in roles else 404
    for path in (done, f"{done}/thumb", f"{done}/view"):
        assert client.get(path).status_code == allowed, path
    for path in (
        f"{base}/media/{before}",
        f"{base}/media/{before}/thumb",
        f"{base}/media/{video}",
        f"{base}/media/{video}/thumb",
        f"{base}/media/{video}/frames/{frame}",
        base,
        f"{base}/qa/{world['report_id']}/bundle.zip",
        f"{base}/pos/{world['po_id']}/pdf",
    ):
        assert client.get(path).status_code in (403, 404), path
    assert ("READY-CANARY" in client.get("/leasing").text) == ("leasing" in roles)
