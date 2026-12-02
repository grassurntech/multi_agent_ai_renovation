"""P3QA-AINJ adversarial tests: upload abuse and media serving (Phase 3 Tasks 4, 8, 9).

Hostile media is generated in the test (no committed binaries). Every test talks to the app
through ``TestClient`` (or a raw ASGI call that streams) on an in-memory database. Video intake
needs ffmpeg, which is not installed here, so the video attacks are limited to sniffing and
serving (see the report).
"""

import io
import struct
import tempfile
import time
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from p3qa_ainj_support import (  # noqa: F401  (fixtures are used by name)
    CANARY,
    XSS,
    _fast_hashing,
    _fresh_reference_cache,
    app,
    assert_no_raw_markup,
    client,
    csrf_of,
    factory,
    login_as,
    make_user,
    store,
    unit_id,
    web_settings,
)
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from upload_helpers import (  # tests/web, put on sys.path by the support module
    BOUNDARY,
    CONTENT_TYPE,
    MB,
    asgi_post,
    body,
    field,
    file_part,
    jpeg,
    post_upload,
)

from reno_agents.db.models import Media, Unit
from reno_agents.media.store import LocalMediaStore

LoginAs = Callable[..., object]


def _count(factory: sessionmaker[Session]) -> int:  # noqa: F811
    with factory() as s:
        return s.scalar(select(func.count()).select_from(Media)) or 0


