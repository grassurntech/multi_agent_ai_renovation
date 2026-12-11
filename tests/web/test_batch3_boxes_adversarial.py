"""Adversarial checks for the issue-box links (``ev`` / ``ev=all``) and the admin QA read.

Written by the QA adversarial pass on 1ed07b1. Each test states the attack and the expected
(safe) behaviour; a failing test is a finding.
"""

import time
from collections.abc import Callable, Iterator
from decimal import Decimal

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qa_support import QaWorld, make_qa_unit
from seed_units import add_frame, add_issue, add_media, add_unit
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Issue, IssueEvidence, Unit, User
from reno_agents.media.store import MediaStore

LAYER = '<svg class="box-layer"'
CANARY = "CANARY-7f3a"


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    return seated(login_as, factory)


@pytest.fixture
def store(app: FastAPI) -> MediaStore:
    return app.state.store  # type: ignore[no-any-return]


def _boxed(
    factory: sessionmaker[Session],
    unit_id: str,
    media_id: str,
    *,
    ts: str | None = None,
    box: tuple[float | None, float | None, float | None, float | None] | None = (
        0.25,
        0.25,
        0.5,
        0.5,
    ),
    removed: bool = False,
) -> str:
    issue_id = add_issue(
        factory, unit_id, description="Boxed issue", evidence=(media_id, ts), removed=removed
    )
    with factory() as s:
        ev = s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id == issue_id)).one()
        if box is not None:
            ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2 = box
        s.commit()
        return ev.id


# --- cross-unit / cross-media leakage -------------------------------------------------------


