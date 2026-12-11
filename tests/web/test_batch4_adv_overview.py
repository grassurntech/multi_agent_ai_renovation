"""Adversarial tests for user testing batch 4, PR 1 (unit overview and milestones).

These are the attacks the app is expected to withstand: authorisation, cross-unit access, CSRF,
what leasing can learn, date parsing, extreme stored dates, stored XSS and the daily run.
The reproductions of defects are in ``test_batch4_adv_findings.py``.
"""

import itertools
import random
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from conftest import LoginAs, csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from seed_units import add_baseline, add_line, add_task, add_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Activity, CostEntry, Unit, User
from reno_agents.domain.enums import EscalationKind, Stage
from reno_agents.services import daily
from reno_agents.services.overview import unit_overview

TODAY = date(2026, 12, 11)
STAGES = [s.value for s in Stage]
NOT_READY = [s for s in STAGES if s != "ready_to_lease"]
SECTIONS = [
    "overview",
    "media",
    "issues",
    "plan",
    "approvals",
    "roadmap",
    "pos",
    "budget",
    "timeline",
    "audit",
    "jobs",
]
DATE_ACTIONS = ("ready_by_changed", "move_in_changed", "unit_leased", "unit_lease_undone")


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("unit_view", "routes.unit_dates", "routes.dashboard", "routes.leasing"):
        monkeypatch.setattr(f"reno_agents.web.{module}.local_today", lambda settings: TODAY)


def _post(client: TestClient, path: str, **data: str) -> Response:
    return client.post(path, data={**data, "csrf_token": csrf(client)})


def _dates(factory: sessionmaker[Session], unit_id: str) -> tuple[object, object, object]:
    with factory() as s:
        u = s.get(Unit, unit_id)
        assert u is not None
        return u.ready_by, u.move_in_on, u.leased_on


def _date_log(factory: sessionmaker[Session], unit_id: str) -> int:
    with factory() as s:
        return len(
            list(
                s.scalars(
                    select(Activity.id).where(
                        Activity.unit_id == unit_id, Activity.action.in_(DATE_ACTIONS)
                    )
                )
            )
        )


def _routes(unit_id: str) -> list[tuple[str, dict[str, str]]]:
    return [
        (f"/units/{unit_id}/ready-by", {"ready_by": "2027-01-15"}),
        (f"/units/{unit_id}/move-in", {"move_in_on": "2027-02-01"}),
        (f"/leasing/{unit_id}/leased", {"leased_on": "2026-12-01"}),
        (f"/leasing/{unit_id}/leased/undo", {}),
    ]


# --- CSRF ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("attack", ["no_token", "wrong", "other_session", "json", "query_only"])
def test_csrf_blocks_every_new_post(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    attack: str,
) -> None:
    admin = login_as("pm", "admin")
    unit_id = add_unit(factory, "CS-1", stage="ready_to_lease", pm_user_id=admin.id)
    with TestClient(app, follow_redirects=False) as stranger:
        other_token = csrf(stranger)

    for path, data in _routes(unit_id):
        if attack == "no_token":
            resp = client.post(path, data=data)
        elif attack == "wrong":
            resp = client.post(path, data={**data, "csrf_token": "x" * 43})
        elif attack == "other_session":
            resp = client.post(path, data={**data, "csrf_token": other_token})
        elif attack == "json":
            resp = client.post(path, json={**data, "csrf_token": csrf(client)})
        else:  # the token in the query string of an urlencoded form is not accepted
            resp = client.post(f"{path}?csrf_token={csrf(client)}", data=data)
        assert resp.status_code == 403, (path, resp.status_code)
        assert client.get(path).status_code in (404, 405)

    assert _dates(factory, unit_id) == (None, None, None)
    assert _date_log(factory, unit_id) == 0


