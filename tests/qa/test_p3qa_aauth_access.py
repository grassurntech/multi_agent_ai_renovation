"""P3QA adversarial: role combinations, separation of duties, leasing scope, last-admin rule,
error-page leaks and response headers on unusual responses.

The route x single-role matrix already exists (``tests/web/test_access_matrix.py``). These attacks
use the cases it can't express: users holding several roles, the unit's own PM vs another PM,
someone who already acted on the unit, and responses that aren't plain pages.
"""

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_p3qa_aauth_support import (
    CANARY,
    CANARY_B,
    COOKIE,
    Env,
    _load,
    csrf,
    extract_csrf,
    login,
    make_env,
    mark_completed_by,
    put,
    seed,
    seed_unit,
    sign_in,
    snapshot,
)

from reno_agents import passwords
from reno_agents.db.models import Approval, PurchaseOrder, Unit, User
from reno_agents.web.security import CSP

qa_support = _load("qa_support")


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    yield from make_env(tmp_path)


def _token(client: TestClient, path: str = "/login") -> str:
    resp = client.get(path)
    return extract_csrf(resp.text) if resp.status_code == 200 else csrf(client)


# --- QA separation of duties -------------------------------------------------------------------


def _decide(client: TestClient, unit_id: str, report_id: str, decision: str = "pass") -> int:
    return client.post(
        f"/units/{unit_id}/qa/decide",
        data={"report_id": report_id, "decision": decision, "note": "looks fine to me",
              "csrf_token": csrf(client)},
    ).status_code  # fmt: skip


def test_reviewer_who_is_the_units_pm_cannot_decide(env: Env) -> None:
    with env.client() as client:
        me = sign_in(env, client, "pm", "qa_reviewer")
        world = qa_support.make_qa_unit(env.factory, pm_user_id=me.id)
        put(env.factory, world.unit_id, qa=me)
        before = snapshot(env.engine)
        assert _decide(client, world.unit_id, world.report_id) == 403
        assert _decide(client, world.unit_id, world.report_id, "fail") == 403
        assert snapshot(env.engine) == before


def test_reviewer_who_marked_the_work_complete_cannot_decide(env: Env) -> None:
    with env.client() as client:
        me = sign_in(env, client, "pm", "qa_reviewer")
        world = qa_support.make_qa_unit(env.factory, pm_user_id=None)
        put(env.factory, world.unit_id, qa=me)
        mark_completed_by(env, world.unit_id, me.id)
        before = snapshot(env.engine)
        assert _decide(client, world.unit_id, world.report_id) == 403
        assert snapshot(env.engine) == before


def test_reviewer_who_acted_as_pm_on_a_pm_less_unit_cannot_decide(env: Env) -> None:
    with env.client() as client:
        me = sign_in(env, client, "pm", "qa_reviewer")
        colleague = env.user("pm")
        world = qa_support.make_qa_unit(env.factory, pm_user_id=None)
        put(env.factory, world.unit_id, qa=me)
        with env.factory() as s:
            po = s.get(PurchaseOrder, world.po_id)
            assert po is not None
            po.signed_by = me.id  # I ran the job as the acting PM
            s.commit()
        mark_completed_by(env, world.unit_id, colleague.id)  # someone else pressed "complete"
        assert _decide(client, world.unit_id, world.report_id) == 403


def test_qa_rerun_by_another_units_pm_is_refused(env: Env) -> None:
    owner = env.user("pm")
    with env.client() as client:
        sign_in(env, client, "pm")
        world = qa_support.make_qa_unit(env.factory, pm_user_id=owner.id)
        before = snapshot(env.engine)
        resp = client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": csrf(client)})
        assert resp.status_code == 404  # another PM's unit looks like no unit
        assert snapshot(env.engine) == before


# --- asset manager self-approval ---------------------------------------------------------------


