# ruff: noqa: F811  (pytest fixtures imported from test_p3qa_fweb_support)
"""P3QA-FWEB: Review Focus 2 with real concurrency — two requests on one unit at the same time.

The web tests elsewhere check a *stale* second request (sequential). Here two browsers send their
request together, on a SQLite **file** database opened the way ``reno-web`` opens it
(``make_engine``: WAL, default busy timeout). A barrier inside the route holds both requests
until both have passed the route's own "still pending?" check, which is the window two people
clicking at the same moment hit. Expected (plan, Review Focus 2): one action wins, the other gets
409 "this unit changed, reload", and there is no double effect.
"""

import contextlib
import threading
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_fweb_flows import _planned_unit, _submit
from test_p3qa_fweb_support import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    csrf,
    login,
    make_settings,
    post,
    qa_fast_hashing,
)

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Approval, Baseline, PurchaseOrder, StageEvent, Unit, User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

TODAY = date(2026, 12, 1)


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("plan", "approvals", "pos", "tracking", "changes"):
        monkeypatch.setattr(f"reno_agents.web.routes.{module}.local_today", lambda _s: TODAY)


@pytest.fixture
def file_settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, database_url=f"sqlite:///{tmp_path / 'race.sqlite3'}")


@pytest.fixture
def file_engine(file_settings: Settings) -> Iterator[Engine]:
    eng = make_engine(file_settings.database_url)  # as reno-web does
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def file_factory(file_engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(file_engine)


@pytest.fixture
def file_app(file_settings: Settings, file_factory: sessionmaker[Session]) -> FastAPI:
    return create_app(file_settings, file_factory, LocalMediaStore(file_settings.media_root))


def _user(factory: sessionmaker[Session], email: str, *roles: str) -> User:
    with factory() as s:
        user = create_user(s, email=email, display_name=email, roles=list(roles), password=PASSWORD)
        s.commit()
        return user


def _together(
    monkeypatch: pytest.MonkeyPatch, module: str, name: str, parties: int = 2
) -> threading.Barrier:
    """Wrap ``module.name`` so each call waits until ``parties`` calls have arrived."""
    import importlib

    target = importlib.import_module(module)
    real: Callable[..., Any] = getattr(target, name)
    barrier = threading.Barrier(parties, timeout=3)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()  # a request refused before this point just goes on
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapped)
    return barrier


def _race(calls: list[Callable[[], Any]]) -> list[Any]:
    results: list[Any] = [None] * len(calls)

    def run(i: int) -> None:
        try:
            results[i] = calls[i]()
        except BaseException as exc:  # noqa: BLE001 - reported below
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def _decide_twice(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, list[Any]]:
    pm = _user(file_factory, "pm@example.com", "pm")
    am1 = _user(file_factory, "am1@example.com", "asset_manager")
    am2 = _user(file_factory, "am2@example.com", "asset_manager")
    world = _planned_unit(file_factory, file_settings, pm.id)
    with TestClient(file_app, follow_redirects=False) as c:
        assert login(c, pm.email).status_code == 303
        assert _submit(c, world, "20000").status_code == 303
    with file_factory() as s:
        approval = s.scalars(select(Approval).where(Approval.unit_id == world["unit"])).one()
    clients = [TestClient(file_app, follow_redirects=False, raise_server_exceptions=False)
               for _ in range(2)]  # fmt: skip
    for client, am in zip(clients, (am1, am2), strict=True):
        client.__enter__()
        assert login(client, am.email).status_code == 303
    tokens = [csrf(c) for c in clients]
    _together(monkeypatch, "reno_agents.web.routes.approvals", "decide_am_approval")
    path = f"/approvals/{approval.id}/decide"
    try:
        results = _race(
            [
                lambda c=c, t=t: c.post(path, data={"decision": "approve", "csrf_token": t})
                for c, t in zip(clients, tokens, strict=True)
            ]
        )
    finally:
        for client in clients:
            client.__exit__(None, None, None)
    return world["unit"], results


