"""Re-check of the batch 3 fix pass: HTTP races on a real SQLite file."""

import re
import threading
from decimal import Decimal
from pathlib import Path

import pytest
from assign_support import assign
from conftest import csrf, login
from fastapi.testclient import TestClient
from plan_support import (
    make_planned_unit,
    page_tokens,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
)
from sqlalchemy import select

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Approval, ScopeLine
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.users import create_user
from reno_agents.web.app import create_app

pytestmark = pytest.mark.usefixtures("pin_today")

NAMES = ["paint", "trim", "dish", "floor", "odd"]


@pytest.fixture
def site(tmp_path: Path, web_settings: Settings):  # type: ignore[no-untyped-def]
    engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    app = create_app(web_settings, factory, LocalMediaStore(web_settings.media_root))
    users = {}
    with factory() as s:
        for name, role in (("pm", "pm"), ("am1", "asset_manager"), ("am2", "asset_manager")):
            users[name] = create_user(
                s,
                email=f"{name}@example.com",
                display_name=name,
                roles=[role],
                password="correct horse battery",
            )
        s.commit()
    planned = make_planned_unit(factory, web_settings, pm_user_id=users["pm"].id)
    assign(factory, planned.unit_id, users["pm"])
    clients = {name: TestClient(app, follow_redirects=False) for name in users}
    for name, client in clients.items():
        assert login(client, f"{name}@example.com") == 303
    yield factory, planned, clients
    engine.dispose()


def _both(first, second):  # type: ignore[no-untyped-def]
    barrier = threading.Barrier(2)
    out: dict[int, int] = {}

    def run(i, work) -> None:  # type: ignore[no-untyped-def]
        barrier.wait()
        out[i] = work().status_code

    threads = [threading.Thread(target=run, args=(i, w)) for i, w in enumerate((first, second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out[0], out[1]


@pytest.mark.parametrize("attempt", range(8))
def test_held_approve_racing_an_edit_never_approves_unseen_figures(site, attempt: int) -> None:  # type: ignore[no-untyped-def]
    factory, p, clients = site
    pm, am1, am2 = clients["pm"], clients["am1"], clients["am2"]
    odd, paint = p.lines["odd"], p.lines["paint"]
    fields = panel_fields(factory, odd, estimate="500", labor_rate="0")
    assert post_form(pm, f"/units/{p.unit_id}/plan/lines/{odd}", fields).status_code == 303
    assert post_form(pm, f"/units/{p.unit_id}/budget", {"budget": "1000"}).status_code == 303
    form = {**page_tokens(pm, p.unit_id), "include": [p.lines[n] for n in NAMES]}
    assert post_form(pm, f"/units/{p.unit_id}/plan/submit", form).status_code == 303
    with factory() as s:
        a = s.scalars(select(Approval).where(Approval.decision == "pending")).one()
        approval_id, shown = a.id, a.total
    inbox = am1.get("/approvals").text
    seen = re.search(r'name="seen" value="([^"]+)"', inbox).group(1)  # type: ignore[union-attr]
    edit = panel_fields(factory, paint, supply="supply_install", si_price="99999", included="yes")
    decide_body = {"decision": "approve", "seen": seen, "csrf_token": csrf(am1)}
    edit_body = {**edit, "csrf_token": csrf(am2)}

    decided, edited = _both(
        lambda: am1.post(f"/approvals/{approval_id}/decide", data=decide_body),
        lambda: am2.post(f"/units/{p.unit_id}/plan/lines/{paint}", data=edit_body),
    )
    with factory() as s:
        a = s.get(Approval, approval_id)
        assert a is not None
        if a.decision == "approved":
            assert a.total == shown, (decided, edited, a.total, shown)
        else:
            assert (decided, edited) == (409, 303)
        line = s.get(ScopeLine, paint)
        assert line is not None
        assert not (a.decision == "approved" and line.si_price == Decimal("99999"))


@pytest.mark.parametrize("attempt", range(8))
def test_held_in_place_save_racing_another_tab_never_hides_it(site, attempt: int) -> None:  # type: ignore[no-untyped-def]
    """Tab A saves one line in place while tab B unticks another. Whatever the order, tab A must
    not come away with a fingerprint that covers a change it isn't showing."""
    factory, p, clients = site
    pm = clients["pm"]
    paint, floor = p.lines["paint"], p.lines["floor"]
    tab = page_tokens(pm, p.unit_id)
    token = csrf(pm)
    save = {**panel_fields(factory, paint, description="mine"), **tab, "csrf_token": token}
    ticks = [line_id for line_id in p.lines.values() if line_id not in (floor, p.lines["spare"])]
    untick = {**tab, "include": ticks, "csrf_token": token}
    answers: dict[str, object] = {}

    def a():  # type: ignore[no-untyped-def]
        r = pm.post(
            f"/units/{p.unit_id}/plan/lines/{paint}", data=save, headers={"HX-Request": "true"}
        )
        answers["a"] = r
        return r

    _, unticked = _both(
        a,
        lambda: pm.post(
            f"/units/{p.unit_id}/plan/_total", data=untick, headers={"HX-Request": "true"}
        ),
    )
    resp = answers["a"]
    with factory() as s:
        floor_line = s.get(ScopeLine, floor)
        assert floor_line is not None
        if resp.status_code == 200:  # type: ignore[attr-defined]
            # A went first, so B was behind and must have been refused
            assert (unticked, floor_line.included) == (409, True)
        else:
            assert (resp.status_code, unticked, floor_line.included) == (204, 200, False)  # type: ignore[attr-defined]