@pytest.mark.parametrize("kind", ["scope", "change_request"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_asset_manager_cannot_decide_own_request(env: Env, kind: str, decision: str) -> None:
    with env.client() as client:
        me = sign_in(env, client, "pm", "asset_manager")
        unit_id = seed.add_unit(env.factory, "U-SELF", stage="pending_approval" if kind == "scope"
                                else "in_progress", pm_user_id=me.id)  # fmt: skip
        with env.factory() as s:
            approval = Approval(
                unit_id=unit_id, kind=kind, total=Decimal("100000"), requested_by=me.id
            )
            s.add(approval)
            s.commit()
            approval_id = approval.id
        before = snapshot(env.engine)
        resp = client.post(f"/approvals/{approval_id}/decide",
                           data={"decision": decision, "csrf_token": csrf(client)})  # fmt: skip
        assert resp.status_code == 403
        assert snapshot(env.engine) == before


# --- another PM on a unit that has a PM ---------------------------------------------------------

OTHER_PM_POSTS = [
    ("/units/{u}/pos/{po}/sign", {"expected_delivery": ""}),
    ("/units/{u}/pos/{po}/delivery", {"expected_delivery": "2026-12-10"}),
    ("/units/{u}/tasks/{task}/status", {"status": "done"}),
    ("/units/{u}/lines/{line}/cost", {"kind": "materials", "amount": "5.00"}),
    ("/units/{u}/lines/{line}/installed", {"sku": "SKU-1"}),
    ("/units/{u}/lines/{line}/link", {"sku": "SKU-1"}),
    (
        "/units/{u}/invoices",
        {"invoice_ref": "I-1", "kind": "materials", "total": "5", "split_{line}": "5"},
    ),  # fmt: skip
    ("/units/{u}/start", {}),
    ("/units/{u}/complete", {}),
    (
        "/units/{u}/changes",
        {
            "room": "Kitchen",
            "description": "x",
            "qty": "1",
            "qty_unit": "each",
            "tier": "medium",
            "estimate": "5",
        },
    ),  # fmt: skip
    (
        "/units/{u}/plan/submit",
        {"stage_seen": "in_progress", "lines_seen": "x", "choices_seen": "x"},
    ),
]


@pytest.mark.parametrize("path,data", OTHER_PM_POSTS, ids=[p for p, _ in OTHER_PM_POSTS])
def test_another_pm_cannot_act_on_an_owned_unit(env: Env, path: str, data: dict[str, str]) -> None:
    owner = env.user("pm")
    with env.client() as client:
        # Holds every role but leasing: only "not this unit's PM" can stop the request.
        sign_in(env, client, "pm", "asset_manager", "qa_reviewer", "field_inspector", "admin")
        w = seed_unit(env, "U-OWNED", label="owned", pm_user_id=owner.id)
        fill = {"u": w.unit_id, "po": w.po_id, "task": w.task_id, "line": w.line_id}
        body = {k.format(**fill): v for k, v in data.items()}
        before = snapshot(env.engine)
        resp = client.post(path.format(**fill), data={**body, "csrf_token": csrf(client)})
        assert resp.status_code == 403, resp.text[:200]
        assert snapshot(env.engine) == before


def test_unit_creation_cannot_assign_someone_elses_pm(env: Env) -> None:
    """A PM can't make another user the PM; an admin can only pick an active PM."""
    victim_pm = env.user("pm")
    not_pm = env.user("qa_reviewer")
    with env.client() as client:
        me = sign_in(env, client, "pm")
        resp = client.post(
            "/units",
            data={
                "code": "U-PM-1",
                "label": "x",
                "pm_user_id": victim_pm.id,
                "csrf_token": csrf(client),
            },
        )
        assert resp.status_code == 303
        with env.factory() as s:
            unit = s.scalars(select(Unit).where(Unit.code == "U-PM-1")).one()
            assert unit.pm_user_id == me.id
    with env.client() as client:
        sign_in(env, client, "admin")
        for pm_id in (not_pm.id, "00000000-0000-0000-0000-000000000000", "' OR 1=1 --"):
            resp = client.post("/units", data={"code": "U-PM-2", "label": "x", "pm_user_id": pm_id,
                                               "csrf_token": csrf(client)})  # fmt: skip
            assert resp.status_code == 422, pm_id
        with env.factory() as s:
            assert s.scalars(select(Unit).where(Unit.code == "U-PM-2")).first() is None


def test_admin_alone_implies_no_other_role(env: Env) -> None:
    owner = env.user("pm")
    with env.client() as client:
        sign_in(env, client, "admin")
        w = seed_unit(env, "U-ADM", label="adm", pm_user_id=None)
        world = qa_support.make_qa_unit(env.factory, code="U-ADM-QA", pm_user_id=owner.id)
        token = csrf(client)
        before = snapshot(env.engine)
        for path, data in [
            (f"/units/{w.unit_id}/pos/{w.po_id}/sign", {}),
            (f"/units/{w.unit_id}/issues/{w.issue_id}/remove", {}),
            (f"/units/{w.unit_id}/assess", {}),
            (f"/approvals/{w.approval_id}/decide", {"decision": "approve"}),
            (
                f"/units/{world.unit_id}/qa/decide",
                {"report_id": world.report_id, "decision": "pass"},
            ),
            (f"/units/{world.unit_id}/qa/rerun", {}),
        ]:
            resp = client.post(path, data={**data, "csrf_token": token})
            assert resp.status_code == 403, path
        page = client.get(f"/units/{world.unit_id}/qa")  # an admin may read it, act on nothing
        assert page.status_code == 200
        assert 'name="decision"' not in page.text and "/qa/rerun" not in page.text
        for path in [
            f"/units/{world.unit_id}/qa/{world.report_id}/pdf",
            f"/units/{world.unit_id}/qa/{world.report_id}/bundle.zip",
        ]:
            assert client.get(path).status_code == 403, path
        assert snapshot(env.engine) == before


# --- leasing scope -----------------------------------------------------------------------------


def test_leasing_sees_only_after_photos_of_ready_units(env: Env) -> None:
    with env.client() as client:
        sign_in(env, client, "leasing")
        ready = seed_unit(env, "U-READY", label="ready", stage="ready_to_lease")
        busy = seed_unit(env, "U-BUSY", label=CANARY_B, stage="in_progress", canary=CANARY_B)
        before_photo = seed.add_media(env.factory, env.store, ready.unit_id, phase="before")
        ok = client.get(f"/units/{ready.unit_id}/media/{ready.photo_id}")
        assert ok.status_code == 200  # control: the leasing view's own photos
        for path in [
            f"/units/{ready.unit_id}/media/{before_photo}",
            f"/units/{ready.unit_id}/media/{before_photo}/thumb",
            f"/units/{ready.unit_id}/media/{ready.video_id}",
            f"/units/{ready.unit_id}/media/{ready.video_id}/thumb",
            f"/units/{ready.unit_id}/media/{ready.video_id}/frames/{ready.frame_id}",
            f"/units/{busy.unit_id}/media/{busy.photo_id}",
            f"/units/{busy.unit_id}/media/{busy.photo_id}/thumb",
            f"/units/{ready.unit_id}/media/{busy.photo_id}",
        ]:
            resp = client.get(path)
            assert resp.status_code == 404, path
            assert CANARY_B.encode() not in resp.content
        for path in [f"/units/{ready.unit_id}", f"/units/{ready.unit_id}/qa",
                     f"/units/{ready.unit_id}/pos/{ready.po_id}",
                     f"/units/{ready.unit_id}/qa/{ready.report_id}/pdf", "/approvals",
                     f"/units/{ready.unit_id}/_jobs", "/upload"]:  # fmt: skip
            assert client.get(path).status_code == 403, path


def test_deactivated_user_mid_session_is_signed_out_everywhere(env: Env) -> None:
    with env.client() as client:
        user = sign_in(env, client, "pm", "admin")
        other = env.user("admin")
        token = csrf(client)
        with env.factory() as s:
            from reno_agents.services.users import deactivate

            deactivate(s, user.id, actor_id=other.id)
            s.commit()
        for method, path in [("GET", "/"), ("GET", "/admin/users"),
                             ("POST", "/admin/outbox/retry-all")]:  # fmt: skip
            resp = client.request(method, path, data={"csrf_token": token})
            assert resp.status_code in (303, 403), path
            if resp.status_code == 303:
                assert resp.headers["location"].startswith("/login")


# --- last admin --------------------------------------------------------------------------------


def _admin_post(client: TestClient, path: str, data: dict[str, object] | None = None) -> int:
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)}).status_code