def _media_rows(factory: sessionmaker[Session]) -> list[Media]:  # noqa: F811
    with factory() as s:
        return list(s.scalars(select(Media).order_by(Media.created_at)))


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _png_header_only(width: int, height: int) -> bytes:
    """A PNG that claims ``width`` x ``height`` but carries a few bytes of pixels."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" * 64)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _jpeg_claiming(width: int, height: int) -> bytes:
    """A real small JPEG whose SOF0 frame header is rewritten to claim a huge size."""
    data = bytearray(jpeg(3, (16, 16)))
    i = data.find(b"\xff\xc0")
    assert i > 0
    struct.pack_into(">HH", data, i + 5, height, width)
    return bytes(data)


def _jpeg_with_comment(comment: bytes) -> bytes:
    """A JPEG whose COM segment carries ``comment`` (right after SOI)."""
    raw = jpeg(9, (32, 32))
    com = b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
    return raw[:2] + com + raw[2:]


def _zip_payload() -> bytes:
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("evil.html", f"<script>alert('{CANARY}')</script>")
    return buf.getvalue()


def _upload(
    client: TestClient,  # noqa: F811
    unit_id: str,  # noqa: F811
    files: list[tuple[str, bytes]],
    **kw: str,
) -> object:
    return post_upload(client, unit_id, files, csrf=csrf_of(client), **kw)


# --- polyglots and disguised files ------------------------------------------------------------


def test_jpeg_zip_polyglot_is_reencoded_and_the_zip_is_gone(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    store: LocalMediaStore,  # noqa: F811
) -> None:
    login_as("field_inspector")
    payload = _jpeg_with_comment(f"<html><script>{CANARY}</script>".encode()) + _zip_payload()
    resp = _upload(client, unit_id, [("holiday.jpg", payload)])
    assert resp.status_code == 200  # type: ignore[attr-defined]
    (row,) = _media_rows(factory)
    stored = store.get(row.storage_key)
    assert b"PK\x03\x04" not in stored
    assert CANARY.encode() not in stored
    assert b"<script" not in stored
    served = client.get(f"/units/{unit_id}/media/{row.id}")
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/jpeg"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert CANARY.encode() not in served.content


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("pic.jpg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'),
        ("pic.jpg", b"<!DOCTYPE html><html><script>alert(1)</script></html>"),
        ("pic.png", b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"),
        ("pic.jpg", b"PK\x03\x04" + b"\x00" * 64),
        ("pic.heic", b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64),  # HEIC brand, junk body
        ("pic.jpg", b"\xff\xd8\xff" + b"<html><script>alert(1)</script></html>" * 4),
    ],
)
def test_disguised_or_corrupt_files_are_refused_and_nothing_stored(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    name: str,
    payload: bytes,
) -> None:
    login_as("field_inspector")
    resp = _upload(client, unit_id, [(name, payload)])
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert _count(factory) == 0


def test_forged_part_content_type_does_not_decide_the_type(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("pm")
    part = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode() + b"<html><body onload=alert(1)>hi</body></html>\r\n"
    data = body(field("phase", "before"), field("room", "Kitchen"), part)
    resp = client.post(
        f"/units/{unit_id}/media",
        content=data,
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf_of(client)},
    )
    assert resp.status_code == 422
    assert _count(factory) == 0


def test_png_text_chunks_are_dropped_on_reencode(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    store: LocalMediaStore,  # noqa: F811
) -> None:
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", f"<script>{CANARY}</script>")
    info.add_itxt("XML:com.adobe.xmp", f"<x:xmpmeta>{CANARY} GPS 51.5,-0.12</x:xmpmeta>")
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), (1, 2, 3)).save(buf, format="PNG", pnginfo=info)
    login_as("field_inspector")
    assert _upload(client, unit_id, [("a.png", buf.getvalue())]).status_code == 200  # type: ignore[attr-defined]
    (row,) = _media_rows(factory)
    assert CANARY.encode() not in store.get(row.storage_key)


# --- decompression bombs and broken files -----------------------------------------------------


@pytest.mark.parametrize(
    "payload_fn",
    [
        lambda: _png_header_only(100_000, 100_000),  # 10 G pixels
        lambda: _png_header_only(9_000, 9_000),  # 81 M: in Pillow's warn-only zone
        lambda: _jpeg_claiming(60_000, 60_000),
    ],
    ids=["png-10Gpx", "png-81Mpx", "jpeg-3.6Gpx"],
)
def test_decompression_bombs_are_refused_fast(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    payload_fn: Callable[[], bytes],
) -> None:
    login_as("field_inspector")
    started = time.monotonic()
    resp = _upload(client, unit_id, [("bomb.png", payload_fn())])
    assert time.monotonic() - started < 5
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert "pixels" in resp.text or "unreadable" in resp.text  # type: ignore[attr-defined]
    assert _count(factory) == 0


@pytest.mark.parametrize(
    "payload",
    [b"", b"\xff\xd8", b"\x89PNG\r\n"],
    ids=["zero-byte", "jpeg-2-bytes", "png-short-magic"],
)
def test_empty_and_tiny_files_are_refused(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    payload: bytes,
) -> None:
    login_as("field_inspector")
    resp = _upload(client, unit_id, [("x.jpg", payload)])
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert _count(factory) == 0


def test_truncated_jpeg_is_refused(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("field_inspector")
    whole = jpeg(5, (400, 300))
    resp = _upload(client, unit_id, [("cut.jpg", whole[: len(whole) // 3])])
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert _count(factory) == 0


# --- names, rooms, phases and fields ----------------------------------------------------------


HOSTILE_NAMES = [
    "../../../../etc/passwd.jpg",
    "..\\..\\windows\\win.ini.jpg",
    "a\x00b.jpg",
    "evil\r\nX-Injected: 1.jpg",
    "\u202egpj.exe",  # right-to-left override
    "\u200b\u200d\ufeff.jpg",
    "x" * 5000 + ".jpg",
    "<img src=x onerror=alert(1)>.jpg",
]


@pytest.mark.parametrize("name", HOSTILE_NAMES, ids=range(len(HOSTILE_NAMES)))
def test_hostile_file_names_are_shown_cleaned_and_never_used(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    store: LocalMediaStore,  # noqa: F811
    name: str,
) -> None:
    login_as("field_inspector")
    part = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="'.encode()
        + name.replace('"', "%22").encode("utf-8", "surrogatepass")
        + b'"\r\nContent-Type: application/octet-stream\r\n\r\n'
        + jpeg(11)
        + b"\r\n"
    )
    data = body(field("phase", "before"), field("room", "Kitchen"), part)
    resp = client.post(
        f"/units/{unit_id}/media",
        content=data,
        headers={
            "Content-Type": CONTENT_TYPE,
            "X-CSRF-Token": csrf_of(client),
            "HX-Request": "true",
        },
    )
    assert resp.status_code in (200, 422)
    assert "x-injected" not in {k.lower() for k in resp.headers}
    assert "<img src=x onerror" not in resp.text
    assert "\u202e" not in resp.text
    assert "x" * 81 not in resp.text  # display names are clipped to 80 characters
    for row in _media_rows(factory):
        assert row.storage_key.startswith(f"{unit_id}/")
        assert ".." not in row.storage_key and "passwd" not in row.storage_key
        assert store.local_path(row.storage_key).is_relative_to(store.root)
    assert not any(p.name == "passwd.jpg" for p in store.root.rglob("*"))


def test_hostile_room_is_mapped_to_other_and_escaped(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("pm")
    resp = _upload(client, unit_id, [("a.jpg", jpeg(21))], room=XSS[:200])
    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert_no_raw_markup(resp.text)  # type: ignore[attr-defined]
    (row,) = _media_rows(factory)
    assert row.room == "Other"
    page = client.get(f"/units/{unit_id}")
    assert_no_raw_markup(page.text)


@pytest.mark.parametrize(
    "phase", ["../../x", "before\r\nX: y", "BEFORE ", "after\x00", "progress;drop table media"]
)
def test_bad_phase_values_store_nothing(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    phase: str,
) -> None:
    login_as("field_inspector")
    resp = _upload(client, unit_id, [("a.jpg", jpeg(31))], phase=phase)
    assert resp.status_code == 422  # type: ignore[attr-defined]
    assert _count(factory) == 0


def test_hostile_field_name_in_an_error_is_escaped(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
) -> None:
    login_as("field_inspector")
    data = body(field("phase", "before"), field(XSS, "y" * 2000), file_part("a.jpg", jpeg(1)))
    resp = client.post(
        f"/units/{unit_id}/media",
        content=data,
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf_of(client)},
    )
    assert resp.status_code == 422
    assert_no_raw_markup(resp.text)


def test_too_many_text_fields_are_refused(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("field_inspector")
    fields = [field("room", "Kitchen") for _ in range(250)]
    data = body(field("phase", "before"), *fields, file_part("a.jpg", jpeg(2)))
    resp = client.post(
        f"/units/{unit_id}/media",
        content=data,
        headers={"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf_of(client)},
    )
    assert resp.status_code == 422
    assert _count(factory) == 0


def test_same_file_twice_in_one_request_is_stored_once(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("field_inspector")
    photo = jpeg(41)
    resp = _upload(client, unit_id, [("a.jpg", photo), ("b.jpg", photo)])
    assert resp.status_code == 200  # type: ignore[attr-defined]
    assert _count(factory) == 1
    assert 'data-state="duplicate"' in resp.text  # type: ignore[attr-defined]


def test_same_bytes_in_two_units_never_share_a_file(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    """Dedupe is per unit: a second unit's copy is its own file and its own id (no cross-unit
    oracle or shared key)."""
    with factory() as s:
        other = Unit(code="U-AINJ-2", label="Other unit")
        s.add(other)
        s.commit()
        other_id = other.id
    login_as("field_inspector")
    photo = jpeg(51)
    assert _upload(client, unit_id, [("a.jpg", photo)]).status_code == 200  # type: ignore[attr-defined]
    resp = _upload(client, other_id, [("a.jpg", photo)])
    assert 'data-state="stored"' in resp.text  # type: ignore[attr-defined]
    a, b = _media_rows(factory)
    assert a.unit_id != b.unit_id
    assert a.storage_key != b.storage_key
    assert a.storage_key.startswith(f"{a.unit_id}/") and b.storage_key.startswith(f"{b.unit_id}/")
    # unit B's id is not reachable through unit A
    login_as("pm")
    assert client.get(f"/units/{unit_id}/media/{b.id}").status_code == 404


# --- partial / slow bodies --------------------------------------------------------------------


def test_slowloris_cut_off_body_leaves_no_rows_and_no_temp_files(
    app: FastAPI,  # noqa: F811
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "tmp"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    login_as("field_inspector")
    head = field("phase", "before") + field("room", "Kitchen")
    part_head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode()
    photo = jpeg(61, (200, 200))
    chunks: list[bytes | None] = [head, part_head]
    chunks += [photo[i : i + 7] for i in range(0, len(photo) // 2, 7)]  # dribble 7 bytes at a time
    chunks.append(None)  # then the phone drops the connection
    result = asgi_post(app, client, f"/units/{unit_id}/media", chunks, csrf=csrf_of(client))
    assert result.status in (400, 422)
    assert _count(factory) == 0
    assert list(work.iterdir()) == []


def test_body_that_ends_mid_file_is_refused_not_half_stored(
    app: FastAPI,  # noqa: F811
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("field_inspector")
    photo = jpeg(71, (200, 200))
    head = field("phase", "before") + field("room", "Kitchen")
    part = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode()
    result = asgi_post(
        app, client, f"/units/{unit_id}/media", [head + part + photo[:500]], csrf=csrf_of(client)
    )
    assert result.status == 422
    assert _count(factory) == 0


def test_unknown_type_garbage_is_discarded_at_the_photo_limit(
    app: FastAPI,  # noqa: F811
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
) -> None:
    """A file of unknown type is thrown away while read, and never past ``max_photo_mb``."""
    app.state.settings = app.state.settings.model_copy(update={"max_photo_mb": 1})
    login_as("field_inspector")
    prelude = field("phase", "before") + field("room", "Kitchen")
    part = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()

    def chunks() -> object:
        yield prelude + part
        for _ in range(40):  # 40 MB offered
            yield b"Z" * MB
        yield f"\r\n--{BOUNDARY}--\r\n".encode()

    result = asgi_post(app, client, f"/units/{unit_id}/media", chunks(), csrf=csrf_of(client))  # type: ignore[arg-type]
    assert result.status in (413, 422)
    assert result.pulled < 3 * MB


# --- media serving: Range abuse ---------------------------------------------------------------


@pytest.fixture
def video_media(
    factory: sessionmaker[Session],  # noqa: F811
    store: LocalMediaStore,  # noqa: F811
    unit_id: str,  # noqa: F811
) -> tuple[str, int]:
    """A stored 'video' (any bytes: the web app never decodes it) and its size."""
    from seed_units import FAKE_MP4, add_media

    media_id = add_media(factory, store, unit_id, kind="video")
    return media_id, len(FAKE_MP4)


@pytest.mark.parametrize(
    "header",
    [
        "bytes=-0",
        "bytes=5-2",
        "bytes=--1",
        "bytes=abc",
        "bytes=0-18446744073709551616",
        "bytes=99999999999999999999-",
        "items=0-1",
        "bytes=" + ",".join(f"{i}-{i}" for i in range(0, 1000, 2)),  # 500 ranges
        "bytes=" + ",".join("0-1023" for _ in range(90)),  # overlapping
        "bytes=0-0,-1",
        "bytes= 0 - 1 ",
    ],
)
def test_range_header_abuse_never_500s_or_amplifies(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    video_media: tuple[str, int],
    header: str,
) -> None:
    media_id, size = video_media
    login_as("pm")
    started = time.monotonic()
    resp = client.get(f"/units/{unit_id}/media/{media_id}", headers={"Range": header})
    assert time.monotonic() - started < 2
    assert resp.status_code in (200, 206, 400, 416)
    # never more than ~2x the file (the multipart framing of a few merged ranges)
    assert len(resp.content) <= 2 * size + 4096


def test_media_download_name_and_type_never_come_from_the_upload(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    unit_id: str,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    login_as("field_inspector")
    resp = _upload(client, unit_id, [('evil";.html', jpeg(81))])
    assert resp.status_code == 200  # type: ignore[attr-defined]
    (row,) = _media_rows(factory)
    served = client.get(f"/units/{unit_id}/media/{row.id}")
    disposition = served.headers["content-disposition"]
    assert disposition == f'inline; filename="{row.id}.jpg"'
    assert served.headers["content-type"] == "image/jpeg"


# --- stage: evidence after the decision --------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-AINJ-8: uploads have no stage gate: any field inspector can add 'after' photos "
    "to a unit QA already passed, and the leasing view shows them at once",
)
def test_after_photos_cannot_be_added_once_qa_has_passed(
    client: TestClient,  # noqa: F811
    login_as: LoginAs,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
) -> None:
    with factory() as s:
        unit = Unit(code="U-LEASE-1", label="Ready", stage="ready_to_lease")
        s.add(unit)
        s.commit()
        ready_id = unit.id
    login_as("field_inspector")
    resp = _upload(client, ready_id, [("not-this-unit.jpg", jpeg(91))], phase="after")
    login_as("leasing")
    leasing_page = client.get("/leasing").text
    assert f"/units/{ready_id}/media/" not in leasing_page
    assert resp.status_code in (403, 409, 422)  # type: ignore[attr-defined]
    assert _count(factory) == 0
