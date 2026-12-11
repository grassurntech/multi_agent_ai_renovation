# ruff: noqa: E501, B023, SIM105, B007  (written by the re-check QA agents; long scenario lines)
"""P3RC-AAUTH: unsynchronised and tight-barrier races on a SQLite **file** database opened by
``make_engine`` (as reno-web does), on every mutating route that can be reached.

No monkeypatched barrier inside the route (the earlier QA pass used those, and with ``BEGIN
IMMEDIATE`` they only prove the second request waits). Here N real HTTP requests on N threads are
released together by a barrier placed *before the request*, and the pair is run many times. Each
test asserts the invariant that must hold whatever the interleaving: no 5xx, one winner, no double
effect, never zero active admins.
"""

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_p3qa_aauth_race import _plan_support
from test_p3qa_aauth_support import Env, _load, csrf, put, settings_for
from test_p3qa_fweb_flows import _planned_unit, _submit
from test_p3qa_fweb_races import _in_progress
from test_p3qa_fweb_support import PASSWORD as FWEB_PASSWORD
from test_p3qa_fweb_support import login as fweb_login
from test_p3qa_fweb_support import post

from reno_agents import passwords
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import (
    Approval,
    Baseline,
    CostEntry,
    Job,
    Media,
    PurchaseOrder,
    QaReport,
    StageEvent,
    Task,
    Unit,
    User,
)
from reno_agents.media.store import LocalMediaStore
from reno_agents.web.app import create_app

qa_support = _load("qa_support")
TODAY = date(2026, 12, 1)
ROUNDS = 10


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)
    # one password for every user of this module (the fweb helpers sign in with FWEB_PASSWORD)
    monkeypatch.setitem(Env.user.__kwdefaults__, "password", FWEB_PASSWORD)
    for module in ("plan", "approvals", "pos", "tracking", "changes", "qa"):
        monkeypatch.setattr(f"reno_agents.web.routes.{module}.local_today", lambda _s: TODAY)


@pytest.fixture
def fenv(tmp_path: Path) -> Iterator[Env]:
    url = f"sqlite:///{tmp_path / 'rc.db'}"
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


def burst(calls: list[Callable[[], Any]]) -> list[Any]:
    """Run ``calls`` on threads released together; a status code or the exception each raised."""
    gate = threading.Barrier(len(calls))
    out: list[Any] = [None] * len(calls)

    def run(i: int) -> None:
        gate.wait()
        try:
            r = calls[i]()
            out[i] = getattr(r, "status_code", r)
        except BaseException as exc:  # noqa: BLE001
            out[i] = repr(exc)

    ts = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=60)
    return out


def no_5xx(statuses: list[Any], where: str) -> None:
    bad = [s for s in statuses if not isinstance(s, int) or s >= 500]
    assert not bad, f"{where}: {statuses}"


def post_to(c: TestClient, tok: str, path: str, **data: Any) -> Callable[[], Any]:
    return lambda: c.post(path, data={**data, "csrf_token": tok})


# --- user administration -----------------------------------------------------------------------


def active_admins(env: Env) -> list[str]:
    with env.factory() as s:
        return [
            u.id
            for u in s.scalars(select(User).where(User.active.is_(True)))
            if "admin" in (u.roles or [])
        ]


def test_two_admins_deactivate_each_other_unsynchronised(fenv: Env) -> None:
    seen: Counter[tuple[Any, ...]] = Counter()
    for _ in range(ROUNDS):
        a, b = fenv.user("admin"), fenv.user("admin")
        # fresh pair each round; earlier admins are deactivated by earlier rounds, keep one spare
        (ca, ta), (cb, tb) = client_for(fenv, a.email), client_for(fenv, b.email)
        with fenv.factory() as s:  # deactivate every other admin so the pair is the only admins
            for u in s.scalars(select(User)):
                if u.id not in (a.id, b.id) and "admin" in (u.roles or []):
                    u.active = False
            s.commit()
        st = burst([
            post_to(ca, ta, f"/admin/users/{b.id}/deactivate"),
            post_to(cb, tb, f"/admin/users/{a.id}/deactivate"),
        ])  # fmt: skip
        seen[tuple(sorted(map(str, st)))] += 1
        no_5xx(st, "deactivate each other")
        assert len(active_admins(fenv)) >= 1, st
    assert sum(seen.values()) == ROUNDS


