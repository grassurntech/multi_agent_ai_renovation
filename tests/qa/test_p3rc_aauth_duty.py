"""P3RC-AAUTH: separation of duties for the QA reviewer, role changes mid-session, and a sweep of
every state-changing route as an anonymous caller and as a user with the wrong role.

Local app on a SQLite file database; no model, no network.
"""

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_p3qa_aauth_race import _plan_support
from test_p3qa_aauth_support import Env, _load, csrf, put, settings_for, snapshot
from test_p3qa_fweb_flows import _planned_unit, _submit
from test_p3qa_fweb_support import PASSWORD as FWEB_PASSWORD
from test_p3qa_fweb_support import login as fweb_login

from reno_agents import passwords
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Media, PurchaseOrder, QaReport, StageEvent, Task, Unit, User
from reno_agents.media.store import LocalMediaStore
from reno_agents.web.app import create_app

qa_support = _load("qa_support")


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)
    monkeypatch.setitem(Env.user.__kwdefaults__, "password", FWEB_PASSWORD)
    from datetime import date

    for module in ("plan", "approvals", "pos", "tracking", "changes", "qa"):
        monkeypatch.setattr(
            f"reno_agents.web.routes.{module}.local_today", lambda _s: date(2026, 12, 1)
        )


@pytest.fixture
def fenv(tmp_path: Path) -> Iterator[Env]:
    url = f"sqlite:///{tmp_path / 'duty.db'}"
    settings = settings_for(tmp_path, database_url=url)
    eng = make_engine(url)
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng)
    store = LocalMediaStore(settings.media_root)
    app = create_app(settings, factory, store)
    try:
        yield Env(app, factory, store, settings, eng)
    finally:
        for c in _OPEN:
            c.__exit__(None, None, None)
        _OPEN.clear()
        eng.dispose()


_OPEN: list[TestClient] = []


def client_for(env: Env, email: str) -> tuple[TestClient, str]:
    c = TestClient(env.app, follow_redirects=False, raise_server_exceptions=False)
    c.__enter__()
    _OPEN.append(c)
    assert fweb_login(c, email).status_code == 303
    return c, csrf(c)


def _drop_baselines(env: Env, unit_id: str) -> None:
    from sqlalchemy import delete

    from reno_agents.db.models import Baseline

    with env.factory() as s:
        s.execute(delete(Baseline).where(Baseline.unit_id == unit_id))
        s.commit()


def _decide(c: TestClient, tok: str, unit_id: str, report_id: str, decision: str = "pass") -> int:
    return c.post(
        f"/units/{unit_id}/qa/decide",
        data={"report_id": report_id, "decision": decision, "note": "reviewed carefully",
              "csrf_token": tok},
    ).status_code  # fmt: skip


def _pm_less_unit_worked_by(env: Env, worker: User, finisher: User) -> str:
    """A unit with no named PM. ``finisher`` (a PM) scopes, signs and completes it; ``worker``
    (also a PM, and a QA reviewer) only updates its tasks."""
    world = _planned_unit(env.factory, env.settings, finisher.id, code="DUTY-1")
    cf, tf = client_for(env, finisher.email)
    assert _submit(cf, world, "100").status_code == 303
    with env.factory() as s:
        po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])).one()
    assert cf.post(f"/units/{world['unit']}/pos/{po.id}/sign",
                   data={"csrf_token": tf}).status_code == 303  # fmt: skip
    with env.factory() as s:
        s.get(Unit, world["unit"]).ready_by = date(
            2027, 6, 30
        )  # work can't be marked complete without it
        s.commit()
    cw, tw = client_for(env, worker.email)
    put(env.factory, world["unit"], pm=worker)
    with env.factory() as s:
        tasks = list(s.scalars(select(Task.id).where(Task.unit_id == world["unit"])))
    assert tasks
    for tid in tasks:  # the worker marks every task done
        r = cw.post(f"/units/{world['unit']}/tasks/{tid}/status",
                    data={"status": "done", "csrf_token": tw})  # fmt: skip
        assert r.status_code == 303, r.status_code
    with env.factory() as s:
        for room in ("Kitchen", "Bath 1"):
            s.add(Media(unit_id=world["unit"], phase="after", room=room, kind="photo",
                        mime="image/jpeg", storage_key=f"{world['unit']}/{room}.jpg",
                        sha256=(room.replace(" ", "") * 64)[:64], bytes=1))  # fmt: skip
        s.commit()
    put(env.factory, world["unit"], pm=finisher)
    assert cf.post(f"/units/{world['unit']}/complete",
                   data={"csrf_token": tf}).status_code == 303  # fmt: skip
    put(env.factory, world["unit"], pm=None)
    return str(world["unit"])


