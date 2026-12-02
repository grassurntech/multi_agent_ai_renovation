"""P3QA adversarial: two people act at once (Review Focus 2) on a **file** SQLite database.

The default ``RENO_DATABASE_URL`` is SQLite, where ``SELECT ... FOR UPDATE`` is silently dropped
and pysqlite opens a transaction only at the first write. So "lock the row, re-read, check, write"
does not serialise two requests: both can read the old state before either commits.

Each test runs two real HTTP requests on two threads. A barrier is placed *after* the route has
done its reads and checks and *before* the service writes: with working row locks the second
request would block in its locked read and never reach the barrier (the barrier times out and the
first request proceeds alone), so these tests pass on a database that really locks. Each test
asserts the safe outcome: exactly one action wins.
"""

import contextlib
import sys
import threading
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_p3qa_aauth_support import (
    COOKIE,
    Env,
    _load,
    csrf,
    login,
    settings_for,
)

from reno_agents import passwords
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Approval, Baseline, StageEvent, Task, User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import users as user_service
from reno_agents.web.app import create_app

qa_support = _load("qa_support")
BARRIER_WAIT_S = 5.0  # generous on a loaded CI box; only waited out once locking works


@pytest.fixture(autouse=True)
def _cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "SCRYPT_N", 2**8)


@pytest.fixture
def file_env(tmp_path: Path) -> Iterator[Env]:
    url = f"sqlite:///{tmp_path / 'race.db'}"
    settings = settings_for(tmp_path, database_url=url)
    eng = make_engine(url)
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng)
    store = LocalMediaStore(settings.media_root)
    app = create_app(settings, factory, store)
    try:
        yield Env(app, factory, store, settings, eng)
    finally:
        for client in _OPEN:
            client.__exit__(None, None, None)
        _OPEN.clear()
        eng.dispose()


_OPEN: list[TestClient] = []


def _gate(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> None:
    """Make ``module.name`` wait (bounded) until both requests have reached it."""
    real: Callable[..., Any] = getattr(module, name)
    barrier = threading.Barrier(2)

    def gated(*args: Any, **kwargs: Any) -> Any:
        # A broken barrier means the other request is blocked on a real lock: carry on alone.
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=BARRIER_WAIT_S)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, gated)


def _signed_in_client(env: Env, email: str) -> TestClient:
    client = TestClient(env.app, follow_redirects=False)
    client.__enter__()
    _OPEN.append(client)  # closed by the file_env fixture
    assert login(client, email).status_code == 303
    return client


def _both(calls: list[Callable[[], int]]) -> list[int]:
    results: list[int] = [0] * len(calls)

    def run(i: int) -> None:
        results[i] = calls[i]()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-AAUTH-3: on SQLite two QA reviewers deciding at once both succeed (pass AND "
    "fail recorded, double stage events); FOR UPDATE is a no-op there",
)
def test_two_reviewers_deciding_at_once_one_wins(
    file_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import reno_agents.services.qa_review as qa_service

    env = file_env
    pm = env.user("pm")
    r1, r2 = env.user("qa_reviewer"), env.user("qa_reviewer")
    world = qa_support.make_qa_unit(env.factory, pm_user_id=pm.id)
    c1, c2 = _signed_in_client(env, r1.email), _signed_in_client(env, r2.email)
    t1, t2 = csrf(c1), csrf(c2)
    _gate(monkeypatch, qa_service, "apply_event")

    def decide(client: TestClient, token: str, decision: str) -> Callable[[], int]:
        return lambda: client.post(
            f"/units/{world.unit_id}/qa/decide",
            data={"report_id": world.report_id, "decision": decision,
                  "note": "reviewed carefully", "csrf_token": token},
        ).status_code  # fmt: skip

    statuses = _both([decide(c1, t1, "pass"), decide(c2, t2, "fail")])
    with env.factory() as s:
        decisions = s.scalar(
            select(func.count())
            .select_from(StageEvent)
            .where(StageEvent.unit_id == world.unit_id,
                   StageEvent.event.in_(["qa_passed", "qa_failed"]))
        )  # fmt: skip
    assert sorted(statuses)[0] == 303 and sorted(statuses)[1] in (403, 409), statuses
    assert decisions == 1, f"{decisions} QA decisions recorded for one report: {statuses}"


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-AAUTH-4: on SQLite two admins deactivating each other at once both succeed, "
    "leaving no active admin (the last-admin rule's FOR UPDATE is a no-op there)",
)
def test_two_admins_removing_each_other_leave_an_admin(
    file_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = file_env
    a, b = env.user("admin"), env.user("admin")
    ca, cb = _signed_in_client(env, a.email), _signed_in_client(env, b.email)
    ta, tb = csrf(ca), csrf(cb)
    real_count = user_service._other_active_admins
    barrier = threading.Barrier(2)

    def gated_count(s: Any, user_id: str) -> int:
        n = real_count(s, user_id)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=BARRIER_WAIT_S)
        return n

    monkeypatch.setattr(user_service, "_other_active_admins", gated_count)
    statuses = _both([
        lambda: ca.post(f"/admin/users/{b.id}/deactivate", data={"csrf_token": ta}).status_code,
        lambda: cb.post(f"/admin/users/{a.id}/deactivate", data={"csrf_token": tb}).status_code,
    ])  # fmt: skip
    with env.factory() as s:
        active_admins = [
            u.email for u in s.scalars(select(User).where(User.active.is_(True)))
            if "admin" in (u.roles or [])
        ]  # fmt: skip
    assert active_admins, f"no active admin left: {statuses}"