def test_two_admins_remove_each_others_admin_role_unsynchronised(fenv: Env) -> None:
    for _ in range(ROUNDS):
        with fenv.factory() as s:
            for u in s.scalars(select(User)):
                u.active = False
            s.commit()
        a, b = fenv.user("admin", "pm"), fenv.user("admin", "pm")
        (ca, ta), (cb, tb) = client_for(fenv, a.email), client_for(fenv, b.email)
        st = burst([
            post_to(ca, ta, f"/admin/users/{b.id}/roles", roles="pm"),
            post_to(cb, tb, f"/admin/users/{a.id}/roles", roles="pm"),
        ])  # fmt: skip
        no_5xx(st, "strip each other's admin role")
        assert len(active_admins(fenv)) >= 1, st


def test_three_admin_cycle_leaves_one(fenv: Env) -> None:
    for _ in range(ROUNDS):
        with fenv.factory() as s:
            for u in s.scalars(select(User)):
                u.active = False
            s.commit()
        a, b, c = fenv.user("admin"), fenv.user("admin"), fenv.user("admin")
        (ca, ta), (cb, tb), (cc, tc) = (client_for(fenv, x.email) for x in (a, b, c))
        st = burst([
            post_to(ca, ta, f"/admin/users/{b.id}/deactivate"),
            post_to(cb, tb, f"/admin/users/{c.id}/deactivate"),
            post_to(cc, tc, f"/admin/users/{a.id}/deactivate"),
        ])  # fmt: skip
        no_5xx(st, "cycle")
        assert len(active_admins(fenv)) >= 1, st


def test_admin_deactivates_self_while_other_strips_role(fenv: Env) -> None:
    for _ in range(ROUNDS):
        with fenv.factory() as s:
            for u in s.scalars(select(User)):
                u.active = False
            s.commit()
        a, b = fenv.user("admin"), fenv.user("admin")
        (ca, ta), (cb, tb) = client_for(fenv, a.email), client_for(fenv, b.email)
        st = burst([
            post_to(ca, ta, f"/admin/users/{a.id}/deactivate"),
            post_to(cb, tb, f"/admin/users/{a.id}/roles", roles="pm"),
            post_to(cb, tb, f"/admin/users/{b.id}/deactivate"),
        ])  # fmt: skip
        no_5xx(st, "self + role + deactivate")
        assert len(active_admins(fenv)) >= 1, st


def test_login_racing_deactivate_never_leaves_a_working_session(fenv: Env) -> None:
    admin = fenv.user("admin")
    ca, ta = client_for(fenv, admin.email)
    for _ in range(ROUNDS):
        victim = fenv.user("pm")
        v = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
        v.__enter__()
        _OPEN.append(v)
        vt = csrf(v)
        st = burst([
            lambda: v.post("/login", data={"email": victim.email,
                                           "password": FWEB_PASSWORD,
                                           "csrf_token": vt}),
            post_to(ca, ta, f"/admin/users/{victim.id}/deactivate"),
        ])  # fmt: skip
        no_5xx(st, "login vs deactivate")
        assert v.get("/").status_code in (303, 401), f"deactivated user still signed in: {st}"


