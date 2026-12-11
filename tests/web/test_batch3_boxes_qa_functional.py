"""QA functional checks for batch 3: boxes on photo links, and an admin reading the QA review.

Written by the independent QA pass against commit 1ed07b1. Each test pins one rule the change
claims: issue links draw that issue's box, the gallery's ``ev=all`` draws every live issue's box,
removed issues' boxes are never drawn, leasing never sees boxes, and an admin reads the QA review
without the decision form, re-run or file downloads.
"""

import re
from collections.abc import Callable

import pytest
from assign_support import assign, seated
from conftest import LoginAs, csrf
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qa_support import QaWorld, make_qa_unit
from seed_units import add_frame, add_issue, add_media, add_unit
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Issue, IssueEvidence, Media, Unit, User
from reno_agents.media.store import MediaStore

LAYER = '<svg class="box-layer"'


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


def _remove_issue_of(factory: sessionmaker[Session], evidence_id: str) -> None:
    with factory() as s:
        row = s.get(IssueEvidence, evidence_id)
        assert row is not None
        issue = s.get(Issue, row.issue_id)
        assert issue is not None
        issue.removed = True
        s.commit()


def _view(client: TestClient, unit_id: str, media_id: str, **params: str) -> str:
    resp = client.get(f"/units/{unit_id}/media/{media_id}/view", params=params)
    assert resp.status_code == 200, resp.text[:300]
    return resp.text


# --- media view: ev=all ------------------------------------------------------------------------


