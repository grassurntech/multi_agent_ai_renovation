"""The portfolio dashboard (Phase 3 Task 8): ``GET /``."""

import re
import time
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from assign_support import assign, put
from conftest import LoginAs
from fastapi.testclient import TestClient
from seed_units import add_baseline, add_line, add_unit
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import DailySummary, Unit, User
from reno_agents.domain.enums import Stage
from reno_agents.services.assignment import missing_people
from reno_agents.services.daily import portfolio_facts
from reno_agents.timeutil import local_today

_STAGE_COUNT = re.compile(r'data-stage="([a-z_]+)" data-count="(\d+)"')
_ROW_CODE = re.compile(r'data-unit-code="([^"]+)"')


def stage_counts(html: str) -> dict[str, int]:
    return {stage: int(n) for stage, n in _STAGE_COUNT.findall(html)}


# 100 units in progress take 1,007 queries today (TD-041): a ceiling that catches a per-row
# regression without timing the runner. Lower it when the row statuses share the portfolio pass.
QUERY_BUDGET = 1_100


def listed_codes(html: str) -> list[str]:
    return _ROW_CODE.findall(html)


def test_dashboard_filters_and_counts(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    make_user: Callable[..., User],
    web_settings: Settings,
) -> None:
    pm_a = make_user("pm", email="pm-a@example.com")
    pm_b = make_user("pm", email="pm-b@example.com")
    add_unit(factory, "B-100", stage="draft", pm_user_id=pm_a.id)
    add_unit(factory, "B-101", stage="draft", pm_user_id=pm_b.id)
    add_unit(factory, "B-102", stage="planned", pm_user_id=pm_a.id)
    add_unit(factory, "B-103", stage="ready_to_lease")
    # An in-progress unit over its budget is "at risk".
    risky = add_unit(factory, "B-104", stage="in_progress", pm_user_id=pm_a.id)
    add_baseline(
        factory, risky, budget="1000.00", finish=local_today(web_settings) + timedelta(days=30)
    )
    add_line(factory, risky, total="2000.00", status="approved")
    calm = add_unit(factory, "B-105", stage="in_progress", pm_user_id=pm_b.id)
    add_baseline(
        factory, calm, budget="1000.00", finish=local_today(web_settings) + timedelta(days=30)
    )
    add_line(factory, calm, total="900.00", status="approved")

    login_as("admin")
    everything = client.get("/")
    assert everything.status_code == 200
    assert listed_codes(everything.text) == ["B-100", "B-101", "B-102", "B-103", "B-104", "B-105"]
    counts = stage_counts(everything.text)
    assert counts["draft"] == 2 and counts["planned"] == 1 and counts["in_progress"] == 2
    assert counts["ready_to_lease"] == 1 and counts["approved"] == 0
    assert set(counts) == {s.value for s in Stage}  # every stage is shown, zero or not

    assert listed_codes(client.get("/?stage=draft").text) == ["B-100", "B-101"]
    assert listed_codes(client.get(f"/?pm={pm_a.id}").text) == ["B-100", "B-102", "B-104"]
    assert listed_codes(client.get("/?pm=none").text) == ["B-103"]
    assert listed_codes(client.get("/?at_risk=1").text) == ["B-104"]
    both = client.get(f"/?stage=in_progress&pm={pm_b.id}")
    assert listed_codes(both.text) == ["B-105"]
    # The key numbers don't change with the filter.
    assert stage_counts(client.get("/?stage=draft").text) == counts