def test_two_asset_managers_approve_at_once_has_no_double_effect(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit_id, results = _decide_twice(file_app, file_factory, file_settings, monkeypatch)
    with file_factory() as s:
        approved = s.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == unit_id, StageEvent.event == "am_approved"
            )
        ).all()
        baselines = s.scalars(select(Baseline).where(Baseline.unit_id == unit_id)).all()
        pos = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == unit_id)).all()
        unit = s.get(Unit, unit_id)
    assert unit is not None and unit.stage == "approved"
    assert len(approved) == 1, [r.status_code for r in results if hasattr(r, "status_code")]
    assert len(baselines) == 1
    assert len(pos) == 1


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-3: losing concurrent decide is 422 'already has a roadmap', not 409",
)
def test_two_asset_managers_approve_at_once_loser_gets_409(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, results = _decide_twice(file_app, file_factory, file_settings, monkeypatch)
    statuses = sorted(r.status_code for r in results)
    assert statuses == [303, 409], statuses


def _complete_twice(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[Any], list[Any], list[Any]]:
    from reno_agents.db.models import Job, Media

    pm = _user(file_factory, "pm@example.com", "pm")
    world = _planned_unit(file_factory, file_settings, pm.id)
    with TestClient(file_app, follow_redirects=False) as c:
        assert login(c, pm.email).status_code == 303
        assert _submit(c, world, "100").status_code == 303
        with file_factory() as s:
            po = s.scalars(
                select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])
            ).one()
        assert post(c, f"/units/{world['unit']}/pos/{po.id}/sign").status_code == 303
    with file_factory() as s:
        for room in ("Kitchen", "Bath 1"):
            s.add(
                Media(
                    unit_id=world["unit"],
                    phase="after",
                    room=room,
                    kind="photo",
                    mime="image/jpeg",
                    storage_key=f"{world['unit']}/{room}.jpg",
                    sha256=(room.replace(" ", "") * 64)[:64],
                    bytes=1,
                )
            )
        s.commit()
    clients = [TestClient(file_app, follow_redirects=False, raise_server_exceptions=False)
               for _ in range(2)]  # fmt: skip
    for client in clients:
        client.__enter__()
        assert login(client, pm.email).status_code == 303
    tokens = [csrf(c) for c in clients]
    _together(monkeypatch, "reno_agents.web.routes.tracking", "mark_work_complete")
    path = f"/units/{world['unit']}/complete"
    try:
        results = _race(
            [
                lambda c=c, t=t: c.post(path, data={"csrf_token": t})
                for c, t in zip(clients, tokens, strict=True)
            ]
        )
    finally:
        for client in clients:
            client.__exit__(None, None, None)
    with file_factory() as s:
        events = s.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == world["unit"], StageEvent.event == "work_completed"
            )
        ).all()
        jobs = s.scalars(select(Job).where(Job.unit_id == world["unit"])).all()
    statuses = sorted(getattr(r, "status_code", repr(r)) for r in results)
    return list(events), list(jobs), statuses


