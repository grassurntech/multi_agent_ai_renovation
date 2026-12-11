"""Media serving (Phase 3 Task 8): bytes, thumbnails, frames, Range, scoping."""

import io
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from assign_support import seated
from conftest import LoginAs, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from seed_units import (
    FAKE_MP4,
    FAKE_MP4_SIZE,
    add_frame,
    add_issue,
    add_media,
    add_unit,
    jpeg_bytes,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import Issue, IssueEvidence, User
from reno_agents.media.store import MediaStore
from reno_agents.services.media_sweep import sweep_orphans


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def store(app: FastAPI) -> MediaStore:
    return app.state.store  # type: ignore[no-any-return]


def test_photo_is_served_with_its_stored_type_and_a_safe_name(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-1")
    media_id = add_media(factory, store, unit_id)
    login_as("field_inspector")
    resp = client.get(f"/units/{unit_id}/media/{media_id}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["content-disposition"] == f'inline; filename="{media_id}.jpg"'
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"].startswith("private")
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.content == jpeg_bytes()


def test_media_from_other_unit_is_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    mine = add_unit(factory, "M-MINE")
    theirs = add_unit(factory, "M-THEIRS")
    foreign = add_media(factory, store, theirs)
    foreign_video = add_media(factory, store, theirs, kind="video")
    frame = add_frame(factory, store, foreign_video, theirs)
    login_as("pm")
    for path in (
        f"/units/{mine}/media/{foreign}",
        f"/units/{mine}/media/{foreign}/thumb",
        f"/units/{mine}/media/{foreign_video}/frames/{frame}",
        f"/units/{mine}/media/{foreign}/frames/{frame}",
        f"/units/{theirs}/media/{foreign_video}/frames/{foreign}",
    ):
        resp = client.get(path)
        assert resp.status_code == 404, path
        assert theirs not in resp.text and foreign not in resp.text  # nothing leaks into the error
    assert client.get(f"/units/{theirs}/media/{foreign}").status_code == 200  # the right unit works


def test_unknown_media_and_unknown_unit_are_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session]
) -> None:
    unit_id = add_unit(factory, "M-NONE")
    login_as("pm")
    assert client.get(f"/units/{unit_id}/media/nope").status_code == 404
    assert client.get("/units/nope/media/nope").status_code == 404
    assert client.get(f"/units/{unit_id}/media/nope/thumb").status_code == 404


def test_video_range_request_206(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-VID")
    media_id = add_media(factory, store, unit_id, kind="video")
    login_as("pm")
    url = f"/units/{unit_id}/media/{media_id}"

    whole = client.get(url)
    assert whole.status_code == 200
    assert whole.headers["content-type"] == "video/mp4"
    assert whole.headers["content-length"] == str(FAKE_MP4_SIZE)

    part = client.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.headers["content-range"] == f"bytes 100-199/{FAKE_MP4_SIZE}"
    assert part.content == FAKE_MP4[100:200]
    assert part.headers["content-type"] == "video/mp4"

    tail = client.get(url, headers={"Range": "bytes=-50"})
    assert tail.status_code == 206
    assert tail.content == FAKE_MP4[-50:]

    open_ended = client.get(url, headers={"Range": f"bytes={FAKE_MP4_SIZE - 10}-"})
    assert open_ended.status_code == 206
    assert open_ended.content == FAKE_MP4[-10:]


def test_unsatisfiable_range_is_416(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-416")
    media_id = add_media(factory, store, unit_id, kind="video")
    login_as("pm")
    resp = client.get(
        f"/units/{unit_id}/media/{media_id}",
        headers={"Range": f"bytes={FAKE_MP4_SIZE + 5}-{FAKE_MP4_SIZE + 9}"},
    )
    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{FAKE_MP4_SIZE}"


def test_photo_thumbnail_is_480px_jpeg_and_cached(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-THUMB")
    media_id = add_media(factory, store, unit_id)  # 1600 x 1200
    login_as("pm")
    first = client.get(f"/units/{unit_id}/media/{media_id}/thumb")
    assert first.status_code == 200
    assert first.headers["content-type"] == "image/jpeg"
    assert first.headers["content-disposition"] == f'inline; filename="{media_id}-thumb.jpg"'
    with Image.open(io.BytesIO(first.content)) as img:
        assert max(img.size) == 480
    key = f"{unit_id}/thumbs/{media_id}-480.jpg"
    assert store.get(key) == first.content  # cached in the store under its own key shape
    # The second request serves the stored thumbnail: change the original and it stays the same.
    store.put(f"{unit_id}/{media_id}.jpg", jpeg_bytes((100, 100), (0, 0, 255)))
    assert client.get(f"/units/{unit_id}/media/{media_id}/thumb").content == first.content


def test_small_photo_thumbnail_is_not_enlarged(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-SMALL")
    media_id = add_media(factory, store, unit_id, data=jpeg_bytes((200, 100)))
    login_as("pm")
    resp = client.get(f"/units/{unit_id}/media/{media_id}/thumb")
    with Image.open(io.BytesIO(resp.content)) as img:
        assert img.size == (200, 100)


def test_video_thumbnail_is_its_first_frame_or_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-VTHUMB")
    with_frames = add_media(factory, store, unit_id, kind="video")
    without = add_media(factory, store, unit_id, kind="video", phase="after")
    late = add_frame(factory, store, with_frames, unit_id, "9.0")
    early = add_frame(factory, store, with_frames, unit_id, "1.0")
    login_as("pm")
    thumb = client.get(f"/units/{unit_id}/media/{with_frames}/thumb")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    frame_early = client.get(f"/units/{unit_id}/media/{with_frames}/frames/{early}")
    assert thumb.content == frame_early.content
    assert client.get(f"/units/{unit_id}/media/{with_frames}/frames/{late}").status_code == 200
    assert client.get(f"/units/{unit_id}/media/{without}/thumb").status_code == 404


def test_frame_must_belong_to_the_media_in_the_path(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-FRAME")
    a = add_media(factory, store, unit_id, kind="video")
    b = add_media(factory, store, unit_id, kind="video", phase="after")
    frame_of_a = add_frame(factory, store, a, unit_id)
    login_as("pm")
    assert client.get(f"/units/{unit_id}/media/{a}/frames/{frame_of_a}").status_code == 200
    assert client.get(f"/units/{unit_id}/media/{b}/frames/{frame_of_a}").status_code == 404


def test_missing_file_in_the_store_is_404_not_500(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-GONE")
    media_id = add_media(factory, store, unit_id, put=False)
    login_as("pm")
    assert client.get(f"/units/{unit_id}/media/{media_id}").status_code == 404
    assert client.get(f"/units/{unit_id}/media/{media_id}/thumb").status_code == 404


@pytest.mark.parametrize("mime", ["text/html", "image/svg+xml", "application/x-evil", ""])
def test_a_stored_type_outside_the_allowed_set_is_never_served(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    mime: str,
) -> None:
    unit_id = add_unit(factory, "M-MIME")
    media_id = add_media(factory, store, unit_id, mime=mime, data=b"<script>alert(1)</script>")
    login_as("pm")
    resp = client.get(f"/units/{unit_id}/media/{media_id}")
    assert resp.status_code == 404
    assert "<script>" not in resp.text


def test_leasing_sees_only_finished_photos_of_ready_units(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
) -> None:
    draft = add_unit(factory, "M-ROLE-DRAFT")
    ready = add_unit(factory, "M-ROLE-READY", stage="ready_to_lease")
    other_ready = add_unit(factory, "M-ROLE-OTHER", stage="ready_to_lease")
    draft_media = add_media(factory, store, draft, phase="after")
    after = add_media(factory, store, ready, phase="after")
    before = add_media(factory, store, ready, phase="before")
    progress = add_media(factory, store, ready, phase="progress", room="Bath 1")
    video = add_media(factory, store, ready, phase="after", kind="video")
    frame = add_frame(factory, store, video, ready)
    foreign = add_media(factory, store, other_ready, phase="after")
    login_as("leasing")
    assert client.get(f"/units/{ready}/media/{after}").status_code == 200
    assert client.get(f"/units/{ready}/media/{after}/thumb").status_code == 200
    # Nothing else: not the inspection photos, not videos or their frames, not another unit's,
    # and not a unit that isn't ready. Each is the same 404 as an id that doesn't exist.
    for path in (
        f"/units/{ready}/media/{before}",
        f"/units/{ready}/media/{before}/thumb",
        f"/units/{ready}/media/{progress}",
        f"/units/{ready}/media/{video}",
        f"/units/{ready}/media/{video}/thumb",
        f"/units/{ready}/media/{video}/frames/{frame}",
        f"/units/{ready}/media/{foreign}",
        f"/units/{draft}/media/{draft_media}",
        f"/units/{draft}/media/{draft_media}/thumb",
        f"/units/{ready}/media/nope",
        "/units/nope/media/nope",
    ):
        assert client.get(path).status_code == 404, path
    # ...and not the unit page.
    assert client.get(f"/units/{ready}").status_code == 403


def test_thumbnails_are_not_swept_as_orphans(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
) -> None:
    unit_id = add_unit(factory, "M-SWEEP")
    media_id = add_media(factory, store, unit_id)
    login_as("pm")
    assert client.get(f"/units/{unit_id}/media/{media_id}/thumb").status_code == 200
    key = f"{unit_id}/thumbs/{media_id}-480.jpg"
    with factory() as s:
        deleted = sweep_orphans(s, store, now=datetime.now(UTC) + timedelta(days=30))
    assert key not in deleted
    assert store.get(key)  # still there


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
def test_a_corrupt_or_oversized_original_gives_no_thumbnail(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit_id = add_unit(factory, "M-BAD")
    corrupt = add_media(factory, store, unit_id, data=b"\xff\xd8\xff not really a jpeg")
    big = add_media(factory, store, unit_id, phase="after")  # 1600 x 1200 = 1.92 MP
    login_as("pm")
    assert client.get(f"/units/{unit_id}/media/{corrupt}/thumb").status_code == 404
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1_000_000)
    assert client.get(f"/units/{unit_id}/media/{big}/thumb").status_code == 404


def test_anonymous_gets_the_login_redirect(
    client: TestClient, factory: sessionmaker[Session], store: MediaStore
) -> None:
    unit_id = add_unit(factory, "M-ANON")
    media_id = add_media(factory, store, unit_id)
    resp = client.get(f"/units/{unit_id}/media/{media_id}")
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login?next=")


# --- the evidence page ------------------------------------------------------------------------


def test_view_page_shows_the_photo_with_a_back_button(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "V-1")
    m = add_media(factory, store, u, room="Bath 1")
    login_as("pm")
    resp = client.get(f"/units/{u}/media/{m}/view?back=issues")
    assert resp.status_code == 200
    html = resp.text
    assert f'<img src="/units/{u}/media/{m}"' in html
    assert f'href="/units/{u}/issues">Back to issues</a>' in html
    assert "Evidence" in html and "Bath 1" in html and "Before" in html
    assert f'href="/units/{u}/media/{m}">Open the original file</a>' in html
    assert "media.css" in html


def test_view_page_says_when_there_is_no_room(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "V-ROOM")
    m = add_media(factory, store, u, room=None)
    login_as("pm")
    assert "No room" in client.get(f"/units/{u}/media/{m}/view").text


def test_view_page_starts_a_video_at_the_cited_second(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "V-VID")
    m = add_media(factory, store, u, kind="video")
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?back=unit&t=12.5").text
    assert f'src="/units/{u}/media/{m}#t=12.5"' in html
    assert '<video controls preload="metadata"' in html
    assert f'src="/units/{u}/media/{m}"' in client.get(f"/units/{u}/media/{m}/view").text


@pytest.mark.parametrize(
    ("back", "href", "text"),
    [
        ("unit", "/units/{u}", "Back to the unit"),
        ("qa", "/units/{u}/qa", "Back to QA review"),
        ("leasing", "/leasing", "Back to leasing"),
    ],
)
def test_view_page_back_targets(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    back: str,
    href: str,
    text: str,
) -> None:
    u = add_unit(factory, "V-BACK")
    m = add_media(factory, store, u)
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?back={back}").text
    assert f'href="{href.format(u=u)}">{text}</a>' in html


@pytest.mark.parametrize(
    "back",
    [
        "//evil.example.com",
        "https://evil.example.com",
        "javascript:alert(1)",
        "nope",
        "",
        "x" * 600,
    ],
)
def test_unknown_back_falls_back_to_the_unit(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    back: str,
) -> None:
    u = add_unit(factory, "V-EVIL")
    m = add_media(factory, store, u)
    login_as("pm")
    resp = client.get(f"/units/{u}/media/{m}/view", params={"back": back})
    assert resp.status_code == 200
    assert f'href="/units/{u}">Back to the unit</a>' in resp.text
    assert "evil" not in resp.text and "alert(1)" not in resp.text


@pytest.mark.parametrize("t", ["-1", "86401", "abc", "nan", "inf"])
def test_bad_timestamp_is_422(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    t: str,
) -> None:
    u = add_unit(factory, "V-T")
    m = add_media(factory, store, u, kind="video")
    login_as("pm")
    assert client.get(f"/units/{u}/media/{m}/view", params={"t": t}).status_code == 422


def test_view_of_another_units_media_is_404(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "V-MINE")
    other = add_unit(factory, "V-THEIRS")
    m = add_media(factory, store, u)
    login_as("pm")
    assert client.get(f"/units/{other}/media/{m}/view").status_code == 404


def test_leasing_sees_only_finished_photos_of_a_ready_unit(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    ready = add_unit(factory, "V-READY", stage="ready_to_lease")
    after = add_media(factory, store, ready, phase="after")
    before = add_media(factory, store, ready, phase="before")
    other = add_unit(factory, "V-DRAFT")
    draft_after = add_media(factory, store, other, phase="after")
    login_as("leasing")
    ok = client.get(f"/units/{ready}/media/{after}/view?back=unit")
    assert ok.status_code == 200
    # A leasing user can't open the unit page, so the way back is always the leasing view.
    assert 'href="/leasing">Back to leasing</a>' in ok.text
    assert client.get(f"/units/{ready}/media/{before}/view").status_code == 404
    assert client.get(f"/units/{other}/media/{draft_after}/view").status_code == 404


def test_evidence_links_open_the_view_page(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "V-LINK", stage="assessed")
    photo = add_media(factory, store, u)
    video = add_media(factory, store, u, kind="video")
    add_issue(factory, u, description="Crack", evidence=(photo, None))
    add_issue(factory, u, description="Drip", evidence=(video, "4.5"))
    login_as("pm")
    issues = client.get(f"/units/{u}/issues").text
    assert f'href="/units/{u}/media/{photo}/view?back=issues"' in issues
    assert f"/units/{u}/media/{video}/view?back=issues&amp;t=4.5" in issues
    unit_page = client.get(f"/units/{u}").text
    assert f'href="/units/{u}/media/{photo}/view?back=unit"' in unit_page  # gallery and table
    assert f"/units/{u}/media/{video}/view?back=unit&amp;t=4.5" in unit_page
    assert f'href="/units/{u}/media/{video}/view?back=unit"' in unit_page  # the video tile


# --- the issue's box on the evidence page -----------------------------------------------------


def _boxed(
    factory: sessionmaker[Session],
    unit_id: str,
    media_id: str,
    *,
    ts: str | None = None,
    box: tuple[float, float, float, float] | None = (0.25, 0.25, 0.5, 0.5),
) -> str:
    """An issue with one evidence row on ``media_id``, boxed unless ``box`` is None."""
    issue_id = add_issue(factory, unit_id, description="Boxed issue", evidence=(media_id, ts))
    with factory() as s:
        ev = s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id == issue_id)).one()
        if box is not None:
            ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2 = box
        s.commit()
        return ev.id


LAYER = '<svg class="box-layer"'


def test_evidence_page_draws_the_ev_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "B-VIEW", stage="assessed")
    m = add_media(factory, store, u)
    ev = _boxed(factory, u, m)
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?back=issues&ev={ev}").text
    assert html.count(LAYER) == 1
    assert html.count('x="250" y="250" width="250" height="250"') == 2  # dark edge, then yellow
    assert 'viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true"' in html
    assert f'<img src="/units/{u}/media/{m}"' in html
    assert LAYER not in client.get(f"/units/{u}/media/{m}/view?back=issues").text


@pytest.mark.parametrize("which", ["other-unit", "other-media", "no-box", "nope", "x" * 64, ""])
def test_evidence_page_ignores_a_foreign_ev(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    which: str,
) -> None:
    u = add_unit(factory, "B-MINE", stage="assessed")
    m = add_media(factory, store, u)
    second = add_media(factory, store, u)
    theirs = add_unit(factory, "B-THEIRS", stage="assessed")
    their_media = add_media(factory, store, theirs)
    ev = {
        "other-unit": _boxed(factory, theirs, their_media),
        "other-media": _boxed(factory, u, second),
        "no-box": _boxed(factory, u, m, box=None),
    }.get(which, which)
    login_as("pm")
    resp = client.get(f"/units/{u}/media/{m}/view", params={"ev": ev})
    assert resp.status_code == 200
    assert LAYER not in resp.text and "<rect" not in resp.text


def test_evidence_page_refuses_another_units_evidence_on_this_media(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    """A row naming this media but belonging to another unit's issue draws nothing."""
    u = add_unit(factory, "B-CROSS", stage="assessed")
    m = add_media(factory, store, u)
    theirs = add_unit(factory, "B-CROSS-2", stage="assessed")
    ev = _boxed(factory, theirs, m)
    login_as("pm")
    assert LAYER not in client.get(f"/units/{u}/media/{m}/view?ev={ev}").text


def test_evidence_page_ev_too_long(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "B-LONG")
    m = add_media(factory, store, u)
    login_as("pm")
    assert client.get(f"/units/{u}/media/{m}/view", params={"ev": "x" * 500}).status_code == 422


def test_leasing_never_sees_an_issue_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "B-LEASE", stage="ready_to_lease")
    m = add_media(factory, store, u, phase="after")
    ev = _boxed(factory, u, m)
    login_as("leasing")
    resp = client.get(f"/units/{u}/media/{m}/view?ev={ev}")
    assert resp.status_code == 200
    assert LAYER not in resp.text


def test_video_evidence_shows_the_frame_with_box(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "B-VID", stage="assessed")
    m = add_media(factory, store, u, kind="video")
    add_frame(factory, store, m, u, "2.5")
    frame = add_frame(factory, store, m, u, "4.5")
    ev = _boxed(factory, u, m, ts="4.5")
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?back=issues&t=4.5&ev={ev}").text
    assert f'<img src="/units/{u}/media/{m}/frames/{frame}"' in html
    assert LAYER in html and "<video" not in html
    play = f"/units/{u}/media/{m}/view?back=issues&amp;t=4.5"
    assert f'href="{play}">Play from here</a>' in html
    # The link goes to the video itself, at that second.
    followed = client.get(play.replace("&amp;", "&")).text
    assert f'src="/units/{u}/media/{m}#t=4.5"' in followed and "<video" in followed


def test_video_evidence_without_its_frame_shows_the_video(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "B-NOFRAME", stage="assessed")
    m = add_media(factory, store, u, kind="video")
    ev = _boxed(factory, u, m, ts="4.5")
    login_as("pm")
    html = client.get(f"/units/{u}/media/{m}/view?t=4.5&ev={ev}").text
    assert "<video" in html and LAYER not in html


@pytest.mark.parametrize("roles", [("leasing",), ("pm", "leasing")])
def test_leasing_sees_after_photos_of_a_ready_unit_only(
    client: TestClient,
    make_user: Callable[..., User],
    factory: sessionmaker[Session],
    store: MediaStore,
    roles: tuple[str, ...],
) -> None:
    """A PM who is not this unit's PM gets no more of it than leasing does."""
    ready = add_unit(factory, "LS-READY", stage="ready_to_lease")
    after = add_media(factory, store, ready, phase="after")
    before = add_media(factory, store, ready, phase="before")
    assert login(client, make_user(*roles).email) == 303
    assert client.get(f"/units/{ready}/media/{after}").status_code == 200
    assert client.get(f"/units/{ready}/media/{before}").status_code == 404


@pytest.mark.parametrize("role", ["pm", "admin"])
def test_unit_page_links_open_with_the_issue_boxes(
    client: TestClient,
    login_as: LoginAs,
    factory: sessionmaker[Session],
    store: MediaStore,
    role: str,
) -> None:
    u = add_unit(factory, "B-UNIT", stage="assessed")
    m = add_media(factory, store, u)
    ev = _boxed(factory, u, m)
    _boxed(factory, u, m, box=(0.6, 0.6, 0.9, 0.9))
    removed = _boxed(factory, u, m, box=(0.1, 0.1, 0.2, 0.2))
    with factory() as s:
        row = s.get(IssueEvidence, removed)
        assert row is not None
        issue = s.get(Issue, row.issue_id)
        assert issue is not None
        issue.removed = True
        s.commit()
    login_as(role)

    page = client.get(f"/units/{u}").text

    # an issue's own evidence link draws that issue's box; the gallery draws every box
    assert f'href="/units/{u}/media/{m}/view?back=unit&amp;ev={ev}"' in page
    assert f'href="/units/{u}/media/{m}/view?back=unit&amp;ev=all"' in page
    assert client.get(f"/units/{u}/media/{m}/view?back=unit&ev={ev}").text.count(LAYER) == 1
    every = client.get(f"/units/{u}/media/{m}/view?back=unit&ev=all").text
    assert every.count(LAYER) == 2  # not the removed issue's
    assert 'x="600" y="600"' in every and 'x="100" y="100"' not in every
    assert "with 2 issues marked" in every


def test_leasing_never_sees_the_boxes_even_asking_for_all(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], store: MediaStore
) -> None:
    u = add_unit(factory, "B-LEASE", stage="ready_to_lease")
    m = add_media(factory, store, u, phase="after")
    _boxed(factory, u, m)
    login_as("leasing")

    resp = client.get(f"/units/{u}/media/{m}/view?ev=all")

    assert resp.status_code == 200 and LAYER not in resp.text
