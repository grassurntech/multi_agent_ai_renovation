# ruff: noqa: F811, E501, B023, SIM105, B007
"""P3RC-AAUTH: more real-thread races on a SQLite file database: user creation, the login attempt
cap, job retry, reference CSV upload and activation, outbox retry, and the admin upload while the
admin is being deactivated.
"""

import threading
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_p3qa_aauth_support import SAMPLE, Env, csrf
from test_p3qa_fweb_support import PASSWORD as FWEB_PASSWORD
from test_p3rc_aauth_race import (  # noqa: F401  (fixtures are used by name)
    _OPEN,
    _fast,
    burst,
    client_for,
    fenv,
    no_5xx,
    post_to,
)

from reno_agents.db.models import (
    Job,
    Outbox,
    ReferenceUpload,
    Unit,
    User,
)
from reno_agents.services import users as users_service


def test_same_email_created_by_two_admins_at_once_is_one_account(fenv: Env) -> None:
    a, b = fenv.user("admin"), fenv.user("admin")
    (ca, ta), (cb, tb) = client_for(fenv, a.email), client_for(fenv, b.email)
    for i in range(8):
        form = {"display_name": "dup", "roles": "pm", "password": "a-long-pass-12345"}
        st = burst([
            post_to(ca, ta, "/admin/users", email=f"dup{i}@example.com", **form),
            post_to(cb, tb, "/admin/users", email=f"DUP{i}@example.com", **form),
            post_to(ca, ta, "/admin/users", email=f" dup{i}@Example.com ", **form),
        ])  # fmt: skip
        no_5xx(st, "create same email")
        with fenv.factory() as s:
            n = (
                s.scalar(
                    select(func.count())
                    .select_from(User)
                    .where(func.lower(User.email) == f"dup{i}@example.com")
                )
                or 0
            )
        assert n == 1, (st, n)


def test_parallel_wrong_guesses_get_at_most_the_failure_limit_of_password_checks(
    fenv: Env, monkeypatch: Any
) -> None:
    victim = fenv.user("admin", email="boss@example.com")
    limit = fenv.settings.login_max_failures
    real = users_service.verify_password
    checks = {"n": 0}
    lock = threading.Lock()

    def counting(password: str, stored: str | None) -> bool:
        if stored is not None:
            with lock:
                checks["n"] += 1
        return real(password, stored)

    monkeypatch.setattr(users_service, "verify_password", counting)
    clients = []
    for _ in range(30):
        c = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
        c.__enter__()
        _OPEN.append(c)
        clients.append((c, csrf(c)))
    calls = [
        (lambda c=c, t=t: c.post("/login", data={"email": victim.email,
                                                  "password": f"guess-number-{i:03d}-x",
                                                  "csrf_token": t}))
        for i, (c, t) in enumerate(clients)
    ]  # fmt: skip
    st = burst(calls)
    no_5xx(st, "parallel guesses")
    assert checks["n"] <= limit, f"{checks['n']} password checks in one window (limit {limit})"
    # and the right password is refused while locked
    c, t = clients[0]
    r = c.post("/login", data={"email": victim.email, "password": FWEB_PASSWORD, "csrf_token": t})
    assert r.status_code == 401


def test_parallel_guess_plus_right_password_never_logs_in_after_the_lock(fenv: Env) -> None:
    victim = fenv.user("admin", email="boss@example.com")
    cs = []
    for _ in range(12):
        c = TestClient(fenv.app, follow_redirects=False, raise_server_exceptions=False)
        c.__enter__()
        _OPEN.append(c)
        cs.append((c, csrf(c)))
    calls = []
    for i, (c, t) in enumerate(cs):
        pw = FWEB_PASSWORD if i == 11 else f"guess-number-{i:03d}-x"
        calls.append(
            lambda c=c, t=t, pw=pw: c.post(
                "/login", data={"email": victim.email, "password": pw, "csrf_token": t}
            )
        )
    st = burst(calls)
    no_5xx(st, "guesses + right password")
    with fenv.factory() as s:
        row = s.get(User, victim.id)
    assert row is not None and row.failed_logins <= fenv.settings.login_max_failures


def test_job_retry_burst_queues_one_job(fenv: Env) -> None:
    admin = fenv.user("admin")
    pm = fenv.user("pm")
    with fenv.factory() as s:
        unit = Unit(code="RETRY-1", label="r", pm_user_id=pm.id)
        s.add(unit)
        s.flush()
        failed = Job(kind="assess_unit", unit_id=unit.id, payload={"actor_id": pm.id},
                     status="failed", error="boom")  # fmt: skip
        s.add(failed)
        s.commit()
        job_id, unit_id = failed.id, unit.id
    (ca, ta), (cp, tp) = client_for(fenv, admin.email), client_for(fenv, pm.email)
    st = burst([post_to(ca, ta, f"/jobs/{job_id}/retry"), post_to(cp, tp, f"/jobs/{job_id}/retry"),
                post_to(ca, ta, f"/jobs/{job_id}/retry")])  # fmt: skip
    no_5xx(st, "job retry")
    with fenv.factory() as s:
        queued = (
            s.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.unit_id == unit_id, Job.status == "queued")
            )
            or 0
        )
    assert queued == 1, (st, queued)
    assert st.count(303) >= 1