def test_ev_all_on_a_video_draws_nothing_and_plays_the_video(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-VID-ALL", stage="assessed")
    m = add_media(factory, store, u, kind="video")
    add_frame(factory, store, m, u, "4.5")
    _boxed(factory, u, m, ts="4.5")
    login_as("pm")
    html = _view(client, u, m, ev="all")
    assert LAYER not in html and "<video" in html


def test_ev_all_on_a_photo_with_no_boxes_shows_the_plain_photo(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-NOBOX", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m, box=None)  # an issue on it, but no box
    login_as("pm")
    html = _view(client, u, m, ev="all")
    assert LAYER not in html
    assert f'<img src="/units/{u}/media/{m}" alt="Before photo, Kitchen">' in html


def test_ev_all_with_one_box_says_the_issue(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-ONE", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m)
    _boxed(factory, u, m, box=None)
    login_as("pm")
    html = _view(client, u, m, ev="all")
    assert html.count(LAYER) == 1 and "with the issue marked" in html


def test_ev_all_ignores_another_units_issue_boxed_on_this_photo(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-X-MINE", stage="assessed")
    m = add_media(factory, store, u)
    theirs = add_unit(factory, "QF-X-THEIRS", stage="assessed")
    _boxed(factory, theirs, m, box=(0.1, 0.1, 0.3, 0.3))  # a foreign row naming this media
    mine = _boxed(factory, u, m)
    login_as("pm")
    html = _view(client, u, m, ev="all")
    assert html.count(LAYER) == 1 and 'x="100" y="100"' not in html
    # and the foreign row doesn't make an unboxed photo look boxed on the unit page
    _remove_issue_of(factory, mine)
    page = client.get(f"/units/{u}").text
    assert f"/media/{m}/view?back=unit&amp;ev=all" not in page


@pytest.mark.parametrize("value", ["ALL", "All", " all", "all ", "all,all", "%61ll"])
def test_ev_all_is_exact(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    value: str,
) -> None:
    u = add_unit(factory, "QF-EXACT", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m)
    login_as("pm")
    assert LAYER not in _view(client, u, m, ev=value)


def test_ev_all_with_an_unusable_stored_box_degrades_to_the_plain_photo(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-BADBOX", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m, box=(0.9, 0.9, 0.1, 0.1))  # inverted
    _boxed(factory, u, m, box=(0.2, None, None, None))  # partial
    _boxed(factory, u, m, box=(-5.0, -5.0, 9.0, 9.0))  # far outside
    login_as("pm")
    html = _view(client, u, m, ev="all")
    assert LAYER not in html and "<img" in html


@pytest.mark.parametrize(
    "roles", [("field_inspector",), ("asset_manager",), ("qa_reviewer",), ("admin",)]
)
def test_ev_all_for_every_role_that_sees_the_unit(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    roles: tuple[str, ...],
) -> None:
    u = add_unit(factory, "QF-ROLES", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m)
    _boxed(factory, u, m, box=(0.6, 0.6, 0.9, 0.9))
    login_as(*roles)
    assert _view(client, u, m, ev="all").count(LAYER) == 2


def test_leasing_gets_no_boxes_with_all_or_an_id_even_with_many_issues(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-LEASE", stage="ready_to_lease")
    after = add_media(factory, store, u, phase="after")
    before = add_media(factory, store, u, phase="before")
    a = _boxed(factory, u, after)
    _boxed(factory, u, after, box=(0.6, 0.6, 0.9, 0.9))
    _boxed(factory, u, before)
    login_as("leasing")
    for ev in ("all", a):
        html = _view(client, u, after, ev=ev, back="unit")
        assert LAYER not in html and "<rect" not in html and "issue" not in html.lower()
    assert client.get(f"/units/{u}/media/{before}/view?ev=all").status_code == 404


# --- removed issues ----------------------------------------------------------------------------


def test_a_removed_issues_box_is_not_drawn_by_its_evidence_id(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    """The unit page linked ``ev=<id>``; the issue is then removed; the link is followed.

    The change says removed issues' boxes are never drawn. ``_evidence_box`` doesn't look at
    ``Issue.removed``, so the old link still draws the removed issue's box.
    """
    u = add_unit(factory, "QF-RM-LATE", stage="assessed")
    m = add_media(factory, store, u)
    ev = _boxed(factory, u, m)
    login_as("pm")
    page = client.get(f"/units/{u}").text
    assert f"/media/{m}/view?back=unit&amp;ev={ev}" in page
    _remove_issue_of(factory, ev)
    assert LAYER not in _view(client, u, m, back="unit", ev=ev)


def test_a_removed_issue_alone_gives_no_all_link_and_no_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-RM-ONLY", stage="assessed")
    m = add_media(factory, store, u)
    _boxed(factory, u, m, removed=True)
    login_as("pm")
    page = client.get(f"/units/{u}").text
    assert f'href="/units/{u}/media/{m}/view?back=unit"' in page
    assert "ev=all" not in page
    assert LAYER not in _view(client, u, m, ev="all")


# --- unit page links ---------------------------------------------------------------------------


def test_unit_page_issue_links_carry_ev_only_when_there_is_a_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-LINKS", stage="assessed")
    photo = add_media(factory, store, u)
    plain = add_media(factory, store, u, room="Bath")
    video = add_media(factory, store, u, kind="video")
    boxed_ev = _boxed(factory, u, photo)
    plain_ev = _boxed(factory, u, plain, box=None)
    video_ev = _boxed(factory, u, video, ts="4.5")
    login_as("pm")
    page = client.get(f"/units/{u}").text
    assert f'href="/units/{u}/media/{photo}/view?back=unit&amp;ev={boxed_ev}"' in page
    assert f'href="/units/{u}/media/{plain}/view?back=unit"' in page
    assert plain_ev not in page
    assert f'href="/units/{u}/media/{video}/view?back=unit&amp;t=4.5&amp;ev={video_ev}"' in page
    # a video tile in the gallery never asks for every box
    assert f"/media/{video}/view?back=unit&amp;ev=all" not in page
    assert f"/media/{plain}/view?back=unit&amp;ev=all" not in page


def test_unit_page_video_issue_link_opens_its_frame_with_the_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "QF-VFRAME", stage="assessed")
    video = add_media(factory, store, u, kind="video")
    frame = add_frame(factory, store, video, u, "4.5")
    ev = _boxed(factory, u, video, ts="4.5")
    login_as("pm")
    html = _view(client, u, video, back="unit", t="4.5", ev=ev)
    assert html.count(LAYER) == 1 and f"/frames/{frame}" in html
    assert f'href="/units/{u}/media/{video}/view?back=unit&amp;t=4.5">Play from here' in html


# --- QA review page ----------------------------------------------------------------------------


@pytest.fixture
def pm(make_user: Callable[..., User]) -> User:
    return make_user("pm")


@pytest.fixture
def world(factory: sessionmaker[Session], pm: User) -> QaWorld:
    return make_qa_unit(factory, pm_user_id=pm.id)


def _set_box(factory: sessionmaker[Session], media_id: str, box: tuple[float, ...]) -> str:
    with factory() as s:
        row = s.scalars(select(IssueEvidence).where(IssueEvidence.media_id == media_id)).one()
        row.box_x1, row.box_y1, row.box_x2, row.box_y2 = box
        s.commit()
        return row.id


def _qa_links(html: str, unit_id: str) -> list[str]:
    return re.findall(rf'href="(/units/{unit_id}/media/[^"]+/view\?back=qa[^"]*)"', html)


@pytest.mark.parametrize("which", ["latest", "old"])
def test_admin_may_not_fetch_the_pdf_or_bundle_of_any_report(
    client: TestClient, login_as: LoginAs, world: QaWorld, which: str
) -> None:
    login_as("admin")
    report = world.report_id if which == "latest" else world.old_report_id
    assert client.get(f"/units/{world.unit_id}/qa/{report}/pdf").status_code == 403
    assert client.get(f"/units/{world.unit_id}/qa/{report}/bundle.zip").status_code == 403


def test_admin_cannot_decide_or_rerun(
    client: TestClient, login_as: LoginAs, world: QaWorld, factory: sessionmaker[Session]
) -> None:
    login_as("admin")
    token = csrf(client)
    data = {"report_id": world.report_id, "decision": "pass", "note": "", "csrf_token": token}
    assert client.post(f"/units/{world.unit_id}/qa/decide", data=data).status_code == 403
    assert (
        client.post(f"/units/{world.unit_id}/qa/rerun", data={"csrf_token": token}).status_code
        == 403
    )
    with factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None and unit.stage == "qa_review"


def test_admin_page_lists_earlier_reports_without_their_files(
    client: TestClient, login_as: LoginAs, world: QaWorld
) -> None:
    login_as("admin")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert "Earlier run, replaced." in html
    assert world.old_report_id not in html or f"/qa/{world.old_report_id}/pdf" not in html
    assert "Open PDF" not in html and "Download bundle" not in html


def test_a_viewer_still_gets_the_files_for_both_reports(
    client: TestClient, login_as: LoginAs, world: QaWorld, factory: sessionmaker[Session]
) -> None:
    assign(factory, world.unit_id, login_as("asset_manager"))
    html = client.get(f"/units/{world.unit_id}/qa").text
    for report in (world.report_id, world.old_report_id):
        assert f"/units/{world.unit_id}/qa/{report}/pdf" in html
        assert f"/units/{world.unit_id}/qa/{report}/bundle.zip" in html


def test_admin_with_a_viewer_role_gets_the_files(
    client: TestClient, login_as: LoginAs, world: QaWorld, factory: sessionmaker[Session]
) -> None:
    assign(factory, world.unit_id, login_as("admin", "asset_manager"))
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert f"/qa/{world.report_id}/pdf" in html


@pytest.mark.parametrize(
    ("stage", "shown"),
    [
        ("assessed", False),
        ("in_progress", False),
        ("complete", True),
        ("qa_review", True),
        ("ready_to_lease", True),
    ],
)
def test_admin_header_link_follows_the_stage(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    world: QaWorld,
    stage: str,
    shown: bool,
) -> None:
    with factory() as s:
        unit = s.get(Unit, world.unit_id)
        assert unit is not None
        unit.stage = stage
        s.commit()
    login_as("admin")
    page = client.get(f"/units/{world.unit_id}").text
    assert (f'href="/units/{world.unit_id}/qa"' in page) is shown


def test_after_links_never_carry_a_box_even_when_the_photo_has_one(
    client: TestClient, login_as: LoginAs, world: QaWorld, factory: sessionmaker[Session]
) -> None:
    after = world.media["after_kitchen"]
    with factory() as s:
        s.add(
            IssueEvidence(
                issue_id=world.issues["Kitchen"],
                media_id=after,
                box_x1=0.1, box_y1=0.1, box_x2=0.2, box_y2=0.2,
            )
        )  # fmt: skip
        s.commit()
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    after_links = [h for h in _qa_links(html, world.unit_id) if f"/media/{after}/" in h]
    assert after_links, "the after photo is linked"
    # the after photo may also appear on the "before" side as the issue's own evidence; that
    # link names an evidence id, never "all"; the "After" column links carry no ev at all
    after_col = html.split('<p class="qa-evidence-title">After</p>')[1:]
    for chunk in after_col:
        ul = chunk.split("</ul>")[0]
        assert "ev=" not in ul


def test_fallback_before_photos_use_all_when_marked_and_videos_never(
    client: TestClient, login_as: LoginAs, world: QaWorld, factory: sessionmaker[Session]
) -> None:
    """The Living line's issue loses its evidence, so its "before" falls back to the room's
    before media: the video (no ev) and a new before photo boxed by another live issue."""
    with factory() as s:
        for row in s.scalars(
            select(IssueEvidence).where(IssueEvidence.issue_id == world.issues["Living"])
        ):
            s.delete(row)
        photo = Media(
            unit_id=world.unit_id, phase="before", room="Living", kind="photo",
            mime="image/jpeg", storage_key=f"{world.unit_id}/qf-living", sha256="1" * 64,
            bytes=10, width=10, height=10,
        )  # fmt: skip
        unmarked = Media(
            unit_id=world.unit_id, phase="before", room="Living", kind="photo",
            mime="image/jpeg", storage_key=f"{world.unit_id}/qf-living-2", sha256="2" * 64,
            bytes=10, width=10, height=10,
        )  # fmt: skip
        s.add_all([photo, unmarked])
        s.flush()
        s.add(
            IssueEvidence(
                issue_id=world.issues["Kitchen"], media_id=photo.id,
                box_x1=0.1, box_y1=0.1, box_x2=0.3, box_y2=0.3,
            )
        )  # fmt: skip
        s.commit()
        photo_id, unmarked_id = photo.id, unmarked.id
    video = world.media["before_living"]
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    links = _qa_links(html, world.unit_id)
    assert f"/units/{world.unit_id}/media/{photo_id}/view?back=qa&amp;ev=all" in links
    assert f"/units/{world.unit_id}/media/{unmarked_id}/view?back=qa" in links
    assert f"/units/{world.unit_id}/media/{video}/view?back=qa" in links
    assert not any(f"/media/{video}/" in h and "ev=" in h for h in links)
    # following the link draws the box
    drawn = _view(client, world.unit_id, photo_id, back="qa", ev="all")
    assert drawn.count(LAYER) == 1


def test_qa_before_link_of_a_line_whose_issue_was_removed_draws_no_box(
    client: TestClient, login_as: LoginAs, world: QaWorld, factory: sessionmaker[Session]
) -> None:
    """Planning keeps lines whose issue was removed (``FLAG_ISSUE_REMOVED``), so a QA line can
    point at a removed issue. Its "before" link must not draw the removed issue's box."""
    photo = world.media["before_kitchen"]
    ev = _set_box(factory, photo, (0.25, 0.25, 0.5, 0.5))
    with factory() as s:
        issue = s.get(Issue, world.issues["Kitchen"])
        assert issue is not None
        issue.removed = True
        s.commit()
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    links = [h for h in _qa_links(html, world.unit_id) if f"/media/{photo}/" in h]
    assert links
    for h in links:
        params = dict(p.split("=", 1) for p in h.split("?", 1)[1].split("&amp;"))
        drawn = _view(client, world.unit_id, photo, **params)
        assert LAYER not in drawn, f"{h} draws the removed issue's box ({ev})"


def test_qa_before_link_for_video_evidence_opens_the_frame_with_the_box(
    client: TestClient,
    login_as: LoginAs,
    world: QaWorld,
    factory: sessionmaker[Session],
    store: MediaStore,
) -> None:
    video = world.media["before_living"]
    frame = add_frame(factory, store, video, world.unit_id, "4.5")
    ev = _set_box(factory, video, (0.1, 0.1, 0.4, 0.4))
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    href = f"/units/{world.unit_id}/media/{video}/view?back=qa&amp;t=4.5&amp;ev={ev}"
    assert href in _qa_links(html, world.unit_id)
    drawn = _view(client, world.unit_id, video, back="qa", t="4.5", ev=ev)
    assert drawn.count(LAYER) == 1 and f"/frames/{frame}" in drawn
    assert f'href="/units/{world.unit_id}/qa"' in drawn  # Back to QA review


def test_qa_page_with_an_issue_evidence_on_another_units_media_links_nothing_foreign(
    client: TestClient,
    login_as: LoginAs,
    world: QaWorld,
    factory: sessionmaker[Session],
    store: MediaStore,
) -> None:
    other = add_unit(factory, "QF-QA-OTHER", stage="assessed")
    foreign = add_media(factory, store, other)
    with factory() as s:
        s.add(
            IssueEvidence(
                issue_id=world.issues["Kitchen"], media_id=foreign,
                box_x1=0.1, box_y1=0.1, box_x2=0.3, box_y2=0.3,
            )
        )  # fmt: skip
        s.commit()
    login_as("qa_reviewer")
    html = client.get(f"/units/{world.unit_id}/qa").text
    assert foreign not in html and other not in html
