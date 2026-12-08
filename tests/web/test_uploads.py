"""Uploads (Task 9, Review Focus 1): a phone on a flaky connection sends 40 photos and 3 videos.

Expected: a failed file retries alone and is never stored twice, a big video never sits in
memory whole, and an over-limit file is refused before it is fully read.
"""

import re
import tracemalloc
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from assign_support import seated
from conftest import LoginAs, csrf
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from upload_helpers import (
    CONTENT_TYPE,
    MB,
    MOV_HEAD,
    asgi_post,
    body,
    field,
    file_part,
    file_part_head,
    jpeg,
    post_upload,
    stream_file_body,
    upload_body,
)

from reno_agents.db.models import Media, Unit
from reno_agents.media import intake
from reno_agents.media.video import VideoInfo
from reno_agents.web.routes import uploads


@pytest.fixture
def login_as(login_as: LoginAs, factory: sessionmaker[Session]) -> LoginAs:
    """Whoever signs in here is on the units that exist at that moment."""
    return seated(login_as, factory)


@pytest.fixture
def unit_id(factory: sessionmaker[Session]) -> str:
    with factory() as s:
        unit = Unit(code="U-UP-1", label="Upload unit")
        s.add(unit)
        s.commit()
        return unit.id


def _count(factory: sessionmaker[Session]) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(Media)) or 0


def _limits(app: FastAPI, **update: int) -> None:
    app.state.settings = app.state.settings.model_copy(update=update)


def _fake_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    def strip(src: Path, dst: Path) -> None:
        with src.open("rb") as fin, dst.open("wb") as fout:
            while chunk := fin.read(MB):
                fout.write(chunk)

    monkeypatch.setattr(intake, "strip_video_metadata", strip)
    monkeypatch.setattr(
        intake, "probe", lambda p: VideoInfo(duration_s=Decimal("3"), width=160, height=120)
    )


# --- the page ---------------------------------------------------------------------------------


