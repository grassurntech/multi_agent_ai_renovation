"""Adversarial QA of batch 3: races on a real SQLite file, a Planner job racing an edit, limits,
and money edge paths. A failing test is a reproduced bug; ``test_held_*`` attacks were refused.
"""

import dataclasses
import threading
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from plan_support import (
    TODAY,
    PlannedUnit,
    make_planned_unit,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
    reference,
    sample_settings,
    start_work,
    submit_through_service,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Activity, Approval, PoLine, ScopeLine, Unit, User
from reno_agents.domain.enums import Tier
from reno_agents.services.coordination import ChangeLine, submit_change_request
from reno_agents.services.planning import ScopeSelection, run_planning, submit_scope
from reno_agents.services.scope_edit import (
    MAX_MANUAL_LINES,
    LineEdit,
    StaleLine,
    add_line,
    edit_line,
    line_version,
)

pytestmark = pytest.mark.usefixtures("pin_today")


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


def _si(price: str, **over: object) -> LineEdit:
    base = LineEdit(
        description="Added work",
        room="Kitchen",
        tier=Tier.LOW,
        task_code=None,
        measured_qty=Decimal("1"),
        qty_unit="each",
        supply_install=True,
        sku=None,
        estimate=None,
        labor_rate=None,
        si_price=Decimal(price),
        included=True,
    )
    return dataclasses.replace(base, **over)  # type: ignore[arg-type]


@pytest.fixture
def file_db(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], PlannedUnit, str]]:
    engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        user = User(email="pm@example.com", display_name="pm", roles=["pm"])
        s.add(user)
        s.commit()
        pm_id = user.id
    yield factory, make_planned_unit(factory, sample_settings(), pm_user_id=pm_id), pm_id
    engine.dispose()


def _race(n: int, work) -> list[str]:  # type: ignore[no-untyped-def]
    barrier = threading.Barrier(n)
    out: list[str] = []

    def run(i: int) -> None:
        barrier.wait()
        try:
            work(i)
            out.append("ok")
        except Exception as exc:
            out.append(type(exc).__name__)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


@pytest.mark.parametrize("attempt", range(5))
def test_held_simultaneous_edits_of_one_line_only_one_wins(file_db, attempt: int) -> None:  # type: ignore[no-untyped-def]
    factory, p, pm_id = file_db
    settings = sample_settings()
    ref = reference(settings)
    line_id = p.lines["paint"]
    with factory() as s:
        seen = line_version(s.get(ScopeLine, line_id))  # type: ignore[arg-type]

    def work(i: int) -> None:
        with factory() as s:
            edit_line(
                s, line_id, _si(str(100 + i)), actor_id=pm_id, expected=seen, ref=ref, today=TODAY
            )
            s.commit()

    out = _race(6, work)
    assert out.count("ok") == 1 and out.count(StaleLine.__name__) == 5, out


@pytest.mark.parametrize("attempt", range(3))
def test_held_simultaneous_adds_respect_the_cap(file_db, attempt: int) -> None:  # type: ignore[no-untyped-def]
    factory, p, pm_id = file_db
    settings = sample_settings()
    ref = reference(settings)
    with factory() as s:
        for _ in range(MAX_MANUAL_LINES - 2):
            add_line(s, p.unit_id, _si("1"), actor_id=pm_id, ref=ref, today=TODAY)
        s.commit()

    def work(i: int) -> None:
        with factory() as s:
            add_line(s, p.unit_id, _si("1"), actor_id=pm_id, ref=ref, today=TODAY)
            s.commit()

    out = _race(8, work)
    with factory() as s:
        count = s.scalar(
            select(func.count()).select_from(ScopeLine).where(ScopeLine.source == "manual")
        )
    assert count == MAX_MANUAL_LINES, (count, out)


@pytest.mark.parametrize("attempt", range(5))
def test_held_submit_racing_a_price_rise_never_auto_approves_over_limit(file_db, attempt) -> None:  # type: ignore[no-untyped-def]
    factory, p, pm_id = file_db
    settings = sample_settings()
    ref = reference(settings)
    line_id = p.lines["paint"]
    with factory() as s:
        seen = line_version(s.get(ScopeLine, line_id))  # type: ignore[arg-type]
    names = ["paint", "trim", "dish", "floor", "odd"]
    selection = ScopeSelection(
        frozenset(p.lines[n] for n in names), {}, {p.lines["odd"]: Decimal("500")}
    )

    def work(i: int) -> None:
        with factory() as s:
            if i == 0:
                submit_scope(
                    s, p.unit_id, selection, actor_id=pm_id, settings=settings, ref=ref, today=TODAY
                )
            else:
                edit_line(
                    s, line_id, _si("50000"), actor_id=pm_id, expected=seen, ref=ref, today=TODAY
                )
            s.commit()

    _race(2, work)
    with factory() as s:
        for a in s.scalars(select(Approval)):
            total = sum(
                line.total
                for line in s.scalars(select(ScopeLine).where(ScopeLine.approval_id == a.id))
            )
            assert total == a.total
            assert not (a.decision == "auto" and total > settings.approval_threshold)