def test_other_units_evidence_id_draws_nothing(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    a = add_unit(factory, "X-A", stage="assessed")
    b = add_unit(factory, "X-B", stage="assessed")
    ma = add_media(factory, store, a)
    mb = add_media(factory, store, b)
    ev_b = _boxed(factory, b, mb, box=(0.6, 0.6, 0.9, 0.9))
    login_as("pm")
    html = client.get(f"/units/{a}/media/{ma}/view?ev={ev_b}").text
    assert LAYER not in html and ev_b not in html


def test_foreign_issue_with_evidence_on_my_photo_is_not_drawn(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    """Corrupt data: unit B's issue holds evidence that points at unit A's photo."""
    a = add_unit(factory, "X-A2", stage="assessed")
    b = add_unit(factory, "X-B2", stage="assessed")
    ma = add_media(factory, store, a)
    ev_b = _boxed(factory, b, ma, box=(0.6, 0.6, 0.9, 0.9))
    login_as("pm")
    assert LAYER not in client.get(f"/units/{a}/media/{ma}/view?ev=all").text
    assert LAYER not in client.get(f"/units/{a}/media/{ma}/view?ev={ev_b}").text
    # and the gallery must not offer ev=all for A's photo on B's account
    assert "ev=all" not in client.get(f"/units/{a}").text


def test_ev_all_on_other_units_media_is_404(
    client: TestClient,
    make_user: Callable[..., User],
    factory: sessionmaker[Session],
    store: MediaStore,
) -> None:
    from conftest import login

    a = add_unit(factory, "X-A3", stage="assessed")
    b = add_unit(factory, "X-B3", stage="assessed")
    mb = add_media(factory, store, b)
    _boxed(factory, b, mb)
    pm = make_user("pm")
    with factory() as s:
        unit = s.get(Unit, a)
        assert unit is not None
        unit.pm_user_id = pm.id  # only on A
        s.commit()
    assert login(client, pm.email) == 303
    for path in (f"/units/{a}/media/{mb}/view?ev=all", f"/units/{b}/media/{mb}/view?ev=all"):
        resp = client.get(path)
        assert resp.status_code == 404, path
        assert LAYER not in resp.text


def test_removed_issue_single_ev_is_not_drawn(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    """``ev=all`` hides removed issues; a hand-made ``ev=<removed id>`` should too."""
    u = add_unit(factory, "X-RM", stage="assessed")
    m = add_media(factory, store, u)
    ev = _boxed(factory, u, m, removed=True)
    login_as("pm")
    assert LAYER not in client.get(f"/units/{u}/media/{m}/view?ev=all").text
    assert LAYER not in client.get(f"/units/{u}/media/{m}/view?ev={ev}").text


# --- hostile ev values ----------------------------------------------------------------------

HOSTILE_EV = [
    "ALL",
    "All",
    "all ",
    " all",
    "all\x00",
    "аll",  # Cyrillic a
    "all​",
    "' OR 1=1 --",
    '"><script>alert(1)</script>',
    "%",
    "_",
    "*",
    "a" * 64,
    "‮all",
]


@pytest.mark.parametrize("value", HOSTILE_EV)
def test_hostile_ev_draws_nothing_and_is_not_reflected(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    value: str,
) -> None:
    u = add_unit(factory, "X-HOST", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m)
    login_as("pm")
    resp = client.get(f"/units/{u}/media/{m}/view", params={"ev": value})
    assert resp.status_code in (200, 422)
    assert LAYER not in resp.text
    assert "<script>alert(1)" not in resp.text


def test_overlong_ev_is_refused_not_500(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "X-LONG", stage="assessed")
    m = add_media(factory, store, u)
    login_as("pm")
    resp = client.get(f"/units/{u}/media/{m}/view", params={"ev": "a" * 5_000})
    assert resp.status_code in (400, 414, 422)


def test_repeated_ev_params_do_not_union(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "X-REP", stage="assessed")
    m = add_media(factory, store, u)
    e1 = _boxed(factory, u, m)
    _boxed(factory, u, m, box=(0.6, 0.6, 0.9, 0.9))
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?ev={e1}&ev=all").text
    assert html.count(LAYER) <= 2


# --- video ----------------------------------------------------------------------------------


def test_ev_all_on_video_draws_nothing_and_plays_the_video(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "X-VID", stage="assessed")
    v = add_media(factory, store, u, kind="video")
    add_frame(factory, store, v, u)
    _boxed(factory, u, v, ts="4.5")
    login_as("pm")
    html = client.get(f"/units/{u}/media/{v}/view?ev=all").text
    assert LAYER not in html and "<video" in html


# --- leasing --------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["all", "ALL", "{ev}"])
def test_leasing_never_sees_boxes(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    value: str,
) -> None:
    u = add_unit(factory, "X-LEASE", stage="ready_to_lease")
    m = add_media(factory, store, u, phase="after")
    ev = _boxed(factory, u, m)
    login_as("leasing")
    resp = client.get(f"/units/{u}/media/{m}/view", params={"ev": value.format(ev=ev)})
    assert resp.status_code == 200 and LAYER not in resp.text
    assert "issue" not in resp.text.lower().split("<main", 1)[-1] or "marked" not in resp.text
    page = client.get("/leasing").text
    assert "ev=" not in page


def test_leasing_cannot_open_unit_or_qa_page(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "X-LEASE2", stage="ready_to_lease")
    login_as("leasing")
    assert client.get(f"/units/{u}").status_code in (403, 404)
    assert client.get(f"/units/{u}/qa").status_code == 403


# --- admin on the QA screen -----------------------------------------------------------------


@pytest.fixture
def world(factory: sessionmaker[Session], make_user: Callable[..., User]) -> QaWorld:
    return make_qa_unit(factory, pm_user_id=make_user("pm").id)


def test_admin_cannot_decide_rerun_or_download(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("admin")
    token = csrf(client)
    u, r = world.unit_id, world.report_id
    decide = {"report_id": r, "decision": "pass", "note": "", "csrf_token": token}
    assert client.post(f"/units/{u}/qa/decide", data=decide).status_code == 403
    assert client.post(f"/units/{u}/qa/rerun", data={"csrf_token": token}).status_code == 403
    assert client.get(f"/units/{u}/qa/{r}/pdf").status_code == 403
    assert client.get(f"/units/{u}/qa/{r}/bundle.zip").status_code == 403
    assert client.get(f"/units/{u}/qa/{world.old_report_id}/pdf").status_code == 403


def test_admin_in_reviewer_and_pm_slots_is_offered_nothing(
    client: TestClient,
    factory: sessionmaker[Session],
    make_user: Callable[..., User],
    world: QaWorld,
) -> None:
    """An admin-only user who is (stale data) sitting in the unit's qa and pm slots."""
    from conftest import login

    admin = make_user("admin")
    with factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.qa_user_id = admin.id
        unit.pm_user_id = admin.id
        unit.stage = "qa_review"
        s.commit()
    assert login(client, admin.email) == 303
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert 'name="decision"' not in html and "/qa/rerun" not in html
    assert "/pdf" not in html and "bundle.zip" not in html


def test_field_inspector_and_leasing_still_403_on_qa_page(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    for role in ("field_inspector", "leasing"):
        client.cookies.clear()
        login_as(role)
        assert client.get(f"/units/{world.unit_id}/qa").status_code == 403


def test_admin_unknown_unit_qa_is_404_not_500(client: TestClient, login_as: LoginAs) -> None:
    login_as("admin")
    assert client.get("/units/does-not-exist/qa").status_code == 404


# --- stored values reaching the page --------------------------------------------------------


def test_hostile_room_and_code_are_escaped_on_the_boxed_view(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    payload = f'"><img src=x onerror=alert(1)>{CANARY}'
    u = add_unit(factory, payload[:40], stage="assessed")
    m = add_media(factory, store, u, room=payload)
    _boxed(factory, u, m)
    _boxed(factory, u, m, box=(0.6, 0.6, 0.9, 0.9))
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?ev=all").text
    assert html.count(LAYER) == 2
    assert "<img src=x onerror" not in html
    assert CANARY in html  # it is shown, escaped


# --- size / query abuse ---------------------------------------------------------------------


@pytest.fixture
def query_counter(engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def on(conn: object, cursor: object, statement: str, *a: object) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", on)
    yield seen
    event.remove(engine, "before_cursor_execute", on)


@pytest.mark.xfail(strict=True, reason="FINDING: ev=all draws every box, no cap")
def test_many_boxes_on_one_photo(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    n = 1500
    u = add_unit(factory, "X-MANY", stage="assessed")
    m = add_media(factory, store, u)
    with factory() as s:
        for k in range(n):
            issue = Issue(
                unit_id=u, room="Kitchen", category="flooring", description=f"i{k}",
                severity="minor", confidence=0.9, needs_review=False, removed=False,
                source="assessor",
            )  # fmt: skip
            s.add(issue)
            s.flush()
            s.add(
                IssueEvidence(
                    issue_id=issue.id,
                    media_id=m,
                    box_x1=Decimal("0.1"),
                    box_y1=Decimal("0.1"),
                    box_x2=Decimal("0.3"),
                    box_y2=Decimal("0.3"),
                )  # fmt: skip
            )
        s.commit()
    login_as("pm")
    t0 = time.perf_counter()
    resp = client.get(f"/units/{u}/media/{m}/view?ev=all")
    took = time.perf_counter() - t0
    print(f"\n{n} boxes: {len(resp.content)} bytes in {took:.2f}s")
    # No cap: every box is drawn. Records the size so the finding has a number.
    assert resp.text.count(LAYER) <= 200, f"{resp.text.count(LAYER)} layers, {len(resp.content)} B"


def test_alt_counts_boxes_not_issues(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    """One issue with two evidence rows on the same photo: the alt counts areas, not issues."""
    u = add_unit(factory, "X-ALT", stage="assessed")
    m = add_media(factory, store, u)
    ev = _boxed(factory, u, m)
    with factory() as s:
        first = s.get(IssueEvidence, ev)
        assert first is not None
        s.add(
            IssueEvidence(
                issue_id=first.issue_id,
                media_id=m,
                box_x1=Decimal("0.6"),
                box_y1=Decimal("0.6"),
                box_x2=Decimal("0.9"),
                box_y2=Decimal("0.9"),
            )  # fmt: skip
        )
        s.commit()
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?ev=all").text
    assert html.count(LAYER) == 2
    assert "with 2 issues marked" not in html


def test_unit_page_query_count_does_not_grow_with_photos(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    query_counter: list[str],
) -> None:
    def count_for(n: int) -> int:
        u = add_unit(factory, f"X-Q{n}", stage="assessed")
        for _ in range(n):
            m = add_media(factory, store, u)
            _boxed(factory, u, m)
        client.cookies.clear()
        login_as("pm")
        query_counter.clear()
        assert client.get(f"/units/{u}").status_code == 200
        return len(query_counter)

    small, big = count_for(2), count_for(30)
    print(f"\nunit page queries: 2 photos={small}, 30 photos={big}")
    assert big - small <= 2


def test_qa_page_query_count_admin(
    client: TestClient, login_as: LoginAs, world: QaWorld, query_counter: list[str]
) -> None:
    login_as("admin")
    query_counter.clear()
    assert client.get(f"/units/{world.unit_id}/qa").status_code == 200
    print(f"\nqa page queries (admin): {len(query_counter)}")