def test_login_racing_password_reset_old_session_dies(fenv: Env) -> None:
    admin = fenv.user("admin")
    ca, ta = client_for(fenv, admin.email)
    for i in range(ROUNDS):
        victim = fenv.user("pm")
        v = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
        v.__enter__()
        _OPEN.append(v)
        vt = csrf(v)
        st = burst([
            lambda: v.post("/login", data={"email": victim.email,
                                           "password": FWEB_PASSWORD,
                                           "csrf_token": vt}),
            post_to(ca, ta, f"/admin/users/{victim.id}/password", password=f"brand-new-pass-{i}-xx"),
        ])  # fmt: skip
        no_5xx(st, "login vs password reset")
        if st[0] == 303:  # signed in with the OLD password while it was being replaced
            assert v.get("/").status_code in (303, 401), "old-password session survived the reset"


# --- planned / in-progress unit routes ----------------------------------------------------------


def _pm_world(env: Env, email: str = "pm-rc@example.com") -> tuple[User, dict[str, Any]]:
    pm = env.user("pm", email=email)
    world = _in_progress(env.app, env.factory, env.settings, pm)
    return pm, world


def test_cost_and_invoice_double_submit_unsynchronised(fenv: Env) -> None:
    pm, world = _pm_world(fenv)
    for i in range(ROUNDS):
        (c1, t1), (c2, t2) = client_for(fenv, pm.email), client_for(fenv, pm.email)
        ref = f"RC-{i}"
        st = burst([
            post_to(c1, t1, f"/units/{world['unit']}/lines/{world['paint']}/cost",
                    kind="labor", amount="12.00", invoice_ref=ref),
            post_to(c2, t2, f"/units/{world['unit']}/lines/{world['paint']}/cost",
                    kind="labor", amount="12.00", invoice_ref=ref),
            post_to(c1, t1, f"/units/{world['unit']}/invoices", invoice_ref=f"INV-{i}",
                    kind="materials", total="5.00", **{f"split_{world['paint']}": "5.00"}),
            post_to(c2, t2, f"/units/{world['unit']}/invoices", invoice_ref=f"INV-{i}",
                    kind="materials", total="5.00", **{f"split_{world['paint']}": "5.00"}),
        ])  # fmt: skip
        no_5xx(st, "cost/invoice")
        with fenv.factory() as s:
            costs = (
                s.scalar(
                    select(func.count()).select_from(CostEntry).where(CostEntry.invoice_ref == ref)
                )
                or 0
            )
            invs = (
                s.scalar(
                    select(func.count())
                    .select_from(CostEntry)
                    .where(CostEntry.invoice_ref == f"INV-{i}")
                )
                or 0
            )
        assert costs == 1, (i, st, costs)
        assert invs == 1, (i, st, invs)


def test_task_status_conflicting_updates_unsynchronised(fenv: Env) -> None:
    pm, world = _pm_world(fenv)
    with fenv.factory() as s:
        task_ids = list(s.scalars(select(Task.id).where(Task.unit_id == world["unit"])))
    assert task_ids
    for _ in range(ROUNDS):
        (c1, t1), (c2, t2) = client_for(fenv, pm.email), client_for(fenv, pm.email)
        tid = task_ids[0]
        st = burst([
            post_to(c1, t1, f"/units/{world['unit']}/tasks/{tid}/status", status="done"),
            post_to(c2, t2, f"/units/{world['unit']}/tasks/{tid}/status", status="blocked"),
            post_to(c1, t1, f"/units/{world['unit']}/tasks/{tid}/status", status="in_progress"),
        ])  # fmt: skip
        no_5xx(st, "task status")
        with fenv.factory() as s:
            task = s.get(Task, tid)
            assert task is not None
            # internally consistent whatever the order: done <=> done_on; blocked <=> blocked_since
            assert (task.status == "done") == (task.done_on is not None), (
                task.status,
                task.done_on,
            )
            assert (task.status == "blocked") == (task.blocked_since is not None), task.status


def _add_after_media(env: Env, unit_id: str) -> None:
    with env.factory() as s:
        for room in ("Kitchen", "Bath 1"):
            s.add(Media(unit_id=unit_id, phase="after", room=room, kind="photo",
                        mime="image/jpeg", storage_key=f"{unit_id}/{room}.jpg",
                        sha256=(room.replace(" ", "") * 64)[:64], bytes=1))  # fmt: skip
        s.commit()