def test_sequential_double_submit_is_one_effect(file_env: Env) -> None:
    """Control: the same double decide, one after the other, is one win and one 409."""
    env = file_env
    pm = env.user("pm")
    r1, r2 = env.user("qa_reviewer"), env.user("qa_reviewer")
    world = qa_support.make_qa_unit(env.factory, pm_user_id=pm.id)
    c1, c2 = _signed_in_client(env, r1.email), _signed_in_client(env, r2.email)
    data = {"report_id": world.report_id, "note": "reviewed carefully"}
    first = c1.post(f"/units/{world.unit_id}/qa/decide",
                    data={**data, "decision": "pass", "csrf_token": csrf(c1)})  # fmt: skip
    second = c2.post(f"/units/{world.unit_id}/qa/decide",
                     data={**data, "decision": "fail", "csrf_token": csrf(c2)})  # fmt: skip
    assert (first.status_code, second.status_code) == (303, 409)
    assert COOKIE in c1.cookies


def _plan_support() -> Any:
    """``tests/web/plan_support.py`` imports ``csrf`` from its conftest: give it a stub."""
    stub = types.ModuleType("conftest")
    stub.csrf = csrf  # type: ignore[attr-defined]
    saved = sys.modules.get("conftest")
    sys.modules["conftest"] = stub
    try:
        return _load("plan_support")
    finally:
        if saved is not None:
            sys.modules["conftest"] = saved
        else:
            del sys.modules["conftest"]


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-AAUTH-5: on SQLite two simultaneous decisions on one change request both get "
    "303: approve+approve applies it twice (2 new baselines, duplicate tasks); approve+reject "
    "tells the rejecting asset manager 'done' while the change is applied",
)
@pytest.mark.parametrize("decisions", [("approve", "approve"), ("approve", "reject")])
def test_two_asset_managers_deciding_one_change_request(
    file_env: Env, monkeypatch: pytest.MonkeyPatch, decisions: tuple[str, str]
) -> None:
    import reno_agents.web.routes.approvals as approvals_routes

    ps = _plan_support()
    monkeypatch.setattr(approvals_routes, "local_today", lambda settings: ps.TODAY)
    env = file_env
    pm = env.user("pm")
    planned = ps.make_planned_unit(env.factory, env.settings, pm_user_id=pm.id)
    approval_id = ps.pending_change_request(env.factory, env.settings, planned, pm_id=pm.id)
    with env.factory() as s:
        baselines_before = s.scalar(select(func.count()).select_from(Baseline)) or 0
        tasks_before = s.scalar(select(func.count()).select_from(Task)) or 0
    m1, m2 = env.user("asset_manager"), env.user("asset_manager")
    c1, c2 = _signed_in_client(env, m1.email), _signed_in_client(env, m2.email)
    t1, t2 = csrf(c1), csrf(c2)
    _gate(monkeypatch, approvals_routes, "decide_change_request")

    def decide(client: TestClient, token: str, decision: str) -> Callable[[], int]:
        return lambda: (
            client.post(
                f"/approvals/{approval_id}/decide",
                data={"decision": decision, "note": "", "csrf_token": token},
            ).status_code
        )

    statuses = _both([decide(c1, t1, decisions[0]), decide(c2, t2, decisions[1])])
    with env.factory() as s:
        approval = s.get(Approval, approval_id)
        assert approval is not None
        baselines = (s.scalar(select(func.count()).select_from(Baseline)) or 0) - baselines_before
        tasks = (s.scalar(select(func.count()).select_from(Task)) or 0) - tasks_before
        final = approval.decision
    applied = baselines > 0 or tasks > 0
    seen = {"statuses": statuses, "final": final, "new_baselines": baselines, "new_tasks": tasks}
    assert sorted(statuses) == [303, 409], seen
    assert applied == (final == "approved"), seen
    assert baselines <= 1, seen