def test_reviewer_who_did_the_pm_work_on_a_pm_less_unit_cannot_decide(fenv: Env) -> None:
    """X holds pm + qa_reviewer. On a unit with no named PM, X marks all the tasks done; another PM
    clicks "complete". X is not the completer and not ``pm_user_id``, so the stage-event check
    passes them, but they ran the work. P3RC-AAUTH-4 if the decision is accepted."""
    x = fenv.user("pm", "qa_reviewer")
    y = fenv.user("pm")
    unit_id = _pm_less_unit_worked_by(fenv, x, y)
    _drop_baselines(fenv, unit_id)
    world = qa_support.seed_qa(fenv.factory, unit_id, pm_user_id=None)
    put(fenv.factory, unit_id, qa=x)
    cx, tx = client_for(fenv, x.email)
    status = _decide(cx, tx, unit_id, world.report_id)
    with fenv.factory() as s:
        decided = s.scalar(select(func.count()).select_from(QaReport).where(
            QaReport.unit_id == unit_id, QaReport.decision != "pending",
            QaReport.decision != "superseded")) or 0  # fmt: skip
    assert status in (403, 409) and decided == 0, f"{status}: the reviewer reviewed their own work"


def test_reviewer_who_signed_the_po_cannot_decide(fenv: Env) -> None:
    """Control: a footprint that ``_acted_as_pm`` does cover."""
    x = fenv.user("pm", "qa_reviewer")
    world = _planned_unit(fenv.factory, fenv.settings, x.id, code="DUTY-2")
    cx, tx = client_for(fenv, x.email)
    assert _submit(cx, world, "100").status_code == 303
    with fenv.factory() as s:
        po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])).one()
    assert cx.post(f"/units/{world['unit']}/pos/{po.id}/sign",
                   data={"csrf_token": tx}).status_code == 303  # fmt: skip
    _drop_baselines(fenv, world["unit"])
    qa = qa_support.seed_qa(fenv.factory, world["unit"], pm_user_id=None)
    put(fenv.factory, world["unit"], qa=x)
    assert _decide(cx, tx, world["unit"], qa.report_id) in (403, 409)


def test_assigned_pm_with_reviewer_role_cannot_decide_own_unit(fenv: Env) -> None:
    x = fenv.user("pm", "qa_reviewer")
    qa = qa_support.make_qa_unit(fenv.factory, code="DUTY-3", pm_user_id=x.id)
    put(fenv.factory, qa.unit_id, qa=x)
    cx, tx = client_for(fenv, x.email)
    assert _decide(cx, tx, qa.unit_id, qa.report_id) == 403


def test_reviewer_role_removed_mid_session_cannot_decide(fenv: Env) -> None:
    admin = fenv.user("admin")
    rev = fenv.user("qa_reviewer")
    qa = qa_support.make_qa_unit(fenv.factory, code="DUTY-4")
    ca, ta = client_for(fenv, admin.email)
    cr, tr = client_for(fenv, rev.email)
    r = ca.post(f"/admin/users/{rev.id}/roles", data={"roles": "leasing", "csrf_token": ta})
    assert r.status_code == 303
    assert _decide(cr, tr, qa.unit_id, qa.report_id) == 403


def test_decide_with_report_of_another_unit_is_refused(fenv: Env) -> None:
    rev = fenv.user("qa_reviewer")
    a = qa_support.make_qa_unit(fenv.factory, code="DUTY-5A")
    b = qa_support.make_qa_unit(fenv.factory, code="DUTY-5B")
    put(fenv.factory, a.unit_id, qa=rev)
    cr, tr = client_for(fenv, rev.email)
    assert _decide(cr, tr, a.unit_id, b.report_id) in (404, 409)
    assert _decide(cr, tr, a.unit_id, a.old_report_id) in (404, 409)  # a superseded report


def test_reviewer_cannot_force_pass_of_a_flagged_report_without_a_note(fenv: Env) -> None:
    rev = fenv.user("qa_reviewer")
    qa = qa_support.make_qa_unit(fenv.factory, code="DUTY-6", result="flagged")
    put(fenv.factory, qa.unit_id, qa=rev)
    cr, tr = client_for(fenv, rev.email)
    for note in ("", "   ", "​​​", "ok"):
        r = cr.post(f"/units/{qa.unit_id}/qa/decide",
                    data={"report_id": qa.report_id, "decision": "pass", "note": note,
                          "csrf_token": tr})  # fmt: skip
        assert r.status_code in (400, 422), (note, r.status_code)
    with fenv.factory() as s:
        assert s.get(Unit, qa.unit_id).stage == "qa_review"  # type: ignore[union-attr]