def test_sole_admin_cannot_remove_themselves(env: Env) -> None:
    with env.client() as client:
        me = sign_in(env, client, "admin")
        gone = env.user("admin")
        with env.factory() as s:
            row = s.get(User, gone.id)
            assert row is not None
            row.active = False  # a deactivated admin doesn't count
            s.commit()
        assert _admin_post(client, f"/admin/users/{me.id}/roles", {"roles": ["pm"]}) == 422
        assert _admin_post(client, f"/admin/users/{me.id}/roles", {"roles": ""}) == 422
        assert _admin_post(client, f"/admin/users/{me.id}/deactivate") == 422
        assert env.get(User, me.id).roles == ["admin"] and env.get(User, me.id).active


def test_self_demotion_takes_effect_on_the_live_session(env: Env) -> None:
    with env.client() as client:
        me = sign_in(env, client, "admin", "pm")
        env.user("admin")
        assert _admin_post(client, f"/admin/users/{me.id}/roles", {"roles": ["pm"]}) == 303
        assert client.get("/admin/users").status_code == 403
        assert client.post(f"/admin/users/{me.id}/roles",
                           data={"roles": ["admin", "pm"], "csrf_token": csrf(client)}
                           ).status_code == 403  # fmt: skip


def test_admin_cannot_grant_unknown_roles_or_mass_assign(env: Env) -> None:
    with env.client() as client:
        sign_in(env, client, "admin")
        target = env.user("leasing")
        for roles in (["superuser"], ["admin ", "pm"], ["ADMIN"], ["pm", "аdmin"]):
            assert _admin_post(client, f"/admin/users/{target.id}/roles", {"roles": roles}) == 422
        # extra fields on user creation are ignored, not mass-assigned
        resp = client.post("/admin/users", data={
            "email": "new@example.com", "display_name": "New", "roles": ["leasing"],
            "password": "a long enough password", "active": "false", "session_epoch": "99",
            "failed_logins": "99", "password_hash": f"scrypt${CANARY}", "csrf_token": csrf(client),
        })  # fmt: skip
        assert resp.status_code == 303
        with env.factory() as s:
            row = s.scalars(select(User).where(User.email == "new@example.com")).one()
            assert (row.roles, row.active, row.session_epoch, row.failed_logins) == (
                ["leasing"], True, 0, 0,
            )  # fmt: skip
            assert CANARY not in (row.password_hash or "")
        assert env.get(User, target.id).roles == ["leasing"]


