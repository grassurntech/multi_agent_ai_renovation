"""Races on the plan draft save, on a real SQLite file (user testing batch 1).

Each test states the behaviour a safe app would have. A failing test is a finding.
"""

import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from plan_support import (
    full_form,
    make_planned_unit,
    pin_today,  # noqa: F401  (fixture)
)
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine
from reno_agents.db.models import Approval, ScopeLine, Unit, User
from reno_agents.web.routes import plan as plan_routes

pytestmark = pytest.mark.usefixtures("pin_today")
ROUNDS = 25


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_engine(f"sqlite:///{tmp_path / 'web.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


def _race(*calls):
    barrier = threading.Barrier(len(calls))
    out = [None] * len(calls)

    def run(i, fn):
        barrier.wait()
        out[i] = fn()

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return out


def test_two_drafts_from_the_same_page_never_both_save(
    client: TestClient, factory: sessionmaker[Session], web_settings: Settings, pm: User
) -> None:
    both = 0
    seen = []
    for i in range(ROUNDS):
        planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code=f"U-R{i}")
        base = full_form(client, planned)
        token = csrf(client)
        url = f"/units/{planned.unit_id}/plan/_total"
        forms = [
            {**base, "include": [planned.lines[n]], "csrf_token": token} for n in ("paint", "trim")
        ]
        a, b = _race(*[lambda f=f, u=url: client.post(u, data=f) for f in forms])
        saved = sum("Choices saved" in r.text for r in (a, b))
        seen.append((a.status_code, b.status_code, saved))
        both += saved != 1
    print("two drafts:", set(seen), "bad rounds", both, "/", ROUNDS)
    assert both == 0


def test_draft_racing_submit_never_changes_a_submitted_scope(
    client: TestClient, factory: sessionmaker[Session], web_settings: Settings, pm: User
) -> None:
    bad = 0
    seen = []
    for i in range(ROUNDS):
        planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code=f"U-S{i}")
        base = {**full_form(client, planned), "csrf_token": csrf(client)}
        draft = {**base, "include": [planned.lines["spare"]]}
        url = f"/units/{planned.unit_id}/plan"
        sub, dr = _race(
            lambda b=base, u=url: client.post(f"{u}/submit", data=b),
            lambda d=draft, u=url: client.post(f"{u}/_total", data=d),
        )
        with factory() as s:
            lines = {
                ln.id: ln
                for ln in s.scalars(select(ScopeLine).where(ScopeLine.unit_id == planned.unit_id))
            }
            approvals = list(s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)))
        seen.append((sub.status_code, dr.status_code))
        if approvals:
            included = sum(ln.total for ln in lines.values() if ln.included)
            bad += included != approvals[0].total
    print("draft vs submit:", set(seen), "mismatched", bad, "/", ROUNDS)
    assert bad == 0


def test_submit_locks_the_unit_before_it_reads_the_lines(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    pm: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostgreSQL interleaving, simulated: another draft swaps 'paint' at the last moment it
    can, just before Submit locks the unit (a draft takes the same lock, so none lands after).
    Submit must read the lines after the lock, see the newer swap and refuse. SQLite's BEGIN
    IMMEDIATE can't produce this, so the other write is injected into the same session."""
    planned = make_planned_unit(factory, web_settings, pm_user_id=pm.id)
    paint = planned.lines["paint"]
    form = {**full_form(client, planned), f"swap_{paint}": "PNT-002", "csrf_token": csrf(client)}
    real_lock = plan_routes.lock_unit

    def lock_after_other_draft(s: Session, unit_id: str) -> Unit:
        s.execute(
            text(
                "UPDATE scope_lines SET primary_sku='PNT-003',"
                ' fallback_skus=\'["PNT-002", "PNT-001"]\' WHERE id=:i'
            ),
            {"i": paint},
        )
        return real_lock(s, unit_id)

    monkeypatch.setattr(plan_routes, "lock_unit", lock_after_other_draft)
    resp = client.post(f"/units/{planned.unit_id}/plan/submit", data=form)

    assert resp.status_code == 409
    with factory() as s:
        assert s.scalars(select(Approval).where(Approval.unit_id == planned.unit_id)).all() == []