def test_held_edit_made_while_the_planner_is_thinking_survives(  # type: ignore[no-untyped-def]
    file_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fakes import FakeLlm

    from reno_agents.agents import planner as planner_agent

    factory, p, pm_id = file_db
    settings = sample_settings()
    ref = reference(settings)
    paint = p.lines["paint"]

    class EditingLlm(FakeLlm):
        async def generate_content_async(self, llm_request, stream=False):  # type: ignore[no-untyped-def,override]
            def edit() -> None:
                with factory() as s:
                    line = s.get(ScopeLine, paint)
                    assert line is not None
                    edit_line(
                        s, paint, _si("4321"), actor_id=pm_id, expected=line_version(line),
                        ref=ref, today=TODAY,
                    )  # fmt: skip
                    s.commit()

            t = threading.Thread(target=edit)
            t.start()
            t.join()
            async for r in super().generate_content_async(llm_request, stream):
                yield r

    fake = EditingLlm(['{"lines": []}'])
    monkeypatch.setattr(planner_agent, "build_model", lambda name: fake)
    lazy = make_session_factory(factory.kw["bind"], lazy=True)
    with lazy() as s:
        run_planning(s, p.unit_id, settings=settings, ref=ref, today=TODAY)
        s.commit()
    with factory() as s:
        line = s.get(ScopeLine, paint)
        assert line is not None and line.si_price == Decimal("4321")


# --- limits ---------------------------------------------------------------------------------------


def test_report_plan_page_weight_with_100_manual_lines_and_history(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    pm: User,
    web_settings: Settings,
) -> None:
    """Measurement, not a pass/fail on a limit: prints size and time."""
    ref = reference(web_settings)

    def measure(label: str) -> None:
        t = time.perf_counter()
        resp = client.get(f"/units/{planned.unit_id}/plan")
        dt = time.perf_counter() - t
        assert resp.status_code == 200
        print(f"\nPAGE {label}: {len(resp.content) / 1024:.0f} KB in {dt:.2f}s")

    measure("6 lines")
    ids = []
    with factory() as s:
        for _ in range(MAX_MANUAL_LINES):
            ids.append(
                add_line(s, planned.unit_id, _si("1"), actor_id=pm.id, ref=ref, today=TODAY).id
            )
        s.commit()
    measure("106 lines")
    with factory() as s:
        line = s.get(ScopeLine, ids[0])
        assert line is not None
        for i in range(1000):
            edit_line(
                s, line.id, _si(str(2 + i % 2), description="x" * 300 if i % 2 else "y" * 300),
                actor_id=pm.id, expected=line_version(line), ref=ref, today=TODAY,
            )  # fmt: skip
        s.commit()
    measure("106 lines, 1000 edits of one line")
    t = time.perf_counter()
    resp = client.post(
        f"/units/{planned.unit_id}/plan/lines/{ids[1]}",
        data={**panel_fields(factory, ids[1], description="one more"), "csrf_token": csrf(client)},
        headers={"HX-Request": "true"},
    )
    print(
        f"PAGE one htmx save: {len(resp.content) / 1024:.0f} KB in {time.perf_counter() - t:.2f}s"
    )


def test_held_cap_cannot_be_exceeded_over_http(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    new = {
        "description": "x",
        "room": "Kitchen",
        "tier": "low",
        "quantity": "1",
        "qty_unit": "each",
        "supply": "supply_install",
        "si_price": "1",
    }
    token = csrf(client)
    codes = [
        client.post(
            f"/units/{planned.unit_id}/plan/lines", data={**new, "csrf_token": token}
        ).status_code
        for _ in range(MAX_MANUAL_LINES + 3)
    ]
    assert codes.count(303) == MAX_MANUAL_LINES and set(codes[MAX_MANUAL_LINES:]) == {422}


# --- money edges ----------------------------------------------------------------------------------


def test_labor_left_out_of_the_stored_total_cannot_auto_approve(
    factory: sessionmaker[Session], planned: PlannedUnit, pm: User, web_settings: Settings
) -> None:
    """A line keeps a labor task that has left the rates file and its rate is blanked (stored labor
    0, correctly blocked). When the rates file gets the task back, submit passes, but with the
    stored total, which still has no labor in it."""
    ref = reference(web_settings)
    paint = planned.lines["paint"]
    without = dataclasses.replace(
        ref, labor=MappingProxyType({k: v for k, v in ref.labor.items() if k != "L-PNT-WALL"})
    )
    with factory() as s:
        line = s.get(ScopeLine, paint)
        assert line is not None
        edit = LineEdit(
            description=line.description,
            room=line.room or "Other",
            tier=Tier.HIGH,
            task_code="L-PNT-WALL",
            measured_qty=Decimal("100000"),
            qty_unit="sq_ft",
            supply_install=False,
            sku=line.primary_sku,
            estimate=None,
            labor_rate=None,
            si_price=None,
            included=True,
        )
        edit_line(
            s, paint, edit, actor_id=pm.id, expected=line_version(line), ref=without, today=TODAY
        )
        s.commit()
    rate = ref.labor["L-PNT-WALL"].rate
    with factory() as s:
        submit_scope(
            s,
            planned.unit_id,
            ScopeSelection(frozenset({paint}), {}, {}),
            actor_id=pm.id,
            settings=web_settings.model_copy(update={"approval_threshold": Decimal("10000000")}),
            ref=ref,
            today=TODAY,
        )
        line = s.get(ScopeLine, paint)
        assert line is not None
        assert line.labor == rate * Decimal("100000"), (
            f"submitted with labor {line.labor} although the effective rate is {rate} x 100000"
        )


def test_held_supply_install_line_is_never_on_a_po(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    pm: User,
    web_settings: Settings,
) -> None:
    paint = planned.lines["paint"]
    assert (
        post_form(
            client,
            f"/units/{planned.unit_id}/plan/lines/{paint}",
            panel_fields(factory, paint, supply="supply_install", si_price="10"),
        ).status_code
        == 303
    )
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    with factory() as s:
        assert not list(s.scalars(select(PoLine).where(PoLine.scope_line_id == paint)))
    # crafted POSTs that would give it a catalog item afterwards
    for action in ("installed", "link"):
        resp = post_form(
            client, f"/units/{planned.unit_id}/lines/{paint}/{action}", {"sku": "PNT-002"}
        )
        assert resp.status_code != 303, action
    with factory() as s:
        line = s.get(ScopeLine, paint)
        assert line is not None and line.primary_sku is None and line.installed_sku is None


@pytest.mark.xfail(
    strict=True,
    reason="open Low (batch 3 QA): only the web route checks this quantity",
)
def test_change_request_service_refuses_nonpositive_quantity_on_supply_install(
    factory: sessionmaker[Session], planned: PlannedUnit, pm: User, web_settings: Settings
) -> None:
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    start_work(factory, planned, pm_id=pm.id)
    change = ChangeLine(
        issue_id=None,
        description="extra",
        substitution_group=None,
        task_code=None,
        measured_qty=Decimal("-5"),
        qty_unit="each",
        tier=Tier.LOW,
        estimate=None,
        room="Kitchen",
        supply_install=True,
        si_price=Decimal("1"),
    )
    with factory() as s, pytest.raises(ValueError):
        submit_change_request(
            s,
            planned.unit_id,
            [change],
            actor_id=pm.id,
            settings=web_settings,
            ref=reference(web_settings),
            today=TODAY,
        )


@pytest.mark.parametrize(("price", "decision"), [("10", "pending"), ("0", "pending")])
def test_held_change_request_over_budget_waits(
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    pm: User,
    web_settings: Settings,
    price: str,
    decision: str,
) -> None:
    submit_through_service(factory, web_settings, planned, pm_id=pm.id)
    start_work(factory, planned, pm_id=pm.id)
    with factory() as s:
        s.get(Unit, planned.unit_id).budget = Decimal("100")  # type: ignore[union-attr]
        s.commit()
    change = ChangeLine(
        issue_id=None,
        description="extra",
        substitution_group=None,
        task_code=None,
        measured_qty=Decimal("1"),
        qty_unit="each",
        tier=Tier.LOW,
        estimate=None,
        room="Kitchen",
        supply_install=True,
        si_price=Decimal(price),
    )
    with factory() as s:
        approval = submit_change_request(
            s,
            planned.unit_id,
            [change],
            actor_id=pm.id,
            settings=web_settings,
            ref=reference(web_settings),
            today=TODAY,
        )
        assert approval.decision == decision


@pytest.mark.xfail(
    strict=True,
    reason="open Low (batch 3 QA): the unit page clips a long audit line before the price",
)
def test_audit_line_on_the_unit_page_shows_the_price_change(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, pm: User,
    web_settings: Settings,
) -> None:  # fmt: skip
    """After approval the panels (and their history) are gone, so the unit page's audit line is
    the only place to read old and new values. A long description must not push the price off."""
    paint = planned.lines["paint"]
    post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{paint}",
        panel_fields(
            factory, paint, description="z" * 300, supply="supply_install", si_price="13.37"
        ),
    )
    with factory() as s:
        row = s.scalars(select(Activity).where(Activity.action == "scope_line_edited")).one()
        assert row.detail["changes"]["si_price"] == [None, "13.37"]  # stored in full
    page = client.get(f"/units/{planned.unit_id}").text
    start = page.index("scope_line_edited")
    entry = page[start : page.index("</li>", start)]
    assert "13.37" in entry, "the unit page's audit line is clipped before the price change"