def test_upload_page_lists_units_and_loads_its_own_script(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("field_inspector")
    page = client.get("/upload")
    assert page.status_code == 200
    assert "U-UP-1" in page.text
    chosen = client.get(f"/upload?unit_id={unit_id}")
    assert chosen.status_code == 200
    html = chosen.text
    assert f'action="/units/{unit_id}/media?csrf_token=' in html  # the no-JS form
    assert "upload.js" in html and "uploads.css" in html
    assert 'name="file"' in html and "multiple" in html
    assert re.search(r"<script(?![^>]*\bsrc=)", html) is None


def test_room_select_starts_on_an_optional_placeholder(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("pm")
    html = client.get(f"/upload?unit_id={unit_id}").text
    select = html.split('id="room"', 1)[1].split("</select>", 1)[0]
    assert '<option value="">Choose a room (optional)</option>' in select
    assert " selected" not in select
    assert "Leave the room blank and the assessor works it out." in html
    assert "If one went up without a room, send it again with the room picked." in html


def _tag(html: str, element_id: str) -> str:
    found = re.search(rf'<[a-z]+\b[^>]*\bid="{element_id}"[^>]*>', html)
    assert found, f"no element with id {element_id}"
    return found.group(0)


def _is_hidden(tag: str) -> bool:
    return re.search(r"\shidden(?=[\s>])", tag) is not None


def test_assess_the_unit_is_offered_once_there_is_a_before_file(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("field_inspector")
    url = f"/upload?unit_id={unit_id}"
    empty = client.get(url).text
    assert _is_hidden(_tag(empty, "assess-send"))
    # Without JavaScript the Upload button must always be there; the script hides it.
    assert not _is_hidden(_tag(empty, "upload-send"))

    post_upload(client, unit_id, [("after.jpg", jpeg(1))], csrf=csrf(client), phase="after")
    assert _is_hidden(_tag(client.get(url).text, "assess-send"))

    post_upload(client, unit_id, [("a.jpg", jpeg(2))], csrf=csrf(client))
    ready = client.get(url).text
    button = _tag(ready, "assess-send")
    assert not _is_hidden(button) and 'form="assess-form"' in button
    assert ">Assess the unit<" in ready
    assert f'action="/units/{unit_id}/assess"' in _tag(ready, "assess-form")
    assert 'name="then" value="issues"' in ready


def test_assess_the_unit_is_not_offered_once_a_run_is_no_longer_allowed(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("field_inspector")
    post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=csrf(client))
    with factory() as s:
        unit = s.get(Unit, unit_id)
        assert unit is not None
        unit.stage = "approved"
        s.commit()
    html = client.get(f"/upload?unit_id={unit_id}").text
    assert "assess-send" not in html and "assess-form" not in html


def test_the_no_js_result_page_offers_assess_the_unit(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("field_inspector")
    nothing = post_upload(client, unit_id, [("notes.txt", b"hello")], csrf=csrf(client), htmx=False)
    assert "Assess the unit" not in nothing.text
    stored = post_upload(client, unit_id, [("a.jpg", jpeg(1))], csrf=csrf(client), htmx=False)
    assert f'action="/units/{unit_id}/assess"' in stored.text
    assert 'name="then" value="issues"' in stored.text and "Assess the unit" in stored.text


def test_upload_page_with_an_unknown_unit_is_404(client: TestClient, login_as: LoginAs) -> None:
    login_as("pm")
    assert client.get("/upload?unit_id=nope").status_code == 404


# --- storing ----------------------------------------------------------------------------------


def test_upload_stores_a_photo_and_answers_with_a_row(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    user = login_as("field_inspector")
    resp = post_upload(client, unit_id, [("kitchen.jpg", jpeg(1))], csrf=csrf(client))
    assert resp.status_code == 200
    assert 'data-state="stored"' in resp.text and "kitchen.jpg" in resp.text
    with factory() as s:
        media = s.scalars(select(Media)).one()
        assert (media.unit_id, media.phase, media.room, media.kind) == (
            unit_id, "before", "Kitchen", "photo",
        )  # fmt: skip
        assert media.uploaded_by == user.id


def test_upload_batch_one_bad_file_others_stored(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    files = [("a.jpg", jpeg(1)), ("notes.txt", b"just some text, not media"), ("b.jpg", jpeg(2))]
    resp = post_upload(client, unit_id, files, csrf=csrf(client))
    assert resp.status_code == 200
    assert resp.text.count('data-state="stored"') == 2
    assert resp.text.count('data-state="rejected"') == 1
    assert "unsupported file type" in resp.text
    assert _count(factory) == 2


def test_retry_same_file_is_duplicate_not_new(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    token = csrf(client)
    first = post_upload(client, unit_id, [("a.jpg", jpeg(3))], csrf=token)
    again = post_upload(client, unit_id, [("a.jpg", jpeg(3))], csrf=token)
    assert first.status_code == again.status_code == 200
    assert 'data-state="stored"' in first.text
    assert 'data-state="duplicate"' in again.text and "already" in again.text.lower()
    assert _count(factory) == 1


def test_same_photo_in_another_phase_is_its_own_row(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    token = csrf(client)
    post_upload(client, unit_id, [("a.jpg", jpeg(4))], csrf=token, phase="before")
    again = post_upload(client, unit_id, [("a.jpg", jpeg(4))], csrf=token, phase="after")
    assert 'data-state="stored"' in again.text
    assert _count(factory) == 2


def test_each_file_takes_its_own_room(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    data = body(
        field("phase", "before"),
        field("room", "Kitchen"), file_part("a.jpg", jpeg(5)),
        field("room", "Bath 1"), file_part("b.jpg", jpeg(6)),
        file_part("c.jpg", jpeg(7)),  # no new room field: the last one still applies
    )  # fmt: skip
    resp = client.post(
        f"/units/{unit_id}/media",
        content=data,
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf(client)},
    )
    assert resp.status_code == 200  # a full page without HX-Request
    with factory() as s:
        rooms = sorted(m.room or "" for m in s.scalars(select(Media)))
    assert rooms == ["Bath 1", "Bath 1", "Kitchen"]


def test_filename_with_path_and_control_chars_never_used(
    client: TestClient,
    login_as: LoginAs,
    unit_id: str,
    factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    login_as("pm")
    evil = "..\\..\\x/../../etc/passwd\x07\u202e\x00<b>.jpg"
    resp = post_upload(client, unit_id, [(evil, jpeg(8))], csrf=csrf(client))
    assert resp.status_code == 200
    assert "<b>" not in resp.text and "\x07" not in resp.text and "\u202e" not in resp.text
    assert "passwd" in resp.text and "&lt;b&gt;" in resp.text  # plain text, path cut off
    assert "../" not in resp.text
    with factory() as s:
        key = s.scalars(select(Media)).one().storage_key
    assert re.fullmatch(rf"{unit_id}/[0-9a-f-]{{36}}\.jpg", key)
    stored = [p.name for p in (tmp_path / "media").rglob("*") if p.is_file()]
    assert all("passwd" not in n for n in stored)


def test_a_raw_line_break_in_a_file_name_injects_nothing(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    """Browsers encode CR/LF in a name; a hand-made request that doesn't injects nothing."""
    login_as("pm")
    resp = post_upload(
        client,
        unit_id,
        [("a.jpg\r\nContent-Type: text/html\r\nX: <b>", jpeg(8))],
        csrf=csrf(client),
    )
    assert resp.status_code in (200, 422)  # never a 500
    assert "<b>" not in resp.text and "text/html" not in resp.text


def test_unreadable_photo_is_rejected_with_a_reason(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    resp = post_upload(
        client, unit_id, [("bad.jpg", b"\xff\xd8\xff" + b"garbage" * 20)], csrf=csrf(client)
    )
    assert resp.status_code == 422
    assert 'data-state="rejected"' in resp.text and "corrupt" in resp.text
    assert _count(factory) == 0


def test_hostile_text_is_escaped_in_rows(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("pm")
    resp = post_upload(client, unit_id, [("<img src=x onerror=1>.txt", b"text")], csrf=csrf(client))
    assert "<img src=x" not in resp.text
    assert "&lt;img" in resp.text


# --- limits -----------------------------------------------------------------------------------


def test_upload_streams_and_refuses_oversize_before_full_read(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    unit_id: str,
    factory: sessionmaker[Session],
) -> None:
    """A 40 MB "photo" against a 1 MB limit: the endpoint stops reading near the limit."""
    _limits(app, max_photo_mb=1, max_video_mb=2)
    login_as("pm")
    chunks = stream_file_body(jpeg(9)[:12], 40 * MB, filename="huge.jpg")
    res = asgi_post(app, client, f"/units/{unit_id}/media", chunks, csrf=csrf(client))
    assert res.status == 413
    assert "too large" in res.text and "limit 1 MB" in res.text
    assert res.pulled <= 1 * MB + 1 * MB, f"read {res.pulled / MB:.1f} MB of 40 MB"
    assert _count(factory) == 0


def test_over_video_limit_stops_near_the_limit_too(
    app: FastAPI, client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    _limits(app, max_photo_mb=1, max_video_mb=2)
    login_as("pm")
    chunks = stream_file_body(MOV_HEAD, 30 * MB, filename="walk.mov")
    res = asgi_post(app, client, f"/units/{unit_id}/media", chunks, csrf=csrf(client))
    assert res.status == 413 and "limit 2 MB" in res.text
    assert res.pulled <= 2 * MB + 1 * MB  # the per-file limit fires before any body cap


def test_the_routers_body_cap_matches_the_video_limit(app: FastAPI) -> None:
    settings = app.state.settings
    assert settings.max_video_mb * MB < uploads.BODY_CAP  # room for one max video and its fields
    assert (settings.max_video_mb + 2) * MB >= uploads.BODY_CAP  # but not a free-for-all
    assert uploads.router.max_body_size == uploads.BODY_CAP


def test_a_big_video_never_sits_in_memory_whole(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    unit_id: str,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ffmpeg(monkeypatch)
    login_as("pm")
    token = csrf(client)
    whole = pytest.fail  # ingest_file (bytes) must not be the route for a video
    monkeypatch.setattr(intake, "ingest_file", lambda *a, **k: whole("held in memory"))
    size = 40 * MB
    tracemalloc.start()
    try:
        res = asgi_post(
            app, client, f"/units/{unit_id}/media",
            stream_file_body(MOV_HEAD, size, filename="walk.mov"), csrf=token,
        )  # fmt: skip
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert res.status == 200, res.text[:300]
    assert 'data-state="stored"' in res.text
    assert peak < size // 4, f"peak {peak / MB:.1f} MB for a {size // MB} MB video"
    with factory() as s:
        media = s.scalars(select(Media)).one()
        assert media.kind == "video" and media.bytes == size


def test_over_item_limit_refused_before_reading(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    unit_id: str,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _limits(app, max_items_per_upload=3)
    login_as("pm")
    monkeypatch.setattr(uploads, "ingest_path", lambda *a, **k: pytest.fail("read a file"))
    files = [(f"p{i}.jpg", jpeg(10 + i)) for i in range(4)]
    resp = post_upload(client, unit_id, files, csrf=csrf(client))
    assert resp.status_code == 422
    assert "at most 3" in resp.text
    assert _count(factory) == 0


def test_one_file_over_the_limit_then_the_rest_are_reported_not_read(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    unit_id: str,
    factory: sessionmaker[Session],
) -> None:
    _limits(app, max_photo_mb=1)
    login_as("pm")
    big = b"\xff\xd8\xff" + b"\x00" * (2 * MB)
    data = body(
        field("phase", "before"), file_part("ok.jpg", jpeg(20)),
        file_part("big.jpg", big), file_part("after.jpg", jpeg(21)),
    )  # fmt: skip
    resp = client.post(
        f"/units/{unit_id}/media",
        content=data,
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf(client), "HX-Request": "true"},
    )
    assert resp.status_code == 200
    assert resp.text.count('data-state="stored"') == 1
    assert "too large" in resp.text
    assert "not read" in resp.text  # the file after the oversize one: send it again
    assert _count(factory) == 1


# --- a flaky connection -----------------------------------------------------------------------


def test_a_dropped_upload_leaves_nothing_and_a_retry_stores_it_once(
    app: FastAPI,
    client: TestClient,
    login_as: LoginAs,
    unit_id: str,
    factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "tmp"
    work.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(work))
    login_as("field_inspector")
    token = csrf(client)
    photo = jpeg(30, (640, 480))
    ok1 = post_upload(client, unit_id, [("1.jpg", jpeg(31))], csrf=token)
    # The second photo's connection drops halfway through its body.
    cut = body(field("phase", "before"), file_part_head("2.jpg"))
    dropped = asgi_post(
        app, client, f"/units/{unit_id}/media", [cut, photo[: len(photo) // 2], None], csrf=token
    )
    assert dropped.status != 200
    assert _count(factory) == 1  # nothing of the dropped file
    assert list(work.iterdir()) == []  # its temp file is gone
    retry = post_upload(client, unit_id, [("2.jpg", photo)], csrf=token)
    retry_again = post_upload(client, unit_id, [("2.jpg", photo)], csrf=token)
    assert ok1.status_code == retry.status_code == 200
    assert 'data-state="stored"' in retry.text
    assert 'data-state="duplicate"' in retry_again.text
    assert _count(factory) == 2  # the first photo was never re-sent or duplicated


def test_forty_photos_one_request_each(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("field_inspector")
    token = csrf(client)
    for i in range(40):
        resp = post_upload(client, unit_id, [(f"{i}.jpg", jpeg(40 + i))], csrf=token)
        assert resp.status_code == 200
    assert _count(factory) == 40


# --- who and what ------------------------------------------------------------------------------


def test_upload_needs_a_csrf_token_header_or_query(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    data = upload_body([("a.jpg", jpeg(50))])
    headers = {"Content-Type": CONTENT_TYPE}
    url = f"/units/{unit_id}/media"
    assert client.post(url, content=data, headers=headers).status_code == 403
    bad = client.post(url + "?csrf_token=nope", content=data, headers=headers)
    assert bad.status_code == 403
    good = client.post(url + f"?csrf_token={csrf(client)}", content=data, headers=headers)
    assert good.status_code == 200  # the no-JS form
    assert _count(factory) == 1


def test_forbidden_role_is_refused_before_the_body_is_read(
    app: FastAPI, client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("asset_manager")
    res = asgi_post(
        app, client, f"/units/{unit_id}/media",
        stream_file_body(jpeg(51)[:12], 30 * MB), csrf=csrf(client),
    )  # fmt: skip
    assert res.status == 403
    assert res.pulled < 1 * MB


def test_unknown_unit_is_404_before_the_body_is_read(
    app: FastAPI, client: TestClient, login_as: LoginAs
) -> None:
    login_as("pm")
    res = asgi_post(
        app, client, "/units/not-a-unit/media",
        stream_file_body(jpeg(52)[:12], 30 * MB), csrf=csrf(client),
    )  # fmt: skip
    assert res.status == 404
    assert res.pulled < 1 * MB


def test_a_phase_is_required_and_checked(
    client: TestClient, login_as: LoginAs, unit_id: str, factory: sessionmaker[Session]
) -> None:
    login_as("pm")
    token = csrf(client)
    headers = {"Content-Type": CONTENT_TYPE, "X-CSRF-Token": token, "HX-Request": "true"}
    url = f"/units/{unit_id}/media"
    none = client.post(url, content=body(file_part("a.jpg", jpeg(53))), headers=headers)
    assert none.status_code == 422 and "phase" in none.text
    wrong = client.post(
        url, content=body(field("phase", "later"), file_part("a.jpg", jpeg(53))), headers=headers
    )
    assert wrong.status_code == 422
    assert _count(factory) == 0


def test_not_a_multipart_body_is_415(client: TestClient, login_as: LoginAs, unit_id: str) -> None:
    login_as("pm")
    resp = client.post(
        f"/units/{unit_id}/media", data={"phase": "before"}, headers={"X-CSRF-Token": csrf(client)}
    )
    assert resp.status_code == 415


def test_no_file_in_the_body_is_422(client: TestClient, login_as: LoginAs, unit_id: str) -> None:
    login_as("pm")
    resp = client.post(
        f"/units/{unit_id}/media",
        content=body(field("phase", "before")),
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf(client)},
    )
    assert resp.status_code == 422


def test_a_huge_text_field_is_refused(client: TestClient, login_as: LoginAs, unit_id: str) -> None:
    login_as("pm")
    resp = client.post(
        f"/units/{unit_id}/media",
        content=body(field("room", "x" * 5000), file_part("a.jpg", jpeg(54))),
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf(client)},
    )
    assert resp.status_code == 422


def test_boundary_in_the_content_type_is_required(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("pm")
    resp = client.post(
        f"/units/{unit_id}/media",
        content=b"--x--",
        headers={"Content-Type": "multipart/form-data", "X-CSRF-Token": csrf(client)},
    )
    assert resp.status_code in (415, 422)


def test_model_is_never_called_by_an_upload(
    client: TestClient, login_as: LoginAs, unit_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("an upload called a model")

    monkeypatch.setattr("reno_agents.agents.runtime.build_model", boom)
    login_as("pm")
    resp = post_upload(client, unit_id, [("a.jpg", jpeg(55))], csrf=csrf(client))
    assert resp.status_code == 200


def test_no_db_connection_is_held_while_the_body_streams(
    app: FastAPI,
    client: TestClient,
    engine: object,
    login_as: LoginAs,
    unit_id: str,
) -> None:
    """A slow phone must not pin a pooled connection (15 slow uploads would freeze the app)."""
    from sqlalchemy import event

    login_as("pm")
    token = csrf(client)
    out = {"n": 0}
    seen: list[int] = []
    event.listen(engine, "checkout", lambda *a: out.__setitem__("n", out["n"] + 1))  # type: ignore[arg-type]
    event.listen(engine, "checkin", lambda *a: out.__setitem__("n", out["n"] - 1))  # type: ignore[arg-type]

    def chunks() -> Iterator[bytes]:
        for chunk in stream_file_body(jpeg(60)[:12], 3 * MB, filename="slow.jpg"):
            seen.append(out["n"])  # connections checked out while the app waits for more body
            yield chunk

    res = asgi_post(app, client, f"/units/{unit_id}/media", chunks(), csrf=token)
    assert res.status in (200, 422)
    assert len(seen) > 3
    assert max(seen[2:]) == 0, seen


def test_an_unknown_file_over_the_photo_limit_keeps_the_unsupported_reason(
    app: FastAPI, client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    _limits(app, max_photo_mb=1)
    login_as("pm")
    res = asgi_post(
        app, client, f"/units/{unit_id}/media",
        stream_file_body(b"MZ not media", 5 * MB, filename="clip.avi"), csrf=csrf(client),
    )  # fmt: skip
    assert "unsupported file type" in res.text and res.pulled <= 2 * MB


def test_a_part_with_endless_headers_is_refused(
    app: FastAPI, client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("pm")
    junk = f"--{CONTENT_TYPE.split('=')[1]}\r\nX-Junk: ".encode() + b"a" * (64 * 1024)
    res = asgi_post(app, client, f"/units/{unit_id}/media", [junk, junk], csrf=csrf(client))
    assert res.status == 422


# --- the stage gate (M3) and the per-unit limit (H2) ---------------------------------------------


@pytest.mark.parametrize("phase", ["before", "progress", "after"])
def test_nothing_can_be_added_once_qa_has_passed(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], phase: str
) -> None:
    with factory() as s:
        unit = Unit(code="U-UP-LEASE", label="Ready", stage="ready_to_lease")
        s.add(unit)
        s.commit()
        ready = unit.id
    login_as("field_inspector")
    resp = post_upload(client, ready, [("late.jpg", jpeg(3))], csrf=csrf(client), phase=phase)
    assert resp.status_code == 409
    assert "QA has already passed" in resp.text
    assert _count(factory) == 0
    page = client.get(f"/upload?unit_id={ready}")
    assert page.status_code == 200
    assert "QA has already passed" in page.text and 'id="upload-form"' not in page.text
    assert "upload.js" not in page.text


@pytest.mark.parametrize("stage", ["in_progress", "complete", "qa_review"])
def test_media_is_still_accepted_while_qa_may_ask_for_more_evidence(
    client: TestClient, login_as: LoginAs, factory: sessionmaker[Session], stage: str
) -> None:
    with factory() as s:
        unit = Unit(code="U-UP-OPEN", label="Open", stage=stage)
        s.add(unit)
        s.commit()
        open_id = unit.id
    login_as("pm")
    resp = post_upload(client, open_id, [("after.jpg", jpeg(4))], csrf=csrf(client), phase="after")
    assert resp.status_code == 200 and _count(factory) == 1


def test_a_unit_phase_stops_taking_new_files_at_the_limit(
    client: TestClient, app: FastAPI, login_as: LoginAs, unit_id: str,
    factory: sessionmaker[Session],
) -> None:  # fmt: skip
    _limits(app, max_media_per_unit_phase=2)
    login_as("field_inspector")
    resp = post_upload(
        client, unit_id, [(f"p{i}.jpg", jpeg(10 + i)) for i in range(3)], csrf=csrf(client)
    )
    assert resp.status_code == 200  # two stored, one refused: the batch continues
    assert resp.text.count('data-state="stored"') == 2
    assert "the most it can hold" in resp.text
    assert _count(factory) == 2
    again = post_upload(client, unit_id, [("p0.jpg", jpeg(10))], csrf=csrf(client))
    assert 'data-state="duplicate"' in again.text  # a retry of a stored file is not "new"
    after = post_upload(client, unit_id, [("a.jpg", jpeg(99))], csrf=csrf(client), phase="after")
    assert 'data-state="stored"' in after.text  # the limit counts each phase on its own


def test_unit_picker_offers_new_unit_to_a_pm(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("pm")
    assert 'href="/units/new"' in client.get("/upload").text


def test_unit_picker_hides_new_unit_from_a_field_inspector(
    client: TestClient, login_as: LoginAs, unit_id: str
) -> None:
    login_as("field_inspector")
    assert 'href="/units/new"' not in client.get("/upload").text