def test_complete_burst_is_one_event_and_one_job(fenv: Env) -> None:
    for i in range(6):
        pm = fenv.user("pm")
        world = _planned_unit(fenv.factory, fenv.settings, pm.id, code=f"RC-C{i}")
        with TestClient(fenv.app, follow_redirects=False) as c:
            assert fweb_login(c, pm.email).status_code == 303
            assert _submit(c, world, "100").status_code == 303
            with fenv.factory() as s:
                po = s.scalars(
                    select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])
                ).one()
            # sign twice at once
            (c1, t1), (c2, t2) = client_for(fenv, pm.email), client_for(fenv, pm.email)
            st = burst([post_to(c1, t1, f"/units/{world['unit']}/pos/{po.id}/sign"),
                        post_to(c2, t2, f"/units/{world['unit']}/pos/{po.id}/sign")])  # fmt: skip
            no_5xx(st, "sign")
            with fenv.factory() as s:
                s.get(Unit, world["unit"]).ready_by = date(
                    2027, 6, 30
                )  # work can't be marked complete without it
                s.commit()
            with fenv.factory() as s:
                signed = (
                    s.scalar(
                        select(func.count())
                        .select_from(StageEvent)
                        .where(
                            StageEvent.unit_id == world["unit"],
                            StageEvent.event == "first_po_signed",
                        )
                    )
                    or 0
                )
            assert signed == 1, st
            _add_after_media(fenv, world["unit"])
            st = burst([post_to(c1, t1, f"/units/{world['unit']}/complete"),
                        post_to(c2, t2, f"/units/{world['unit']}/complete"),
                        post_to(c1, t1, f"/units/{world['unit']}/complete")])  # fmt: skip
            no_5xx(st, "complete")
            with fenv.factory() as s:
                done = (
                    s.scalar(
                        select(func.count())
                        .select_from(StageEvent)
                        .where(
                            StageEvent.unit_id == world["unit"],
                            StageEvent.event == "work_completed",
                        )
                    )
                    or 0
                )
                jobs = (
                    s.scalar(
                        select(func.count())
                        .select_from(Job)
                        .where(Job.unit_id == world["unit"], Job.kind == "qa_unit")
                    )
                    or 0
                )
            assert (done, jobs) == (1, 1), (st, done, jobs)


def test_change_request_burst_only_one_pending(fenv: Env) -> None:
    pm = fenv.user("pm")
    world = _in_progress(fenv.app, fenv.factory, fenv.settings, pm)
    for _ in range(4):
        with fenv.factory() as s:  # the previous round's request is decided: start clean
            for ap in s.scalars(select(Approval).where(Approval.unit_id == world["unit"])):
                ap.decision = "rejected"
            s.commit()
        (c1, t1), (c2, t2) = client_for(fenv, pm.email), client_for(fenv, pm.email)
        form = {
            "description": "Water damage",
            "room": "Kitchen",
            "qty": "1",
            "qty_unit": "each",
            "tier": "high",
            "estimate": "9000",
            "labor_rate": "0",
        }
        st = burst([post_to(c1, t1, f"/units/{world['unit']}/changes", **form),
                    post_to(c2, t2, f"/units/{world['unit']}/changes", **form),
                    post_to(c1, t1, f"/units/{world['unit']}/changes", **form)])  # fmt: skip
        no_5xx(st, "changes")
        with fenv.factory() as s:
            pending = (
                s.scalar(
                    select(func.count())
                    .select_from(Approval)
                    .where(
                        Approval.unit_id == world["unit"],
                        Approval.kind == "change_request",
                        Approval.decision == "pending",
                    )
                )
                or 0
            )
        assert pending <= 1, st