def test_complete_clicked_twice_at_once_enqueues_one_qa_job(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, jobs, statuses = _complete_twice(file_app, file_factory, file_settings, monkeypatch)
    assert len(jobs) == 1, statuses  # the unfinished-job unique index holds


def test_decide_race_statuses_are_recorded(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever the loser gets, the winner is a plain redirect to the inbox."""
    _, results = _decide_twice(file_app, file_factory, file_settings, monkeypatch)
    assert any(getattr(r, "status_code", None) == 303 for r in results), results
    for r in results:
        assert not isinstance(r, BaseException), r
        if r.status_code != 303:
            assert r.status_code in (409, 422)  # never a 500, never a second success
            assert "INSERT" not in r.text and "UPDATE" not in r.text  # no SQL in the page


def _two_clients(app: FastAPI, *emails: str) -> list[TestClient]:
    clients = []
    for email in emails:
        client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
        client.__enter__()
        assert login(client, email).status_code == 303
        clients.append(client)
    return clients


def _post_together(clients: list[TestClient], path: str, data: dict[str, Any]) -> list[Any]:
    tokens = [csrf(c) for c in clients]
    try:
        return _race(
            [
                lambda c=c, t=t: c.post(path, data={**data, "csrf_token": t})
                for c, t in zip(clients, tokens, strict=True)
            ]
        )
    finally:
        for client in clients:
            client.__exit__(None, None, None)


def _in_progress(
    app: FastAPI, factory: sessionmaker[Session], settings: Settings, pm: User
) -> dict[str, Any]:
    world = _planned_unit(factory, settings, pm.id)
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, pm.email).status_code == 303
        assert _submit(c, world, "100").status_code == 303
        with factory() as s:
            po = s.scalars(
                select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])
            ).one()
        world["po"] = po.id
        assert post(c, f"/units/{world['unit']}/pos/{po.id}/sign").status_code == 303
    return world


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-5: the same invoice submitted twice at once is recorded twice on SQLite",
)
def test_same_invoice_twice_at_once_is_recorded_once(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.db.models import CostEntry

    pm = _user(file_factory, "pm@example.com", "pm")
    world = _in_progress(file_app, file_factory, file_settings, pm)
    clients = _two_clients(file_app, pm.email, pm.email)
    _together(monkeypatch, "reno_agents.web.routes.tracking", "record_invoice")
    results = _post_together(
        clients,
        f"/units/{world['unit']}/invoices",
        {"invoice_ref": "INV-77", "kind": "materials", "total": "50.00",
         f"split_{world['paint']}": "50.00"},
    )  # fmt: skip
    with file_factory() as s:
        entries = s.scalars(select(CostEntry).where(CostEntry.invoice_ref == "INV-77")).all()
    statuses = sorted(getattr(r, "status_code", repr(r)) for r in results)
    assert len(entries) == 1, (statuses, [e.amount for e in entries])


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-4: two concurrent 'complete' clicks write two work_completed events",
)
def test_complete_twice_at_once_writes_one_stage_event(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, _, statuses = _complete_twice(file_app, file_factory, file_settings, monkeypatch)
    assert len(events) == 1, statuses


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-4: two concurrent PO signs write two first_po_signed events on SQLite",
)
def test_sign_po_twice_at_once_writes_one_stage_event(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm = _user(file_factory, "pm@example.com", "pm")
    world = _planned_unit(file_factory, file_settings, pm.id)
    with TestClient(file_app, follow_redirects=False) as c:
        assert login(c, pm.email).status_code == 303
        assert _submit(c, world, "100").status_code == 303
    with file_factory() as s:
        po = s.scalars(select(PurchaseOrder).where(PurchaseOrder.unit_id == world["unit"])).one()
    clients = _two_clients(file_app, pm.email, pm.email)
    _together(monkeypatch, "reno_agents.web.routes.pos", "sign_po")
    results = _post_together(clients, f"/units/{world['unit']}/pos/{po.id}/sign", {})
    with file_factory() as s:
        signed = s.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == world["unit"], StageEvent.event == "first_po_signed"
            )
        ).all()
    statuses = sorted(getattr(r, "status_code", repr(r)) for r in results)
    assert len(signed) == 1, statuses


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-5: the double-click cost guard lets two concurrent posts both record",
)
def test_same_cost_twice_at_once_is_recorded_once(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    file_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reno_agents.db.models import CostEntry

    pm = _user(file_factory, "pm@example.com", "pm")
    world = _in_progress(file_app, file_factory, file_settings, pm)
    clients = _two_clients(file_app, pm.email, pm.email)
    _together(monkeypatch, "reno_agents.web.routes.tracking", "record_cost")
    results = _post_together(
        clients,
        f"/units/{world['unit']}/lines/{world['paint']}/cost",
        {"kind": "labor", "amount": "75.00", "invoice_ref": "C-1"},
    )
    with file_factory() as s:
        entries = s.scalars(select(CostEntry).where(CostEntry.invoice_ref == "C-1")).all()
    statuses = sorted(getattr(r, "status_code", repr(r)) for r in results)
    assert len(entries) == 1, statuses


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-4: two reviewers failing one report at once double the rework tasks",
)
def test_two_reviewers_fail_at_once_one_decision(
    file_app: FastAPI,
    file_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    from reno_agents.db.models import Task

    spec = importlib.util.spec_from_file_location(
        "_p3qa_fweb_races_qa_support",
        Path(__file__).resolve().parents[1] / "web" / "qa_support.py",
    )
    assert spec and spec.loader
    qa_support = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qa_support)
    world = qa_support.make_qa_unit(file_factory, code="RACE-QA")
    _user(file_factory, "qa1@example.com", "qa_reviewer")
    _user(file_factory, "qa2@example.com", "qa_reviewer")
    clients = _two_clients(file_app, "qa1@example.com", "qa2@example.com")
    _together(monkeypatch, "reno_agents.web.routes.qa", "decide_qa")
    results = _post_together(
        clients,
        f"/units/{world.unit_id}/qa/decide",
        {"report_id": world.report_id, "decision": "fail", "note": "redo it"},
    )
    with file_factory() as s:
        failed = s.scalars(
            select(StageEvent).where(
                StageEvent.unit_id == world.unit_id, StageEvent.event == "qa_failed"
            )
        ).all()
        rework = s.scalars(
            select(Task).where(Task.unit_id == world.unit_id, Task.rework.is_(True))
        ).all()
    statuses = sorted(getattr(r, "status_code", repr(r)) for r in results)
    assert len(failed) == 1, (statuses, len(rework))
    assert statuses == [303, 409]