def test_dashboard_in_progress_budget_numbers(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    unit = add_unit(factory, "N-1", stage="in_progress")
    add_baseline(
        factory, unit, budget="1500.00", finish=local_today(web_settings) + timedelta(days=20)
    )
    add_line(factory, unit, total="1500.00", status="approved")
    login_as("admin")
    page = client.get("/").text
    assert 'data-budget="approved">1,500.00<' in page
    assert 'data-budget="spent">0.00<' in page
    assert 'data-budget="projected">1,500.00<' in page


def test_dashboard_shows_latest_daily_summary(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        s.add(DailySummary(run_date=date(2026, 11, 29), highlights="old", body="OLD BODY LINE\n"))
        s.add(
            DailySummary(
                run_date=date(2026, 11, 30),
                highlights="new",
                body="Daily summary for 2026-11-30\n  Watch: <script>alert(1)</script>\n",
            )
        )
        s.commit()
    login_as("admin")
    page = client.get("/").text
    assert "Daily summary for 2026-11-30" in page
    assert "OLD BODY LINE" not in page
    # Preformatted, escaped text: the markup stays text.
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert re.search(r"<pre[^>]*>\s*Daily summary for 2026-11-30", page)


def test_dashboard_without_a_summary_says_so(client: TestClient, login_as: LoginAs) -> None:
    login_as("admin")
    assert "No daily summary yet" in client.get("/").text


@pytest.mark.parametrize("role", ["pm", "field_inspector", "asset_manager", "qa_reviewer"])
def test_the_daily_summary_is_for_admins_only(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], role: str
) -> None:
    """It is a team-wide report (owner's testing note, 2026-12-08)."""
    with factory() as s:
        s.add(DailySummary(run_date=date(2026, 11, 30), highlights="h", body="TEAM WIDE BODY\n"))
        s.commit()
    login_as(role)
    page = client.get("/").text
    assert "TEAM WIDE BODY" not in page
    assert "daily summary" not in page.lower()


def test_an_admin_who_is_also_a_pm_sees_the_daily_summary(
    client: TestClient, login_as: LoginAs
) -> None:
    login_as("pm", "admin")
    assert "Latest daily summary" in client.get("/").text


def test_dashboard_100_units_stays_within_a_query_budget(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    engine: Engine,
    web_settings: Settings,
) -> None:
    """Bounded by database queries, not by the clock: CI runners are several times slower."""
    today = local_today(web_settings)
    with factory() as s:
        from reno_agents.db.models import Baseline, ScopeLine, Unit

        for i in range(100):
            stage = "in_progress"  # the costly kind: each is evaluated like the daily run
            unit = Unit(code=f"P-{i:03d}", label=f"Perf unit {i}", stage=stage)
            s.add(unit)
            s.flush()
            if stage == "in_progress":
                s.add(
                    Baseline(
                        unit_id=unit.id,
                        version=1,
                        start_on=today,
                        planned_finish=today + timedelta(days=20),
                        approved_budget=Decimal("5000"),
                    )
                )
                s.add(
                    ScopeLine(
                        unit_id=unit.id,
                        tier="high",
                        description="Work",
                        measured_qty=Decimal("1"),
                        qty_unit="each",
                        materials=Decimal("100"),
                        labor=Decimal("100"),
                        total=Decimal("200"),
                        procurement_needed=False,
                        status="approved",
                    )
                )
        s.commit()
    login_as("admin")
    client.get("/")  # warm: imports, template compile
    queries: list[str] = []

    def count(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    started = time.perf_counter()
    try:
        resp = client.get("/")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    elapsed = time.perf_counter() - started
    assert resp.status_code == 200
    assert len(listed_codes(resp.text)) == 50  # one page
    print(f"\ndashboard: {len(queries)} queries, {elapsed * 1000:.0f} ms")
    assert len(queries) <= QUERY_BUDGET, f"dashboard ran {len(queries)} queries"
    assert elapsed < 5, f"dashboard took {elapsed:.1f} s"  # only a hang, never runner speed


def test_dashboard_pages_by_50_and_sorts_by_code(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    # Created in reverse so a missing sort shows.
    for i in reversed(range(120)):
        add_unit(factory, f"S-{i:03d}")
    login_as("admin")
    first = listed_codes(client.get("/").text)
    second = listed_codes(client.get("/?page=2").text)
    third = listed_codes(client.get("/?page=3").text)
    assert first == [f"S-{i:03d}" for i in range(50)]
    assert second == [f"S-{i:03d}" for i in range(50, 100)]
    assert third == [f"S-{i:03d}" for i in range(100, 120)]
    assert "page=2" in client.get("/").text  # a next link
    assert listed_codes(client.get("/?page=4").text) == []  # past the end is empty, not an error


@pytest.mark.parametrize("query", ["stage=bogus", "page=0", "page=abc", "at_risk=maybe"])
def test_dashboard_bad_filter_is_422(client: TestClient, login_as: LoginAs, query: str) -> None:
    login_as("pm")
    assert client.get(f"/?{query}").status_code == 422


def test_dashboard_hostile_label_and_code_are_escaped(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    add_unit(factory, "X-1", label="<img src=x onerror=alert(1)>")
    login_as("admin")
    page = client.get("/").text
    assert "<img src=x" not in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page


def test_leasing_only_user_is_sent_to_leasing(client: TestClient, login_as: LoginAs) -> None:
    login_as("leasing")
    resp = client.get("/")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/leasing"


def test_leasing_plus_another_role_sees_the_dashboard(
    client: TestClient, login_as: LoginAs
) -> None:
    login_as("leasing", "pm")
    assert client.get("/").status_code == 200


def test_portfolio_facts_matches_the_summary_figures(
    factory: sessionmaker[Session], web_settings: Settings
) -> None:
    today = local_today(web_settings)
    unit = add_unit(factory, "F-1", stage="in_progress")
    add_baseline(factory, unit, budget="1000.00", finish=today + timedelta(days=30))
    add_line(factory, unit, total="2000.00", status="approved")
    add_unit(factory, "F-2", stage="draft")
    with factory() as s:
        facts = portfolio_facts(s, today, web_settings)
        s.rollback()  # reads only
    assert facts["units_by_stage"] == {"draft": 1, "in_progress": 1}
    assert facts["in_progress_budget"] == {
        "approved": "1000.00",
        "spent": "0.00",
        "projected": "2000.00",
    }
    assert facts["at_risk_units"][0]["code"] == "F-1"
    assert set(facts["decisions_pending"]) == {"approvals", "draft_pos", "qa_reviews"}


def test_at_risk_filter_lists_only_in_progress_units(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
) -> None:
    risky = add_unit(factory, "DUP", stage="in_progress")
    add_baseline(
        factory, risky, budget="1000.00", finish=local_today(web_settings) + timedelta(days=30)
    )
    add_line(factory, risky, total="2000.00", status="approved")
    # Same code once control characters are stripped: it must not ride along.
    add_unit(factory, "DUP\x07", stage="draft")
    login_as("admin")
    assert listed_codes(client.get("/?at_risk=1").text) == ["DUP"]


@pytest.mark.parametrize("role", ["pm", "admin"])
def test_pm_and_admin_see_new_unit_button(client: TestClient, login_as: LoginAs, role: str) -> None:
    login_as(role)
    assert 'href="/units/new"' in client.get("/").text


@pytest.mark.parametrize("role", ["field_inspector", "asset_manager", "qa_reviewer"])
def test_others_do_not_see_new_unit_button(
    client: TestClient, login_as: LoginAs, role: str
) -> None:
    login_as(role)
    assert 'href="/units/new"' not in client.get("/").text


# --- units that need people (admins) --------------------------------------------------------------

_NEEDS_TAG = '<span class="tag warn">Needs people</span>'


def _staffed(
    factory: sessionmaker[Session], make_user: Callable[..., User], code: str, **kwargs: str
) -> tuple[str, dict[str, User]]:
    """A unit with all three slots filled by people of its own."""
    unit_id = add_unit(factory, code, **kwargs)
    people = {
        "pm": make_user("pm"),
        "inspector": make_user("field_inspector"),
        "qa": make_user("qa_reviewer"),
    }
    put(factory, unit_id, **people)
    return unit_id, people


@pytest.mark.parametrize(
    ("empty", "expected"),
    [((), []), (("qa",), ["qa"]), (("pm", "inspector", "qa"), ["pm", "inspector", "qa"])],
)
def test_missing_people_names_the_empty_slots(
    factory: sessionmaker[Session],
    make_user: Callable[..., User],
    empty: tuple[str, ...],
    expected: list[str],
) -> None:
    unit_id, people = _staffed(factory, make_user, "N-1")
    put(factory, unit_id, **dict.fromkeys(empty))
    users = {u.id: u for u in people.values()}
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        assert missing_people(unit, users) == expected


def test_a_person_who_no_longer_counts_is_missing_and_a_ready_unit_needs_nobody(
    factory: sessionmaker[Session], make_user: Callable[..., User]
) -> None:
    unit_id, people = _staffed(factory, make_user, "N-1")
    people["inspector"].active = False
    people["qa"].roles = ["pm"]
    users = {u.id: u for u in people.values()}
    ready = add_unit(factory, "N-2", stage="ready_to_lease")
    with factory() as s:
        unit, done = s.get(Unit, unit_id), s.get(Unit, ready)
        assert unit is not None and done is not None
        assert missing_people(unit, users) == ["inspector", "qa"]
        assert missing_people(done, users) == []


def test_an_admin_can_list_only_the_units_that_need_people(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    make_user: Callable[..., User],
) -> None:
    _staffed(factory, make_user, "N-1")
    short, _ = _staffed(factory, make_user, "N-2")
    put(factory, short, qa=None)
    _, people = _staffed(factory, make_user, "N-3")
    with factory() as s:
        gone = s.get(User, people["inspector"].id)
        assert gone is not None
        gone.active = False
        s.commit()
    add_unit(factory, "N-4", stage="ready_to_lease")  # nobody, and nobody needed

    login_as("admin")
    everything = client.get("/").text
    assert 'name="needs"' in everything
    assert everything.count(_NEEDS_TAG) == 2
    filtered = client.get("/?needs=1").text
    assert listed_codes(filtered) == ["N-2", "N-3"]
    assert re.search(r'name="needs" value="1" checked', filtered)


@pytest.mark.parametrize("role", ["pm", "field_inspector", "qa_reviewer", "asset_manager"])
def test_the_needs_people_filter_is_for_admins_only(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], role: str
) -> None:
    user = login_as(role)
    unit_id = add_unit(factory, "N-1")
    assign(factory, unit_id, user)
    plain, asked = client.get("/").text, client.get("/?needs=1").text
    assert listed_codes(plain) == listed_codes(asked) == ["N-1"]
    for page in (plain, asked):
        assert 'name="needs"' not in page and "Needs people" not in page


def test_the_pager_keeps_the_needs_people_filter(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    for i in range(60):
        add_unit(factory, f"N-{i:03d}")
    login_as("admin")
    first = client.get("/?needs=1").text
    assert re.search(r'href="/\?[^"]*needs=1[^"]*page=2', first.replace("&amp;", "&"))
    assert len(listed_codes(client.get("/?needs=1&page=2").text)) == 10