def test_approval_decisions_unsynchronised(fenv: Env) -> None:
    ps = _plan_support()
    pm = fenv.user("pm")
    planned = ps.make_planned_unit(fenv.factory, fenv.settings, pm_user_id=pm.id)
    approval_id = ps.pending_change_request(fenv.factory, fenv.settings, planned, pm_id=pm.id)
    am = [fenv.user("asset_manager") for _ in range(3)]
    cl = [client_for(fenv, u.email) for u in am]
    with fenv.factory() as s:
        before = s.scalar(select(func.count()).select_from(Baseline)) or 0
    st = burst([
        post_to(cl[0][0], cl[0][1], f"/approvals/{approval_id}/decide", decision="approve", note=""),
        post_to(cl[1][0], cl[1][1], f"/approvals/{approval_id}/decide", decision="reject", note="no"),
        post_to(cl[2][0], cl[2][1], f"/approvals/{approval_id}/decide", decision="approve", note=""),
    ])  # fmt: skip
    no_5xx(st, "approval")
    with fenv.factory() as s:
        ap = s.get(Approval, approval_id)
        assert ap is not None
        added = (s.scalar(select(func.count()).select_from(Baseline)) or 0) - before
    assert st.count(303) == 1, st
    assert added == (1 if ap.decision == "approved" else 0), (st, ap.decision, added)


# --- QA --------------------------------------------------------------------------------------


def test_qa_decide_rerun_and_double_decide_unsynchronised(fenv: Env) -> None:
    pm = fenv.user("pm")
    for i in range(ROUNDS):
        world = qa_support.make_qa_unit(fenv.factory, code=f"RC-QA-{i}", pm_user_id=pm.id)
        reviewer = fenv.user("qa_reviewer")  # two tabs of the one assigned reviewer
        put(fenv.factory, world.unit_id, qa=reviewer)
        (c1, t1), (c2, t2), (c3, t3) = (client_for(fenv, u.email) for u in (reviewer, reviewer, pm))
        path = f"/units/{world.unit_id}/qa"
        st = burst([
            post_to(c1, t1, f"{path}/decide", report_id=world.report_id, decision="pass",
                    note="reviewed carefully"),
            post_to(c2, t2, f"{path}/decide", report_id=world.report_id, decision="fail",
                    note="reviewed carefully"),
            post_to(c3, t3, f"{path}/rerun"),
            post_to(c2, t2, f"{path}/rerun"),
        ])  # fmt: skip
        no_5xx(st, "qa")
        with fenv.factory() as s:
            decisions = (
                s.scalar(
                    select(func.count())
                    .select_from(StageEvent)
                    .where(
                        StageEvent.unit_id == world.unit_id,
                        StageEvent.event.in_(["qa_passed", "qa_failed"]),
                    )
                )
                or 0
            )
            decided = (
                s.scalar(
                    select(func.count())
                    .select_from(QaReport)
                    .where(
                        QaReport.unit_id == world.unit_id,
                        QaReport.decision.in_(["passed", "failed"]),
                    )
                )
                or 0
            )
        assert decisions <= 1 and decided <= 1 and decisions == decided, (st, decisions, decided)


def _upload_world(fenv: Env) -> tuple[Any, TestClient, str, TestClient, str, bytes, bytes]:
    seed = _load("seed_units")
    world = qa_support.make_qa_unit(fenv.factory, code="RC-UP-1")
    qa_user, uploader = fenv.user("qa_reviewer"), fenv.user("field_inspector")
    put(fenv.factory, world.unit_id, qa=qa_user, inspector=uploader)
    cq, tq = client_for(fenv, qa_user.email)
    cu, tu = client_for(fenv, uploader.email)
    return (world, cq, tq, cu, tu, seed.jpeg_bytes((64, 48), (200, 30, 30)),
            seed.jpeg_bytes((64, 48), (30, 200, 30)))  # fmt: skip


