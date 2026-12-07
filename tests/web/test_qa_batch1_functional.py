"""Independent QA of user-testing batch 1: regression and boundary checks."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from conftest import LoginAs, csrf
from fastapi.testclient import TestClient
from plan_support import (
    PlannedUnit,
    full_form,
    make_planned_unit,
    pin_today,  # noqa: F401  (fixture)
    post_form,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Media, ScopeLine, Unit, User
from reno_agents.web.routes.tracking import tracking_overview

pytestmark = pytest.mark.usefixtures("pin_today")


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


def _stored(factory: sessionmaker[Session], planned: PlannedUnit) -> dict[str, tuple[object, ...]]:
    rows = _lines(factory, planned)
    return {n: (ln.included, ln.pm_estimate, ln.total) for n, ln in rows.items()}


def _lines(factory: sessionmaker[Session], planned: PlannedUnit) -> dict[str, ScopeLine]:
    with factory() as s:
        by_id = {ln.id: ln for ln in s.scalars(select(ScopeLine))}
    return {name: by_id[line_id] for name, line_id in planned.lines.items()}


# --- finding: a page that is behind can still overwrite saved choices, by submitting -----------


def test_page_that_is_behind_cannot_submit_over_choices_saved_elsewhere(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    old_tab = full_form(client, planned, odd_estimate="500")  # loaded first

    # The same PM, on another device, prices the line high and drops the floor. That draft is
    # over the 15,000 limit, so it would need the asset manager.
    newer = {
        **full_form(client, planned, odd_estimate="20000"),
        "include": [planned.lines[n] for n in ("paint", "trim", "dish", "odd")],
    }
    assert post_form(client, f"/units/{planned.unit_id}/plan/_total", newer).status_code == 200

    # The old page's autosave is rightly refused ...
    assert post_form(client, f"/units/{planned.unit_id}/plan/_total", old_tab).status_code == 409
    # ... and so should its Submit button be.
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", old_tab)

    lines = _lines(factory, planned)
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        stage = unit.stage
        approvals = [(a.decision, a.total) for a in s.scalars(select(Approval))]
    assert resp.status_code == 409, (
        f"stale submit accepted: stage={stage}, approvals={approvals}, "
        f"odd estimate={lines['odd'].pm_estimate} (saved 20000), "
        f"floor included={lines['floor'].included} (saved as dropped)"
    )
    assert stage == "planned" and approvals == []
    assert lines["odd"].pm_estimate == Decimal("20000.00")
    assert lines["floor"].included is False


# --- boundaries (expected to pass) ------------------------------------------------------------


def test_draft_saves_in_sequence_with_the_token_each_save_hands_back(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    import re

    form = full_form(client, planned)
    paint, odd = planned.lines["paint"], planned.lines["odd"]
    for sku, estimate in (("PNT-003", "0"), ("PNT-002", ""), ("PNT-001", "100000000")):
        form[f"swap_{paint}"] = sku
        form[f"estimate_{odd}"] = estimate
        resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
        assert resp.status_code == 200
        token = re.search(r'name="choices_seen" value="([0-9a-f]{16})"', resp.text)
        assert token, resp.text
        form["choices_seen"] = token.group(1)
        lines = _lines(factory, planned)
        assert lines["paint"].primary_sku == sku
        assert lines["odd"].pm_estimate == (Decimal(estimate) if estimate else None)


@pytest.mark.parametrize("estimate", ["100000000.01", "1e3", "NaN", "1,000", "١٢", "-0"])
def test_out_of_range_or_odd_estimates_save_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, estimate: str
) -> None:
    before = {
        n: (ln.included, ln.pm_estimate, ln.total) for n, ln in _lines(factory, planned).items()
    }
    form = {**full_form(client, planned, odd_estimate=estimate), "include": [planned.lines["odd"]]}
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
    assert resp.status_code == 200 and 'class="alert alert-error"' in resp.text
    after = {
        n: (ln.included, ln.pm_estimate, ln.total) for n, ln in _lines(factory, planned).items()
    }
    assert after == before


def test_draft_with_a_matching_but_unplanned_stage_writes_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    with factory() as s:
        unit = s.get(Unit, planned.unit_id)
        assert unit is not None
        unit.stage = "assessed"
        s.commit()
    form["stage_seen"] = "assessed"  # forged: matches, but this stage takes no scope
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
    assert resp.status_code == 409
    assert _lines(factory, planned)["odd"].pm_estimate is None


def test_draft_without_a_csrf_token_writes_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    resp = client.post(f"/units/{planned.unit_id}/plan/_total", data=full_form(client, planned))
    assert resp.status_code == 403
    assert _lines(factory, planned)["odd"].pm_estimate is None


@pytest.mark.parametrize(
    ("t", "status"),
    [("0", 200), ("86400", 200), ("86400.001", 422), ("nan", 422), ("inf", 422), ("", 422)],
)
def test_evidence_time_boundaries(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, t: str, status: int
) -> None:
    with factory() as s:
        media = Media(
            unit_id=planned.unit_id,
            phase="before",
            room=None,
            kind="video",
            mime="video/mp4",
            storage_key=f"{planned.unit_id}/v.mp4",
            sha256="1" * 64,
            bytes=1,
        )
        s.add(media)
        s.commit()
        media_id = media.id
    csrf(client)
    resp = client.get(f"/units/{planned.unit_id}/media/{media_id}/view", params={"t": t})
    assert resp.status_code == status
    if status == 200:
        assert f"/media/{media_id}#t={t}" in resp.text


def test_overview_of_nothing_and_of_an_overrun() -> None:
    empty = tracking_overview([], [], {})
    assert (empty.tasks_total, empty.approved, empty.remaining, empty.planned_finish) == (
        0,
        Decimal(0),
        Decimal(0),
        None,
    )
    tasks = [
        SimpleNamespace(status="done", planned_finish=date(2026, 12, 3)),
        SimpleNamespace(status="blocked", planned_finish=date(2026, 12, 9)),
    ]
    lines = [SimpleNamespace(id="a", total=Decimal("10.00"))]
    over = tracking_overview(tasks, lines, {"a": Decimal("10.01"), "gone": Decimal("99")})  # type: ignore[arg-type]
    assert (over.tasks_done, over.tasks_total, over.blocked) == (1, 2, 1)
    assert over.remaining == Decimal("-0.01")
    assert over.planned_finish == date(2026, 12, 9)
