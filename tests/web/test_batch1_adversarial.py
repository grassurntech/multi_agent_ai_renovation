"""Adversarial tests for user testing batch 1 (61b6c73..59a5791).

Each test states the behaviour a safe app would have. A failing test is a finding.
"""

import re

import pytest
from assign_support import assign, seated
from conftest import LoginAs
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plan_support import (
    PlannedUnit,
    full_form,
    make_planned_unit,
    page_tokens,
    panel_fields,
    pin_today,  # noqa: F401  (fixture)
    post_form,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.models import Approval, Media, PurchaseOrder, ScopeLine, Unit, User

pytestmark = pytest.mark.usefixtures("pin_today")

CANARY = '"><script>CANARY-7f3a</script>'


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def pm(login_as: LoginAs) -> User:
    return login_as("pm")


@pytest.fixture
def planned(factory: sessionmaker[Session], web_settings: Settings, pm: User) -> PlannedUnit:
    return make_planned_unit(factory, web_settings, pm_user_id=pm.id)


def _lines(factory: sessionmaker[Session], planned: PlannedUnit) -> dict[str, tuple]:
    with factory() as s:
        out = {}
        for name, line_id in planned.lines.items():
            ln = s.get(ScopeLine, line_id)
            assert ln is not None
            out[name] = (ln.included, ln.primary_sku, ln.pm_estimate, ln.total)
        return out


def _stage(factory: sessionmaker[Session], unit_id: str) -> str:
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        return unit.stage


def _total(client: TestClient, planned: PlannedUnit, form: dict) -> object:
    return post_form(client, f"/units/{planned.unit_id}/plan/_total", form)


# --- 1. stale pages ---------------------------------------------------------------------------


def test_stale_tab_submit_does_not_overwrite_newer_saved_choices(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    """Tab A is opened. Tab B then drops 'floor' and 'dish' and saves. Tab A presses Submit."""
    tab_a = full_form(client, planned)  # every line but spare, tokens of the page as first read
    tab_b = {**full_form(client, planned), "include": [planned.lines["paint"]]}
    resp = _total(client, planned, tab_b)
    assert resp.status_code == 200 and "Choices saved" in resp.text

    # Tab A autosaving is refused...
    assert _total(client, planned, tab_a).status_code == 409
    # ...so its Submit must be refused too.
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", tab_a)
    state = _lines(factory, planned)
    with factory() as s:
        approvals = [(a.decision, str(a.total)) for a in s.scalars(select(Approval))]
        pos = len(list(s.scalars(select(PurchaseOrder))))
    print("submit", resp.status_code, _stage(factory, planned.unit_id), approvals, "POs", pos)
    print({k: v[0] for k, v in state.items()})
    assert resp.status_code == 409, (
        f"a page that is behind submitted over the saved choices: {approvals}, {pos} POs"
    )


def test_the_former_pms_open_page_cannot_submit_after_a_hand_over(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    a_form = full_form(client, planned)
    with TestClient(app, follow_redirects=False) as other:
        assign(factory, planned.unit_id, login_as("pm", on=other))
        b_form = {**full_form(other, planned), "include": [planned.lines["trim"]]}
        assert "Choices saved" in _total(other, planned, b_form).text
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", a_form)
    assert resp.status_code == 404
    assert _stage(factory, planned.unit_id) == "planned"


def test_stale_swap_submit_reverts_other_tabs_swap(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    paint = planned.lines["paint"]
    tab_a = full_form(client, planned)  # A's page shows PNT-002
    swap = panel_fields(factory, paint, sku="PNT-001")
    saved = post_form(client, f"/units/{planned.unit_id}/plan/lines/{paint}", swap)
    assert saved.status_code == 303
    resp = post_form(client, f"/units/{planned.unit_id}/plan/submit", tab_a)
    print(resp.status_code, _lines(factory, planned)["paint"])
    assert resp.status_code == 409


# --- 2. the draft endpoint --------------------------------------------------------------------


def test_draft_without_csrf_writes_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = {**full_form(client, planned), "include": []}
    before = _lines(factory, planned)
    resp = client.post(f"/units/{planned.unit_id}/plan/_total", data=form)
    assert resp.status_code == 403
    resp = client.post(
        f"/units/{planned.unit_id}/plan/_total", data={**form, "csrf_token": "forged"}
    )
    assert resp.status_code == 403
    assert _lines(factory, planned) == before


@pytest.mark.parametrize("drop", ["stage_seen", "lines_seen", "choices_seen"])
def test_draft_missing_one_seen_field_only_prices(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, drop: str
) -> None:
    form = {**full_form(client, planned), "include": [planned.lines["paint"]]}
    del form[drop]
    before = _lines(factory, planned)
    assert _total(client, planned, form).status_code == 200
    assert _lines(factory, planned) == before


@pytest.mark.parametrize(
    "bad",
    [
        "' OR 1=1 --",
        "../../etc/passwd",
        CANARY,
        "x" * 100_000,
        "PNT-002\x00",
        "NOPE-1",
    ],
)
def test_a_hostile_item_saves_nothing(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, bad: str
) -> None:
    paint = planned.lines["paint"]
    before = _lines(factory, planned)
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{paint}",
        panel_fields(factory, paint, sku=bad),
    )
    assert resp.status_code == 422, resp.text[:200]
    assert "<script>CANARY" not in resp.text
    assert "x" * 1_001 not in resp.text  # what was typed is not echoed at any length
    assert _lines(factory, planned) == before


@pytest.mark.parametrize(
    "bad",
    ["-0", "1e9", "NaN", "Infinity", "100000000.01", "999999999999", "12.", "1.234",
     "١٢", "5" * 5000, "1_000"],
)  # fmt: skip
@pytest.mark.parametrize("included", ["yes", "no"])
def test_a_hostile_estimate_saves_nothing_and_never_500s(
    client: TestClient,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
    bad: str,
    included: str,
) -> None:
    odd = planned.lines["odd"]
    before = _lines(factory, planned)
    resp = post_form(
        client,
        f"/units/{planned.unit_id}/plan/lines/{odd}",
        panel_fields(factory, odd, estimate=bad, included=included),
    )
    assert resp.status_code == 422, resp.text[:200]
    assert _lines(factory, planned) == before


@pytest.mark.parametrize("amount", ["0", "0.00", "0.1", "007", "100000000", "99999999.99", " 5 "])
def test_saved_token_matches_the_reloaded_page(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, amount: str
) -> None:
    """The digest handed back must equal the digest of what the database reads back."""
    form = {
        **full_form(client, planned, odd_estimate=amount),
        f"swap_{planned.lines['paint']}": "PNT-003",
    }
    resp = _total(client, planned, form)
    assert "Choices saved" in resp.text, resp.text
    token = re.search(r'name="choices_seen" value="([^"]+)"', resp.text).group(1)
    assert page_tokens(client, planned.unit_id)["choices_seen"] == token
    form["choices_seen"] = token
    assert "Choices saved" in _total(client, planned, form).text


def test_draft_with_another_units_line_id_writes_nothing_anywhere(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
) -> None:
    victim = make_planned_unit(factory, web_settings, pm_user_id=None, code="U-VICTIM")
    before_v, before = _lines(factory, victim), _lines(factory, planned)
    form = full_form(client, planned)
    form["include"] = [planned.lines["paint"], victim.lines["paint"]]
    resp = _total(client, planned, form)
    assert "Choices saved" not in resp.text and victim.lines["paint"] not in resp.text
    form["include"] = [planned.lines["paint"]]
    form[f"estimate_{victim.lines['odd']}"] = "999"
    form[f"swap_{victim.lines['paint']}"] = "PNT-001"
    assert _total(client, planned, form).status_code == 200
    assert _lines(factory, victim) == before_v
    assert _lines(factory, planned) != before  # own lines saved, foreign keys ignored


def test_draft_tokens_of_one_unit_are_useless_on_another(
    client: TestClient,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
    pm: User,
) -> None:
    other = make_planned_unit(factory, web_settings, pm_user_id=pm.id, code="U-OTHER")
    form = full_form(client, planned)
    before = _lines(factory, other)
    resp = post_form(client, f"/units/{other.unit_id}/plan/_total", {**form, "include": []})
    assert resp.status_code == 409
    assert _lines(factory, other) == before


def test_draft_by_deactivated_or_foreign_pm_is_refused(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    planned: PlannedUnit,
) -> None:
    form = {**full_form(client, planned), "include": []}
    before = _lines(factory, planned)
    for roles, status in ((("pm",), 404), (("pm", "admin"), 403)):
        with TestClient(app, follow_redirects=False) as other:
            login_as(*roles, on=other)
            resp = post_form(other, f"/units/{planned.unit_id}/plan/_total", form)
        assert resp.status_code == status, roles
    assert _lines(factory, planned) == before


def test_draft_after_stage_moved_with_forged_stage_seen(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    form = full_form(client, planned)
    assert post_form(client, f"/units/{planned.unit_id}/plan/submit", form).status_code == 303
    before = _lines(factory, planned)
    stage = _stage(factory, planned.unit_id)
    resp = _total(client, planned, {**form, "stage_seen": stage, "include": []})
    assert resp.status_code == 409
    assert _lines(factory, planned) == before


def test_total_fragment_escapes_model_text(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit
) -> None:
    with factory() as s:
        ln = s.get(ScopeLine, planned.lines["odd"])
        ln.description = CANARY
        ln.room = "<img src=x>"
        s.commit()
    for odd in ("", "500"):
        resp = _total(client, planned, full_form(client, planned, odd_estimate=odd))
        assert resp.status_code == 200
        assert "<script>CANARY" not in resp.text and "<img src=x>" not in resp.text
    page = client.get(f"/units/{planned.unit_id}/plan").text
    assert "<script>CANARY" not in page


# --- 3. the evidence page ---------------------------------------------------------------------


def _add_media(
    factory: sessionmaker[Session],
    unit_id: str,
    *,
    phase: str = "before",
    kind: str = "photo",
    room: str | None = "Kitchen",
    sha: str = "a" * 64,
) -> str:
    with factory() as s:
        m = Media(
            unit_id=unit_id,
            phase=phase,
            room=room,
            kind=kind,
            mime="image/jpeg" if kind == "photo" else "video/mp4",
            storage_key=f"{unit_id}/{sha[:8]}.bin",
            sha256=sha,
            bytes=1,
        )
        s.add(m)
        s.commit()
        return m.id


@pytest.mark.parametrize(
    "back",
    ["//evil.example.com", "https://evil.example.com", "javascript:alert(1)", "/\\evil.example.com",
     "ISSUES", "issues/../..", "__class__", CANARY, "x" * 10000, "", "%0d%0aSet-Cookie:a=1"],
)  # fmt: skip
def test_evidence_back_never_leaves_the_fixed_list(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, back: str
) -> None:
    mid = _add_media(factory, planned.unit_id)
    resp = client.get(f"/units/{planned.unit_id}/media/{mid}/view", params={"back": back})
    assert resp.status_code == 200
    main = resp.text.split('<main id="main"', 1)[1].split("</main>", 1)[0]
    hrefs = re.findall(r'href="([^"]*)"', main)
    assert hrefs == [f"/units/{planned.unit_id}", f"/units/{planned.unit_id}/media/{mid}"]
    assert "evil.example.com" not in main and "CANARY" not in main


@pytest.mark.parametrize(
    "t", ["-1", "86400.001", "nan", "inf", "-inf", "1e309", "abc", "", "1;2", '5" onerror="x']
)
def test_evidence_bad_time_is_422(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, t: str
) -> None:
    mid = _add_media(factory, planned.unit_id, kind="video")
    resp = client.get(f"/units/{planned.unit_id}/media/{mid}/view", params={"t": t})
    assert resp.status_code == 422, resp.status_code
    assert 'onerror="x' not in resp.text


@pytest.mark.parametrize(
    ("t", "shown"),
    [("0", "0"), ("-0.0", "-0"), ("1e-9", "0"), ("86400", "86400"), ("10.50", "10.5")],
)
def test_evidence_odd_but_legal_times(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, t: str, shown: str
) -> None:
    mid = _add_media(factory, planned.unit_id, kind="video")
    resp = client.get(f"/units/{planned.unit_id}/media/{mid}/view", params={"t": t})
    assert resp.status_code == 200
    assert f'#t={shown}"' in resp.text


def test_evidence_is_scoped_to_the_unit_and_to_leasing_rules(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    web_settings: Settings,
    planned: PlannedUnit,
) -> None:
    other = make_planned_unit(factory, web_settings, pm_user_id=None, code="U-OTHER2")
    mine = _add_media(factory, planned.unit_id)
    theirs = _add_media(factory, other.unit_id, sha="b" * 64)
    assert client.get(f"/units/{planned.unit_id}/media/{theirs}/view").status_code == 404
    assert client.get(f"/units/nope/media/{mine}/view").status_code == 404
    after_photo = _add_media(factory, planned.unit_id, phase="after", sha="c" * 64)
    after_video = _add_media(factory, planned.unit_id, phase="after", kind="video", sha="d" * 64)
    with TestClient(app, follow_redirects=False) as anon:
        assert anon.get(f"/units/{planned.unit_id}/media/{mine}/view").status_code == 303
    with TestClient(app, follow_redirects=False) as lease:
        login_as("leasing", on=lease)
        url = f"/units/{planned.unit_id}/media/{{}}/view"
        for mid in (mine, after_photo, after_video):
            assert lease.get(url.format(mid)).status_code == 404  # unit not ready
        with factory() as s:
            s.get(Unit, planned.unit_id).stage = "ready_to_lease"
            s.commit()
        assert lease.get(url.format(mine)).status_code == 404
        assert lease.get(url.format(after_video)).status_code == 404
        page = lease.get(url.format(after_photo), params={"back": "issues"})
        assert page.status_code == 200 and 'href="/leasing">Back to leasing' in page.text
        assert f'href="/units/{planned.unit_id}/issues"' not in page.text


# --- 4. add issue -----------------------------------------------------------------------------


@pytest.mark.parametrize("room", ["", "   ", "\t\n", "　", None])
def test_add_issue_blank_room_is_refused(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, room: str | None
) -> None:
    data = {"category": "paint", "description": "Scuffed wall", "severity": "minor"}
    if room is not None:
        data["room"] = room
    resp = post_form(client, f"/units/{planned.unit_id}/issues/add", data)
    assert resp.status_code in (409, 422), resp.status_code


# --- 5. size limits ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [900, 5000, 200_000])
def test_draft_with_a_flood_of_ids_is_refused_without_a_500(
    client: TestClient, factory: sessionmaker[Session], planned: PlannedUnit, extra: int
) -> None:
    form = full_form(client, planned)
    form["include"] = [planned.lines["paint"]] + [f"CANARY-7f3a-{i}" for i in range(extra)]
    before = _lines(factory, planned)
    resp = _total(client, planned, form)
    assert resp.status_code < 500
    assert "CANARY-7f3a" not in resp.text and len(resp.text) < 20_000
    assert _lines(factory, planned) == before