def _media_count(fenv: Env, unit_id: str) -> int:
    with fenv.factory() as s:
        return len(list(s.scalars(select(Media.id).where(Media.unit_id == unit_id))))


def _pass_qa(cq: TestClient, tq: str, world: Any) -> None:
    r = cq.post(f"/units/{world.unit_id}/qa/decide",
                data={"report_id": world.report_id, "decision": "pass",
                      "note": "reviewed carefully", "csrf_token": tq})  # fmt: skip
    assert r.status_code == 303, r.status_code


def test_second_file_of_one_upload_is_refused_once_qa_has_passed(
    fenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two files in one request; QA passes after file 1 is committed. File 2 must be refused (the
    record is closed and /leasing shows its media). The gate in ``_persist`` reads the unit with
    ``Session.get``; the session (``expire_on_commit=False``) still holds the copy loaded for file 1,
    so it can see the old stage. P3RC-AAUTH-3 if this fails."""
    import io

    import reno_agents.web.routes.uploads as up

    world, cq, tq, cu, tu, jpeg1, jpeg2 = _upload_world(fenv)
    real = up._ingest
    n = {"calls": 0}

    def ingest(*a: Any, **k: Any) -> Any:
        out = real(*a, **k)
        n["calls"] += 1
        if n["calls"] == 1:
            _pass_qa(cq, tq, world)
        return out

    monkeypatch.setattr(up, "_ingest", ingest)
    before = _media_count(fenv, world.unit_id)
    files = [("files", ("a.jpg", io.BytesIO(jpeg1), "image/jpeg")),
             ("files", ("b.jpg", io.BytesIO(jpeg2), "image/jpeg"))]  # fmt: skip
    r = cu.post(
        f"/units/{world.unit_id}/media?csrf_token={tu}",
        data={"phase": "after", "room": "Kitchen"},
        files=files,
    )
    assert r.status_code < 500, r.text[:300]
    with fenv.factory() as s:
        unit = s.get(Unit, world.unit_id)
    assert unit is not None and unit.stage == "ready_to_lease"
    added = _media_count(fenv, world.unit_id) - before
    assert added == 1, f"{added} files stored, the second after QA had passed"


def test_slow_store_put_does_not_let_a_file_in_after_qa_pass(
    fenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file; QA passes while the (slow) store write runs, after the stage gate was read and
    before the row is inserted. The comment on the gate says it covers "an upload that started
    before the pass and finished after it". P3RC-AAUTH-3 if this fails."""
    import io

    world, cq, tq, cu, tu, jpeg1, _ = _upload_world(fenv)
    real_put = LocalMediaStore.put

    def put(self: Any, key: str, data: bytes) -> Any:
        _pass_qa(cq, tq, world)  # a reviewer passes the unit while the bytes are being stored
        return real_put(self, key, data)

    monkeypatch.setattr(LocalMediaStore, "put", put)
    before = _media_count(fenv, world.unit_id)
    r = cu.post(f"/units/{world.unit_id}/media?csrf_token={tu}",
                data={"phase": "after", "room": "Kitchen"},
                files=[("files", ("a.jpg", io.BytesIO(jpeg1), "image/jpeg"))])  # fmt: skip
    assert r.status_code < 500, r.text[:300]
    added = _media_count(fenv, world.unit_id) - before
    assert added == 0, f"{added} file(s) stored on a unit whose QA had already passed"


# --- lock starvation: anonymous logins vs a writer -------------------------------------------------


def test_login_for_a_locked_account_does_not_hold_the_write_lock_while_hashing(
    fenv: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An anonymous caller who knows an email can serialise every writer: ``authenticate`` runs
    its UPDATE (taking SQLite's write lock) and then a ~100 ms scrypt before the request commits,
    even when the account is locked and the attempt is refused outright. P3RC-AAUTH-2."""
    import sqlite3

    from reno_agents.services import users as users_service

    victim = fenv.user("admin", email="boss@example.com")
    with fenv.factory() as s:  # lock the account
        row = s.get(User, victim.id)
        assert row is not None
        from datetime import UTC, datetime, timedelta

        row.locked_until = datetime.now(UTC) + timedelta(hours=1)
        s.commit()
    in_verify, release = threading.Event(), threading.Event()
    real = users_service.verify_password

    def slow(password: str, stored: str | None) -> bool:
        in_verify.set()
        release.wait(5)
        return real(password, stored)

    monkeypatch.setattr(users_service, "verify_password", slow)
    c = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
    c.__enter__()
    _OPEN.append(c)
    tok = csrf(c)
    t = threading.Thread(
        target=lambda: c.post("/login", data={"email": "boss@example.com", "password": "x" * 14,
                                              "csrf_token": tok}))  # fmt: skip
    t.start()
    assert in_verify.wait(5)
    other = sqlite3.connect(fenv.engine.url.database, timeout=0.3)
    try:
        other.isolation_level = None
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            held = False
        except sqlite3.OperationalError:
            held = True
    finally:
        other.close()
        release.set()
        t.join(10)
    assert not held, "login of a locked account holds the database write lock during scrypt"


def test_parallel_logins_do_not_starve_a_writer_into_a_500(fenv: Env) -> None:
    admin = fenv.user("admin", email="boss@example.com")
    other = fenv.user("admin")
    stop = threading.Event()
    codes: list[int] = []

    def flood() -> None:
        c = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
        c.__enter__()
        tok = csrf(c)
        while not stop.is_set():
            codes.append(
                c.post(
                    "/login",
                    data={"email": admin.email, "password": "wrong-" * 3, "csrf_token": tok},
                ).status_code
            )
        c.__exit__(None, None, None)

    ts = [threading.Thread(target=flood) for _ in range(24)]
    for t in ts:
        t.start()
    try:
        time.sleep(0.5)
        c, tok = client_for(fenv, other.email)
        worst = 0.0
        for i in range(5):
            t0 = time.time()
            r = c.post("/admin/users", data={"email": f"n{i}@example.com", "display_name": "n",
                                             "roles": "pm", "password": "a-long-pass-12345",
                                             "csrf_token": tok})  # fmt: skip
            worst = max(worst, time.time() - t0)
            assert r.status_code == 303, r.status_code
    finally:
        stop.set()
        for t in ts:
            t.join(30)
    assert worst < 10, f"a writer waited {worst:.1f}s behind anonymous logins"
    assert set(codes) <= {401, 429}, Counter(codes)


def test_lock_timeout_is_not_an_unhandled_500_with_sql(tmp_path: Path) -> None:
    """While another process holds the write lock past the busy timeout, a POST must fail
    cleanly (a 503-style page), not as the generic unexpected-error page, and leak no SQL."""
    import sqlite3

    url = f"sqlite:///{tmp_path / 'busy.db'}"
    settings = settings_for(tmp_path, database_url=url)
    eng = make_engine(url, connect_args={"timeout": 0.3})
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng)
    app = create_app(settings, factory, LocalMediaStore(settings.media_root))
    env = Env(app, factory, LocalMediaStore(settings.media_root), settings, eng)
    admin = env.user("admin")
    c = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    assert fweb_login(c, admin.email).status_code == 303
    tok = csrf(c)
    blocker = sqlite3.connect(tmp_path / "busy.db", timeout=5)
    blocker.isolation_level = None
    blocker.execute("BEGIN IMMEDIATE")
    try:
        r = c.post(f"/admin/users/{admin.id}/password",
                   data={"password": "another-long-pass-1", "csrf_token": tok})  # fmt: skip
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
        eng.dispose()
    assert r.status_code in (503, 409, 429), f"lock timeout surfaced as {r.status_code}"
    assert "SELECT" not in r.text and "UPDATE" not in r.text and "BEGIN" not in r.text
    _ = (Unit, Baseline, post)