def test_admin_password_reset_obeys_the_rule(env: Env) -> None:
    with env.client() as client:
        sign_in(env, client, "admin")
        target = env.user("pm")
        for pw in ("short", "x" * 257, ""):
            code = _admin_post(client, f"/admin/users/{target.id}/password", {"password": pw})
            assert code == 422, len(pw)
        with env.client() as fresh:
            assert login(fresh, target.email).status_code == 303


# --- error pages never leak --------------------------------------------------------------------


def test_error_pages_leak_nothing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import reno_agents.web.routes.qa as qa_routes

    with env.client() as client:
        me = sign_in(env, client, "qa_reviewer", "pm", "admin")
        other = env.user("pm", email="canary-owner@example.com")
        b = seed_unit(env, "U-LEAK", label=CANARY_B, stage="qa_review", pm_user_id=other.id,
                      canary=CANARY_B)  # fmt: skip
        put(env.factory, b.unit_id, qa=me)  # the reviewer, so a stale report is a 409
        token = csrf(client)
        responses = [
            client.get("/units/nope"),  # 404
            client.get(f"/units/{b.unit_id}/pos/{b.po_id}x"),  # 404
            client.post(
                f"/units/{b.unit_id}/pos/{b.po_id}/sign", data={"csrf_token": token}
            ),  # 403
            client.post(
                f"/units/{b.unit_id}/qa/decide",
                data={"report_id": "x", "decision": "pass", "csrf_token": token},
            ),  # 409
            client.post(
                f"/units/{b.unit_id}/qa/decide",
                data={"report_id": "x", "decision": "maybe", "csrf_token": token},
            ),  # 422
            client.post("/admin/users", data={"email": "x", "csrf_token": token}),  # 422
            client.post("/units/x/assess", data={"csrf_token": "bad"}),  # 403 CSRF
            client.put("/units", data={}),  # 405
        ]
        statuses = [r.status_code for r in responses]
        assert statuses == [404, 404, 403, 409, 422, 422, 403, 405], statuses

        def boom(*_a: object, **_k: object) -> None:
            raise RuntimeError(f"{CANARY} db password=hunter2 SELECT * FROM users")

        monkeypatch.setattr(qa_routes, "request_qa_rerun", boom)
        with TestClient(env.app, follow_redirects=False, raise_server_exceptions=False) as c2:
            c2.cookies.set(COOKIE, client.cookies[COOKIE])
            crash = c2.post(f"/units/{b.unit_id}/qa/rerun", data={"csrf_token": token})
        assert crash.status_code == 500
        responses.append(crash)
        for resp in responses:
            body = resp.text
            assert CANARY not in body and "hunter2" not in body and "Traceback" not in body
            assert "canary-owner@example.com" not in body
            assert "SELECT" not in body and "sqlalchemy" not in body.lower()
            assert me.id not in body or resp.status_code == 200


# --- headers and cookie flags on unusual responses ---------------------------------------------


def _has_headers(resp: object) -> None:
    headers = resp.headers  # type: ignore[attr-defined]
    assert headers.get("content-security-policy") == CSP
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") == "same-origin"