def test_anonymous_and_deactivated_sessions_change_nothing(
    app: FastAPI, client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    user = login_as("pm", "leasing", "admin")
    unit_id = add_unit(factory, "AN-1", stage="ready_to_lease", pm_user_id=user.id)
    token = csrf(client)
    with factory() as s:
        row = s.get(User, user.id)
        assert row is not None
        row.active = False
        s.commit()
    for path, data in _routes(unit_id):
        resp = client.post(path, data={**data, "csrf_token": token})
        assert resp.status_code in (303, 403), (path, resp.status_code)
        if resp.status_code == 303:
            assert resp.headers["location"].startswith("/login")
    with TestClient(app, follow_redirects=False) as anon:
        for path, data in _routes(unit_id):
            assert _post(anon, path, **data).status_code in (303, 403)
    assert _dates(factory, unit_id) == (None, None, None)


# --- authorisation: every role set x stage x route -----------------------------------------------

ROLE_SETS = [
    ("field_inspector",),
    ("qa_reviewer",),
    ("asset_manager",),
    ("pm",),
    ("leasing",),
    ("admin",),
    ("pm", "leasing"),
]


@pytest.mark.parametrize("roles", ROLE_SETS, ids="+".join)
@pytest.mark.parametrize("assigned", [True, False], ids=["assigned", "stranger"])
def test_authorisation_matrix(
    client: TestClient,
    make_user,
    factory: sessionmaker[Session],
    roles: tuple[str, ...],
    assigned: bool,
) -> None:
    user = make_user(*roles)
    owner = make_user("pm")
    assert login(client, user.email) == 303
    slots: dict[str, object] = {}
    if assigned:
        if "field_inspector" in roles:
            slots["inspector_user_id"] = user.id
        if "qa_reviewer" in roles:
            slots["qa_user_id"] = user.id
    pm_id = user.id if assigned and "pm" in roles else owner.id

    for n, stage in enumerate(STAGES):
        for k in range(4):
            leased = date(2026, 12, 1) if k == 3 else None
            unit_id = add_unit(
                factory, f"AZ-{n}-{k}", stage=stage, pm_user_id=pm_id, leased_on=leased, **slots
            )
            path, data = _routes(unit_id)[k]
            before = _dates(factory, unit_id)
            resp = _post(client, path, **data)
            changed = _dates(factory, unit_id) != before

            is_unit_pm = assigned and "pm" in roles
            is_leasing = bool({"leasing", "admin"} & set(roles))
            ready = stage == "ready_to_lease"
            allowed = [
                is_unit_pm and not ready,
                is_unit_pm or (is_leasing and ready),
                is_leasing and ready,
                is_leasing and ready,
            ][k]
            assert changed == allowed, (roles, assigned, stage, path, resp.status_code)
            assert resp.status_code < 500
            if not allowed:
                assert resp.status_code in (403, 404, 422), (resp.status_code, path)
                assert _date_log(factory, unit_id) == 0


# --- what leasing can learn ----------------------------------------------------------------------


def test_leasing_cannot_tell_a_hidden_unit_from_a_missing_one(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    login_as("leasing")
    ghost = "00000000-0000-0000-0000-000000000000"
    token = csrf(client)

    def strip(html: str) -> str:
        return re.sub(r"/(units|leasing)/[0-9a-f-]{36}", "/x", html)

    for n, stage in enumerate(NOT_READY):
        unit_id = add_unit(
            factory,
            f"CANARY-7f3a-{n}",
            label=f"CANARY-LABEL-{n}",
            stage=stage,
            move_in_on=date(2027, 3, 3),
            leased_on=date(2026, 12, 2),  # an anomaly: still must not show
            ready_by=date(2027, 3, 1),
        )
        for (path, data), (ghost_path, _) in zip(_routes(unit_id), _routes(ghost), strict=True):
            for extra in ({}, {"back": "leasing"}):
                real = client.post(path, data={**data, **extra, "csrf_token": token})
                fake = client.post(ghost_path, data={**data, **extra, "csrf_token": token})
                assert real.status_code == fake.status_code, (path, stage)
                assert strip(real.text) == strip(fake.text)
                assert "CANARY" not in real.text
        # Bad input must not distinguish them either.
        for field in ("ready_by", "move_in_on", "leased_on"):
            for (path, _), (ghost_path, _) in zip(_routes(unit_id), _routes(ghost), strict=True):
                real = client.post(path, data={field: "junk", "csrf_token": token})
                fake = client.post(ghost_path, data={field: "junk", "csrf_token": token})
                assert real.status_code == fake.status_code
                assert "CANARY" not in real.text

        for url in [f"/units/{unit_id}", *(f"/units/{unit_id}/_{s}" for s in SECTIONS)]:
            resp = client.get(url)
            assert resp.status_code == 403, (url, resp.status_code)
            assert "CANARY" not in resp.text

    for url in ("/leasing", "/leasing?tab=leased", "/leasing?page=2", "/", "/?stage=draft"):
        assert "CANARY" not in client.get(url).text, url


# --- date parsing --------------------------------------------------------------------------------

JUNK_DATES = [
    "junk", "2026-13-01", "2026-02-30", "0000-01-01", "10000-01-01", "-001-01-01",
    "2026-1-1", "20261211", "2026-W50-5", "2026-12-11T00:00", "2026-12-11\x00",
    "２０２７-01-15", "٢٠٢٧-٠١-١٥", "2027‑01‑15", "2027-01-15; DROP TABLE units",
    "../../etc/passwd", "<script>x</script>", "9" * 5000, "\U0001f600", "‮2027-01-15",
    "9999-12-31",
]  # fmt: skip


@pytest.mark.parametrize("raw", JUNK_DATES, ids=range(len(JUNK_DATES)))
def test_junk_dates_are_refused_without_a_500(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], raw: str
) -> None:
    user = login_as("pm", "admin")
    early = add_unit(factory, "JD-1", stage="in_progress", pm_user_id=user.id)
    ready = add_unit(factory, "JD-2", stage="ready_to_lease", pm_user_id=user.id)

    for unit_id, path, field in (
        (early, f"/units/{early}/ready-by", "ready_by"),
        (early, f"/units/{early}/move-in", "move_in_on"),
        (ready, f"/leasing/{ready}/leased", "leased_on"),
        (ready, f"/leasing/{ready}/leased", "move_in_on"),
    ):
        resp = _post(client, path, **{field: raw})
        assert resp.status_code == 422, (path, field, resp.status_code)
        assert "<script>x" not in resp.text
        assert _dates(factory, unit_id) == (None, None, None)


def test_boundaries_of_the_date_window(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    user = login_as("pm", "admin")
    unit_id = add_unit(factory, "BW-1", stage="in_progress", pm_user_id=user.id)
    edge = TODAY + timedelta(days=730)
    path = f"/units/{unit_id}/ready-by"
    assert _post(client, path, ready_by=str(TODAY - timedelta(days=1))).status_code == 422
    assert _post(client, path, ready_by=str(edge + timedelta(days=1))).status_code == 422
    assert _post(client, path, ready_by=str(TODAY)).status_code == 303
    assert _post(client, path, ready_by=str(edge)).status_code == 303


# --- extreme stored values -----------------------------------------------------------------------

EXTREMES = [date(1, 1, 1), date(999, 12, 31), date(9999, 12, 31), TODAY]


@pytest.mark.parametrize("value", EXTREMES, ids=str)
def test_extreme_stored_dates_never_500_any_page_or_the_daily_run(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    value: date,
) -> None:
    user = login_as("pm", "admin")
    ids = []
    for n, stage in enumerate(STAGES):
        unit_id = add_unit(
            factory,
            f"EX-{n}",
            stage=stage,
            pm_user_id=user.id,
            ready_by=value,
            move_in_on=value,
            leased_on=value,
            approved_on=date(2026, 11, 1),
            completed_on=date(2026, 12, 1),
        )
        line = add_line(factory, unit_id)
        add_task(factory, unit_id, line)
        add_baseline(factory, unit_id, finish=value, start=value)
        ids.append(unit_id)

    urls = ["/", "/leasing", "/leasing?tab=leased"]
    for unit_id in ids:
        urls.append(f"/units/{unit_id}")
        urls.extend(f"/units/{unit_id}/_{s}" for s in SECTIONS)
    for url in urls:
        resp = client.get(url)
        assert resp.status_code == 200, (url, resp.status_code, value)

    async def no_model(*_a: object, **_k: object) -> None:
        raise RuntimeError("no model in tests")

    monkeypatch.setattr(daily, "run_with_retry", no_model)
    with factory() as s:
        assert daily.daily_run(s, today=TODAY, settings=web_settings, holder="adv") is not None
        s.commit()


# --- stored XSS ----------------------------------------------------------------------------------


def test_stored_markup_is_escaped_on_the_new_surfaces(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    user = login_as("pm", "admin")
    payload = '"><script>alert("CANARY-7f3a")</script><img src=x onerror=alert(1)>'
    ids = []
    for n, stage in enumerate(("in_progress", "ready_to_lease")):
        unit_id = add_unit(
            factory, f"XS-{n}{payload}", label=payload, stage=stage, pm_user_id=user.id,
            approved_on=date(2026, 11, 1),
        )  # fmt: skip
        line = add_line(factory, unit_id, description=payload)
        add_task(factory, unit_id, line, status="blocked")
        add_baseline(factory, unit_id)
        ids.append(unit_id)
    urls = ["/", "/leasing", "/leasing?tab=leased", f"/leasing?notice={payload[:10]}"]
    for unit_id in ids:
        urls += [f"/units/{unit_id}", f"/units/{unit_id}/_overview"]
        urls.append(f"/units/{unit_id}?notice={payload}")
    for url in urls:
        text = client.get(url).text
        assert "<script>alert" not in text and "<img src=x" not in text, url


@pytest.mark.parametrize(
    "query",
    ["tab=zzz", "tab=" + "a" * 5000, "page=0", "page=-1", "page=99999999999", "notice=" + "a" * 50],
)
def test_bad_leasing_queries_are_422(client: TestClient, login_as: LoginAs, query: str) -> None:
    login_as("leasing")
    assert client.get(f"/leasing?{query}").status_code == 422


# --- the overview agrees with the daily run (anti-goal 1) ----------------------------------------


def test_overview_agrees_with_daily_run_on_random_in_progress_units(
    factory: sessionmaker[Session], web_settings: Settings
) -> None:
    rng = random.Random(7)
    codes = itertools.count()
    for _ in range(150):
        unit_id = add_unit(
            factory, f"RND-{next(codes)}", stage="in_progress", approved_on=date(2026, 11, 2)
        )
        for _t in range(rng.randint(0, 3)):
            line = add_line(factory, unit_id, total=rng.choice(["0.00", "100.00", "999.99"]))
            status = rng.choice(["not_started", "blocked", "done", "in_progress"])
            task_id = add_task(
                factory,
                unit_id,
                line,
                hours=rng.choice(["0", "1", "80", "10000"]),
                status=status,
                done_on=TODAY - timedelta(days=rng.randint(0, 30)) if status == "done" else None,
            )
            with factory() as s:
                from reno_agents.db.models import Task

                task = s.get(Task, task_id)
                assert task is not None
                if status == "blocked":
                    task.blocked_since = TODAY - timedelta(days=rng.randint(0, 6))
                if rng.random() < 0.5:
                    s.add(
                        CostEntry(
                            scope_line_id=line,
                            kind="labor",
                            amount=Decimal(rng.choice(["10.00", "110.01", "1500.00"])),
                            entered_by=None,
                        )
                    )
                s.commit()
        add_baseline(
            factory,
            unit_id,
            budget=rng.choice(["0.00", "100.00", "1000.00", "2999.97"]),
            finish=TODAY + timedelta(days=rng.randint(-20, 20)),
        )

    with factory() as s:
        for unit in s.scalars(select(Unit)):
            day = daily._evaluate(s, unit, today=TODAY, settings=web_settings)
            emailed = {e.kind for e, _ in day.to_send}
            ov = unit_overview(s, unit, today=TODAY, settings=web_settings)
            assert (ov.unit.level == "late") == (EscalationKind.BLOCKED in emailed), unit.code
            assert (ov.budget.level == "late") == (EscalationKind.OVERSPEND in emailed), unit.code
            slip_late = (
                any("behind plan" in r.text for r in ov.timeline.reasons)
                and (ov.projected_finish - ov.planned_finish).days > web_settings.slip_alert_days
            )
            assert slip_late == (EscalationKind.SLIP in emailed), unit.code