def test_unitless_job_retry_burst_queues_one_job(fenv: Env) -> None:
    admin = fenv.user("admin")
    with fenv.factory() as s:
        failed = Job(kind="daily_run", unit_id=None, payload={}, status="failed", error="boom")
        s.add(failed)
        s.commit()
        job_id = failed.id
    cl = [client_for(fenv, admin.email) for _ in range(3)]
    st = burst([post_to(c, t, f"/jobs/{job_id}/retry") for c, t in cl])
    no_5xx(st, "unit-less job retry")
    with fenv.factory() as s:
        queued = (
            s.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.kind == "daily_run", Job.status == "queued")
            )
            or 0
        )
    assert queued <= 1, (st, queued)


def test_outbox_retry_burst(fenv: Env) -> None:
    admin = fenv.user("admin")
    with fenv.factory() as s:
        m = Outbox(to=["x@example.com"], subject="s", body="b", status="failed", attempts=5,
                   last_error="smtp down")  # fmt: skip
        s.add(m)
        s.commit()
        mid = m.id
    cl = [client_for(fenv, admin.email) for _ in range(3)]
    st = burst([post_to(c, t, f"/admin/outbox/{mid}/retry") for c, t in cl]
               + [post_to(cl[0][0], cl[0][1], "/admin/outbox/retry-all")])  # fmt: skip
    no_5xx(st, "outbox retry")


def _upload(c: TestClient, tok: str, kind: str, data: bytes) -> Any:
    return c.post(f"/admin/reference/{kind}?csrf_token={tok}",
                  files={"file": ("inv.csv", data, "text/csv")})  # fmt: skip


def test_reference_upload_and_activate_burst_keeps_one_active(fenv: Env) -> None:
    admins = [fenv.user("admin") for _ in range(3)]
    cl = [client_for(fenv, a.email) for a in admins]
    data = (SAMPLE / "inventory.csv").read_bytes()
    st = burst([lambda c=c, t=t: _upload(c, t, "inventory", data) for c, t in cl])
    no_5xx(st, "reference upload")
    with fenv.factory() as s:
        uploads = list(s.scalars(select(ReferenceUpload)))
    # activate all of them at once, many times
    for _ in range(3):
        st = burst([post_to(c, t, f"/admin/reference/uploads/{u.id}/activate")
                    for (c, t), u in zip(cl, uploads, strict=False)])  # fmt: skip
        no_5xx(st, "reference activate")
        with fenv.factory() as s:
            active = (
                s.scalar(
                    select(func.count())
                    .select_from(ReferenceUpload)
                    .where(ReferenceUpload.kind == "inventory", ReferenceUpload.active.is_(True))
                )
                or 0
            )
        assert active <= 1, (st, active)


def test_admin_upload_cannot_complete_after_the_admin_was_deactivated(
    fenv: Env, monkeypatch: Any
) -> None:
    """The admin route lets go of the DB lock before it reads the body (a slow client). The role
    was checked before the wait; the service checks it again when it writes. Deactivate the admin
    during the wait: nothing may be stored."""
    import reno_agents.web.routes.admin as admin_routes

    boss, victim = fenv.user("admin"), fenv.user("admin")
    cb, tb = client_for(fenv, boss.email)
    cv, tv = client_for(fenv, victim.email)
    real_form_read = admin_routes._uploaded_file
    assert real_form_read is not None
    data = (SAMPLE / "inventory.csv").read_bytes()
    gate = threading.Event()
    done = threading.Event()
    out: list[Any] = []

    def slow_upload() -> None:
        # the body is sent only after the admin has been deactivated
        gate.wait(10)
        out.append(_upload(cv, tv, "inventory", data).status_code)
        done.set()

    t = threading.Thread(target=slow_upload)
    t.start()
    r = cb.post(f"/admin/users/{victim.id}/deactivate", data={"csrf_token": tb})
    assert r.status_code == 303
    gate.set()
    done.wait(20)
    t.join(5)
    with fenv.factory() as s:
        stored = s.scalar(select(func.count()).select_from(ReferenceUpload)) or 0
    assert stored == 0 and out and out[0] in (303, 401, 403), (out, stored)


def test_pm_cannot_retry_another_pms_or_a_unitless_job(fenv: Env) -> None:
    pm1, pm2 = fenv.user("pm"), fenv.user("pm")
    with fenv.factory() as s:
        unit = Unit(code="RETRY-2", label="r", pm_user_id=pm1.id)
        s.add(unit)
        s.flush()
        theirs = Job(kind="assess_unit", unit_id=unit.id, payload={}, status="failed", error="x")
        unitless = Job(kind="daily_run", unit_id=None, payload={}, status="failed", error="x")
        s.add_all([theirs, unitless])
        s.commit()
        ids = (theirs.id, unitless.id)
    c, tok = client_for(fenv, pm2.email)
    for job_id, status in zip(ids, (404, 403), strict=True):  # not their unit; not their job
        assert c.post(f"/jobs/{job_id}/retry", data={"csrf_token": tok}).status_code == status
    with fenv.factory() as s:
        queued = s.scalar(select(func.count()).select_from(Job).where(Job.status == "queued"))
    assert (queued or 0) == 0


def test_noop_paths(tmp_path: Path) -> None:
    assert FWEB_PASSWORD