def test_headers_on_files_redirects_and_errors(env: Env) -> None:
    with env.client() as client:
        me = sign_in(env, client, "pm", "asset_manager", "qa_reviewer", "admin")
        w = seed_unit(env, "U-HDR", label="hdr", stage="qa_review", pm_user_id=me.id)
        token = csrf(client)
        checks = {
            "photo": client.get(f"/units/{w.unit_id}/media/{w.photo_id}"),
            "video-range": client.get(
                f"/units/{w.unit_id}/media/{w.video_id}", headers={"Range": "bytes=0-9"}
            ),  # fmt: skip
            "video-bad-range": client.get(
                f"/units/{w.unit_id}/media/{w.video_id}", headers={"Range": "bytes=999999-"}
            ),  # fmt: skip
            "thumb": client.get(f"/units/{w.unit_id}/media/{w.photo_id}/thumb"),
            "frame": client.get(f"/units/{w.unit_id}/media/{w.video_id}/frames/{w.frame_id}"),
            "po-pdf": client.get(f"/units/{w.unit_id}/pos/{w.po_id}/pdf"),
            "qa-pdf": client.get(f"/units/{w.unit_id}/qa/{w.report_id}/pdf"),
            "bundle": client.get(f"/units/{w.unit_id}/qa/{w.report_id}/bundle.zip"),
            "redirect": client.post(f"/units/{w.unit_id}/qa/rerun", data={"csrf_token": token}),
            "csrf-403": client.post("/logout"),
            "405": client.delete("/login"),
            "413": client.post(
                "/login",
                content=b"a=" + b"x" * (2 * 1024 * 1024),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-CSRF-Token": token,
                },
            ),  # fmt: skip
            "htmx-401": TestClient(env.app, follow_redirects=False).get(
                "/", headers={"HX-Request": "true"}
            ),
            "static-404": client.get("/static/nope.css"),
            "healthz": client.get("/healthz"),
        }
        for name, resp in checks.items():
            assert resp.status_code < 500, (name, resp.status_code)
            _has_headers(resp)
        assert checks["video-range"].status_code == 206
        assert checks["413"].status_code == 413
        for name in ("po-pdf", "qa-pdf", "bundle"):
            assert "no-store" in checks[name].headers.get("cache-control", ""), name


@pytest.mark.parametrize("app_env", ["dev", "prod"])
def test_every_set_cookie_has_the_flags(tmp_path: Path, app_env: str) -> None:
    overrides: dict[str, object] = {"app_env": app_env}
    if app_env == "prod":
        overrides["secret_key"] = "p3qa-prod-like-key-" + "abcdefghijklmnopqrstuvwxyz"
    for env in make_env(tmp_path, **overrides):
        with env.client() as client:
            cookies: list[str] = []
            user = env.user("pm")
            resp = client.get("/login")
            cookies += resp.headers.get_list("set-cookie")
            resp = login(client, user.email)
            cookies += resp.headers.get_list("set-cookie")
            # a stale session is cleared on an error-ish path, then logout clears it again
            with env.factory() as s:
                row = s.get(User, user.id)
                assert row is not None
                row.session_epoch += 1
                s.commit()
            cookies += client.get("/").headers.get_list("set-cookie")
            login(client, user.email)
            cookies += client.post("/logout", data={"csrf_token": csrf(client)}).headers.get_list(
                "set-cookie"
            )
        session_cookies = [c for c in cookies if c.startswith(COOKIE + "=")]
        assert len(session_cookies) >= 3
        for c in session_cookies:
            flags = c.lower()
            assert "httponly" in flags and "samesite=lax" in flags, c
            assert ("secure" in flags) == (app_env == "prod"), c


def test_unit_page_for_role_without_access_says_nothing_about_existence(env: Env) -> None:
    with env.client() as client:
        sign_in(env, client, "leasing")
        real = seed_unit(env, "U-EXISTS", label=CANARY_B, canary=CANARY_B)
        a = client.get(f"/units/{real.unit_id}")
        b = client.get("/units/00000000-0000-0000-0000-000000000000")
        assert a.status_code == b.status_code == 403
        assert CANARY_B not in a.text


def test_unit_listing_pages_ignore_stage_tampering(env: Env) -> None:
    """Leasing list only shows ready units, whatever query string is added."""
    with env.client() as client:
        sign_in(env, client, "leasing")
        seed_unit(env, "U-HIDDEN", label=CANARY_B, stage="in_progress", canary=CANARY_B)
        for q in ("", "?stage=in_progress", "?page=1&stage=in_progress&all=1", "?pm=none"):
            resp = client.get("/leasing" + q)
            assert resp.status_code in (200, 422)
            assert CANARY_B not in resp.text