# --- sweep: every state-changing route as anonymous and as a wrong-role user --------------------

SKIP = {"/login", "/logout"}


def _walk(routes: list[Any], prefix: str = "") -> set[str]:
    out: set[str] = set()
    for route in routes:
        methods = getattr(route, "methods", None)
        if methods is not None and hasattr(route, "path"):
            if methods & {"POST", "PUT", "PATCH", "DELETE"}:
                out.add(prefix + route.path)
        elif hasattr(route, "original_router"):
            sub = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            out |= _walk(route.original_router.routes, prefix + sub)
    return out


def _post_routes(env: Env) -> list[str]:
    return sorted(p for p in _walk(list(env.app.routes)) if p not in SKIP)


def _fill(path: str) -> str:
    import re

    return re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path)


def test_every_mutating_route_refuses_anonymous_and_wrong_role_and_changes_nothing(
    fenv: Env,
) -> None:
    qa = qa_support.make_qa_unit(fenv.factory, code="SWEEP-1")
    paths = _post_routes(fenv)
    assert len(paths) > 25, paths
    anon = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
    anon.__enter__()
    _OPEN.append(anon)
    anon_tok = csrf(anon)
    leasing = fenv.user("leasing")
    cl, tl = client_for(fenv, leasing.email)
    before = snapshot(fenv.engine)
    problems: list[str] = []
    for raw in paths:
        path = _fill(raw).replace("00000000-0000-0000-0000-000000000000", qa.unit_id, 1)
        for who, client, tok in (("anon", anon, anon_tok), ("anon-no-token", anon, ""),
                                 ("leasing", cl, tl)):  # fmt: skip
            for how in ("form", "header", "query"):
                kwargs: dict[str, Any] = {}
                url = path
                if how == "form":
                    kwargs["data"] = {"csrf_token": tok, "decision": "approve", "status": "done"}
                elif how == "header":
                    kwargs["headers"] = {"X-CSRF-Token": tok}
                    kwargs["data"] = {"decision": "approve"}
                else:
                    url += f"?csrf_token={tok}"
                    kwargs["files"] = {"file": ("a.csv", b"sku\n1\n", "text/csv")}
                r = client.post(url, **kwargs)
                if r.status_code >= 500:
                    problems.append(f"{who}/{how} {raw}: {r.status_code}")
                if who != "leasing" and r.status_code in (200, 204):
                    problems.append(f"{who}/{how} {raw}: {r.status_code}")
                if (
                    who == "leasing"
                    and r.status_code in (200, 204, 303)
                    and raw not in ("/units/{unit_id}/media",)
                ):
                    problems.append(f"{who}/{how} {raw}: {r.status_code}")
    assert not problems, problems[:20]
    assert snapshot(fenv.engine) == before, "a refused request changed the database"


def test_method_override_headers_do_not_turn_a_get_into_a_post(fenv: Env) -> None:
    rev = fenv.user("qa_reviewer")
    qa = qa_support.make_qa_unit(fenv.factory, code="DUTY-7")
    c, _ = client_for(fenv, rev.email)
    before = snapshot(fenv.engine)
    for header in ("X-HTTP-Method-Override", "X-Method-Override", "X-HTTP-Method"):
        r = c.get(f"/units/{qa.unit_id}/qa/decide", headers={header: "POST"})
        assert r.status_code in (404, 405), r.status_code
        r = c.request("PUT", f"/units/{qa.unit_id}/qa/decide")
        assert r.status_code in (404, 405, 403), r.status_code
    assert snapshot(fenv.engine) == before


def test_session_shared_by_two_requests_cannot_replay_a_stale_csrf_after_login(fenv: Env) -> None:
    u = fenv.user("pm")
    c = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
    c.__enter__()
    _OPEN.append(c)
    old = csrf(c)  # anonymous token
    assert fweb_login(c, u.email).status_code == 303
    qa = qa_support.make_qa_unit(fenv.factory, code="DUTY-8", pm_user_id=u.id)
    r = c.post(f"/units/{qa.unit_id}/qa/rerun", data={"csrf_token": old})
    assert r.status_code == 403, "the anonymous session's CSRF token worked after sign-in"
    assert _plan_support is not None and StageEvent is not None and _load is not None
