# ruff: noqa: F811  (pytest fixtures imported from test_p3qa_fweb_support)
"""P3QA-FWEB: HTTP contracts of the web app — errors, auth, sessions, limits, paging, headers.

Fixtures come from ``test_p3qa_fweb_support`` (``tests/web/conftest.py`` isn't visible here).
"""

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import itsdangerous
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_fweb_support import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    assert_security_headers,
    csrf,
    login,
    make_settings,
    post,
    qa_app,
    qa_client,
    qa_factory,
    qa_fast_hashing,
    qa_make_user,
    qa_settings,
)

from reno_agents.calc.costing import MissingEstimate
from reno_agents.db.base import utcnow
from reno_agents.db.models import DailySummary, Unit, User
from reno_agents.domain.enums import Event, Stage
from reno_agents.domain.lifecycle import GuardFailed, InvalidTransition
from reno_agents.media.store import LocalMediaStore
from reno_agents.web.app import create_app
from reno_agents.web.paging import PAGE_SIZE

MakeUser = Callable[..., User]


# --- /healthz and headers ----------------------------------------------------------------------


def test_healthz_is_public_minimal_and_has_headers(qa_client: TestClient) -> None:
    resp = qa_client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert_security_headers(resp)
    assert "set-cookie" not in resp.headers  # no session for a probe
    head = qa_client.head("/healthz")
    assert head.status_code == 200


def test_healthz_wrong_method_stays_json_and_headed(qa_client: TestClient) -> None:
    resp = qa_client.post("/healthz")
    assert resp.status_code == 405
    assert resp.json() == {"ok": False}
    assert_security_headers(resp)


@pytest.mark.parametrize(
    "path", ["/does-not-exist", "/static/app.css", "/static/nope.css", "/login", "/units/x"]
)
def test_security_headers_on_assorted_responses(qa_client: TestClient, path: str) -> None:
    resp = qa_client.get(path)
    assert_security_headers(resp)


def test_security_headers_on_body_too_large(qa_client: TestClient, qa_make_user: MakeUser) -> None:
    user = qa_make_user("admin")
    assert login(qa_client, user.email).status_code == 303
    resp = qa_client.post(
        "/admin/users",
        content=b"a=" + b"x" * (1024 * 1024 + 10),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code in (403, 413)
    assert_security_headers(resp)


# --- anonymous and HTMX --------------------------------------------------------------------------


def test_anonymous_page_redirects_to_login_with_next(qa_client: TestClient) -> None:
    resp = qa_client.get("/units/abc?x=1")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login?next=%2Funits%2Fabc%3Fx%3D1"


def test_anonymous_htmx_gets_401_with_hx_redirect(qa_client: TestClient) -> None:
    resp = qa_client.get(
        "/units/abc/_issues",
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/units/abc"},
    )
    assert resp.status_code == 401
    assert resp.headers["HX-Redirect"] == "/login?next=%2Funits%2Fabc"
    assert_security_headers(resp)


def test_anonymous_post_without_session_is_403_not_redirect(qa_client: TestClient) -> None:
    # CSRF runs as a router dependency: an anonymous POST with no token is refused first.
    resp = qa_client.post("/units", data={"code": "X"})
    assert resp.status_code == 403


@pytest.mark.parametrize(
    "target, expected",
    [
        ("https://evil.example.com", "/"),
        ("//evil.example.com", "/"),
        ("/\\evil.example.com", "/"),
        ("/units/1?x=2", "/units/1?x=2"),
        ("javascript:alert(1)", "/"),
        ("/ok\r\nSet-Cookie: a=b", "/"),
    ],
)
def test_login_next_param(
    qa_client: TestClient, qa_make_user: MakeUser, target: str, expected: str
) -> None:
    user = qa_make_user("pm")
    resp = login(qa_client, user.email, next_url=target)
    assert resp.status_code == 303
    assert resp.headers["location"] == expected


# --- sessions ----------------------------------------------------------------------------------


def _shift_clock(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    real = itsdangerous.TimestampSigner.get_timestamp

    def later(self: itsdangerous.TimestampSigner) -> int:
        return int(real(self)) + seconds

    monkeypatch.setattr(itsdangerous.TimestampSigner, "get_timestamp", later)


def test_session_is_valid_within_and_expires_after_12_hours(
    qa_client: TestClient, qa_make_user: MakeUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    _shift_clock(monkeypatch, 11 * 3600)
    assert qa_client.get("/").status_code == 200
    monkeypatch.undo()
    _shift_clock(monkeypatch, 12 * 3600 + 5)
    resp = qa_client.get("/")
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")


def test_session_lifetime_is_absolute_not_sliding(
    qa_client: TestClient, qa_make_user: MakeUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Using the app every few hours must not keep a session alive past 12 h from sign-in."""
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    for hours in (4, 8, 11):
        monkeypatch.undo()
        _shift_clock(monkeypatch, hours * 3600)
        assert qa_client.get("/").status_code == 200
        qa_client.get("/login")  # pages that render a CSRF token must not re-sign the cookie
    monkeypatch.undo()
    _shift_clock(monkeypatch, 13 * 3600)
    assert qa_client.get("/").status_code == 303


def test_cookie_flags(qa_client: TestClient, qa_make_user: MakeUser) -> None:
    user = qa_make_user("pm")
    resp = login(qa_client, user.email)
    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert "secure" not in cookie  # dev
    assert "max-age=43200" in cookie


def test_cookie_secure_in_prod(tmp_path: Any, qa_factory: sessionmaker[Session]) -> None:
    settings = make_settings(
        tmp_path, app_env="prod", secret_key="Qa7-xK2p9-Lm4n8-Rt6v1-Wz3y5-Bc0d-Fg7h"
    )
    app = create_app(settings, qa_factory, LocalMediaStore(settings.media_root))
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        resp = c.get("/login")
    assert "secure" in resp.headers["set-cookie"].lower()


def test_logout_ends_every_copy_of_the_cookie(qa_app: FastAPI, qa_make_user: MakeUser) -> None:
    user = qa_make_user("pm")
    with TestClient(qa_app, follow_redirects=False) as a:
        assert login(a, user.email).status_code == 303
        stolen = dict(a.cookies)
        assert post(a, "/logout").status_code == 303
    with TestClient(qa_app, follow_redirects=False, cookies=stolen) as b:
        assert b.get("/").status_code == 303


# --- lockout and password rule -----------------------------------------------------------------


def test_lockout_after_five_failures_for_fifteen_minutes(
    qa_client: TestClient, qa_make_user: MakeUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = qa_make_user("pm")
    for _ in range(5):
        assert login(qa_client, user.email, password="wrong password 123").status_code == 401
    # the right password while locked: still refused, same message
    resp = login(qa_client, user.email)
    assert resp.status_code == 401
    start = utcnow()
    monkeypatch.setattr(
        "reno_agents.web.routes.auth.utcnow", lambda: start + timedelta(seconds=14 * 60)
    )
    assert login(qa_client, user.email).status_code == 401
    monkeypatch.setattr(
        "reno_agents.web.routes.auth.utcnow", lambda: start + timedelta(seconds=15 * 60 + 2)
    )
    assert login(qa_client, user.email).status_code == 303


def test_four_failures_then_success_resets_the_count(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    user = qa_make_user("pm")
    for _ in range(4):
        login(qa_client, user.email, password="wrong password 123")
    assert login(qa_client, user.email).status_code == 303
    with qa_factory() as s:
        row = s.get(User, user.id)
        assert row is not None and row.failed_logins == 0 and row.locked_until is None


def test_unknown_user_and_locked_user_get_the_same_answer(
    qa_client: TestClient, qa_make_user: MakeUser
) -> None:
    user = qa_make_user("pm")
    for _ in range(5):
        login(qa_client, user.email, password="wrong password 123")
    locked = login(qa_client, user.email)
    unknown = login(qa_client, "nobody@example.com")
    assert locked.status_code == unknown.status_code == 401
    assert "account is locked" in locked.text and "account is locked" in unknown.text


@pytest.mark.parametrize(
    "length, ok", [(0, False), (1, False), (11, False), (12, True), (256, True), (257, False)]
)
def test_admin_create_user_password_length(
    qa_client: TestClient, qa_make_user: MakeUser, length: int, ok: bool
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    resp = post(
        qa_client,
        "/admin/users",
        {
            "email": f"len{length}@example.com",
            "display_name": "Len",
            "roles": "pm",
            "password": "p" * length,
        },
    )
    assert resp.status_code == (303 if ok else 422), resp.text[:200]


def test_password_with_spaces_only_is_accepted_as_typed(
    qa_client: TestClient, qa_make_user: MakeUser
) -> None:
    """The rule is length only (12..256); document what a 12-space password does."""
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    resp = post(
        qa_client,
        "/admin/users",
        {"email": "spaces@example.com", "display_name": "S", "roles": "pm", "password": " " * 12},
    )
    assert resp.status_code == 303


def test_admin_page_never_shows_a_hash(qa_client: TestClient, qa_make_user: MakeUser) -> None:
    admin = qa_make_user("admin")
    qa_make_user("pm")
    assert login(qa_client, admin.email).status_code == 303
    page = qa_client.get("/admin/users").text
    assert "scrypt$" not in page


# --- error mapping (web/errors.py) -------------------------------------------------------------


class _UniqueOrig(Exception):
    def __str__(self) -> str:
        return "UNIQUE constraint failed: units.code"


class _NotNullOrig(Exception):
    def __str__(self) -> str:
        return "NOT NULL constraint failed: units.code"


RAISERS: dict[str, tuple[Callable[[], BaseException], int]] = {
    "permission": (lambda: PermissionError("service says no <b>"), 403),
    "permission-os": (lambda: PermissionError(13, "Permission denied", "/secret/path"), 500),
    "lookup": (lambda: LookupError("no such thing id=abc"), 404),
    "keyerror": (lambda: KeyError("bug"), 500),
    "indexerror": (lambda: IndexError("bug"), 500),
    "invalid-transition": (
        lambda: InvalidTransition(Stage.DRAFT, Event.QA_PASSED),
        409,
    ),
    "guard": (lambda: GuardFailed(["<b>rooms missing</b>"]), 409),
    "value": (lambda: ValueError("amount <script>x</script> bad"), 422),
    "unicode": (lambda: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "secret input"), 500),
    "missing-estimate": (lambda: MissingEstimate("needs an estimate"), 422),
    "unique": (lambda: IntegrityError("INSERT ...", {"pw": "hash"}, _UniqueOrig()), 409),
    "not-null": (lambda: IntegrityError("INSERT ...", {"pw": "hash"}, _NotNullOrig()), 500),
    "runtime": (lambda: RuntimeError("internal detail /etc/passwd"), 500),
}


@pytest.fixture
def raising_app(qa_app: FastAPI) -> FastAPI:
    router = APIRouter()

    @router.get("/__p3qa_raise/{name}")
    def boom(name: str) -> None:
        raise RAISERS[name][0]()

    qa_app.include_router(router)
    return qa_app


@pytest.mark.parametrize("name", sorted(RAISERS))
def test_error_mapping(raising_app: FastAPI, name: str) -> None:
    with TestClient(raising_app, follow_redirects=False, raise_server_exceptions=False) as c:
        resp = c.get(f"/__p3qa_raise/{name}")
        htmx = c.get(f"/__p3qa_raise/{name}", headers={"HX-Request": "true"})
    status = RAISERS[name][1]
    assert resp.status_code == status, resp.text[:300]
    assert htmx.status_code == status
    assert_security_headers(resp)
    for body in (resp.text, htmx.text):
        assert "<script>x</script>" not in body and "<b>" not in body and "<i>stage" not in body
        assert "/etc/passwd" not in body and "/secret/path" not in body
        assert "secret input" not in body and "hash" not in body
    assert "<html" not in htmx.text.lower()  # a fragment, not a page
    if status == 500:
        assert "error id" in resp.text.lower()
    if name == "value":
        assert "&lt;script&gt;x&lt;/script&gt;" in resp.text  # the reason is shown, escaped


# --- dashboard paging ---------------------------------------------------------------------------


def _units(factory: sessionmaker[Session], n: int, **kw: Any) -> list[str]:
    with factory() as s:
        ids = []
        for i in range(n):
            u = Unit(code=f"P-{i:04d}", label=f"Unit {i}", **kw)
            s.add(u)
            s.flush()
            ids.append(u.id)
        s.commit()
        return ids


def _codes(html: str) -> list[str]:
    import re

    return re.findall(r"P-\d{4}", html)


@pytest.mark.parametrize("total, page, shown", [(0, 1, 0), (50, 1, 50), (51, 2, 1), (120, 3, 20)])
def test_dashboard_pages_of_fifty(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    total: int,
    page: int,
    shown: int,
) -> None:
    assert PAGE_SIZE == 50
    _units(qa_factory, total)
    user = qa_make_user("asset_manager")
    assert login(qa_client, user.email).status_code == 303
    resp = qa_client.get(f"/?page={page}")
    assert resp.status_code == 200
    assert len(set(_codes(resp.text))) == shown


def test_dashboard_sorted_by_code_across_pages(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    _units(qa_factory, 60)
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    first = list(dict.fromkeys(_codes(qa_client.get("/").text)))
    second = list(dict.fromkeys(_codes(qa_client.get("/?page=2").text)))
    assert first == [f"P-{i:04d}" for i in range(50)]
    assert second == [f"P-{i:04d}" for i in range(50, 60)]


@pytest.mark.parametrize("query", ["page=0", "page=-1", "page=x", "page=100001", "stage=bogus"])
def test_dashboard_bad_query_is_422(
    qa_client: TestClient, qa_make_user: MakeUser, query: str
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    assert qa_client.get(f"/?{query}").status_code == 422


def test_dashboard_page_past_the_end_is_empty_not_error(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    _units(qa_factory, 3)
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    resp = qa_client.get("/?page=9")
    assert resp.status_code == 200 and _codes(resp.text) == []


def test_dashboard_summary_is_escaped(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    from datetime import date

    with qa_factory() as s:
        s.add(
            DailySummary(
                run_date=date(2026, 12, 1),
                highlights="h",
                body="<script>alert(1)</script> all good",
            )
        )
        s.commit()
    user = qa_make_user("admin")  # the summary is shown to admins only
    assert login(qa_client, user.email).status_code == 303
    page = qa_client.get("/").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


def test_dashboard_pm_filter(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    pm = qa_make_user("pm")
    other = qa_make_user("pm")
    with qa_factory() as s:
        s.add_all(
            [
                Unit(code="P-0001", label="mine", pm_user_id=pm.id),
                Unit(code="P-0002", label="theirs", pm_user_id=other.id),
                Unit(code="P-0003", label="nobody"),
            ]
        )
        s.commit()
    assert login(qa_client, pm.email).status_code == 303
    assert set(_codes(qa_client.get(f"/?pm={pm.id}").text)) == {"P-0001"}
    assert set(_codes(qa_client.get("/?pm=none").text)) == set()  # not theirs to see
    assert set(_codes(qa_client.get(f"/?pm={other.id}").text)) == set()
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    assert set(_codes(qa_client.get("/?pm=none").text)) == {"P-0003"}
    assert set(_codes(qa_client.get(f"/?pm={other.id}").text)) == {"P-0002"}


# --- uploads: item count and size limits --------------------------------------------------------

BOUNDARY = "p3qa-up"


def _jpeg(seed: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (seed % 256, 10, 20)).save(buf, format="JPEG")
    return buf.getvalue()


def _body(files: list[bytes], phase: str = "before") -> bytes:
    parts = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="phase"\r\n\r\n{phase}\r\n'.encode(),
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="room"\r\n\r\nKitchen\r\n'.encode(),
    ]
    for i, data in enumerate(files):
        parts.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="f{i}.jpg"'
            "\r\n\r\n".encode()
            + data
            + b"\r\n"
        )
    parts.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(parts)


@pytest.fixture
def small_limits_app(tmp_path: Any, qa_factory: sessionmaker[Session]) -> FastAPI:
    settings = make_settings(tmp_path, max_items_per_upload=2, max_photo_mb=1)
    return create_app(settings, qa_factory, LocalMediaStore(settings.media_root))


def _upload(client: TestClient, unit_id: str, files: list[bytes]) -> Any:
    return client.post(
        f"/units/{unit_id}/media",
        content=_body(files),
        headers={
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
            "X-CSRF-Token": csrf(client),
        },
    )


def test_upload_over_item_limit_stores_nothing(
    small_limits_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    from reno_agents.db.models import Media

    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    with TestClient(small_limits_app, follow_redirects=False) as c:
        assert login(c, user.email).status_code == 303
        resp = _upload(c, unit_id, [_jpeg(1), _jpeg(2), _jpeg(3)])
    assert resp.status_code == 422
    assert "too many files" in resp.text
    with qa_factory() as s:
        assert s.scalars(select(Media)).all() == []


def test_upload_at_item_limit_is_fine(
    small_limits_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    with TestClient(small_limits_app, follow_redirects=False) as c:
        assert login(c, user.email).status_code == 303
        resp = _upload(c, unit_id, [_jpeg(1), _jpeg(2)])
    assert resp.status_code == 200 and resp.text.count("Stored") == 2


def test_upload_photo_exactly_at_limit_vs_one_byte_over(
    small_limits_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    """1 MB limit: a JPEG padded to exactly 1 MiB passes the size gate; 1 MiB + 1 is 413."""
    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    base = _jpeg(5)
    at_limit = base + b"\x00" * (1024 * 1024 - len(base))
    over = at_limit + b"\x00"
    with TestClient(small_limits_app, follow_redirects=False) as c:
        assert login(c, user.email).status_code == 303
        ok = _upload(c, unit_id, [at_limit])
        too_big = _upload(c, unit_id, [over])
    assert ok.status_code == 200, ok.text[:300]
    assert too_big.status_code == 413
    assert "file too large" in too_big.text


def test_upload_batch_files_before_an_oversize_one_are_kept(
    small_limits_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    from reno_agents.db.models import Media

    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    big = _jpeg(9) + b"\x00" * (1024 * 1024 + 10)
    with TestClient(small_limits_app, follow_redirects=False) as c:
        assert login(c, user.email).status_code == 303
        resp = _upload(c, unit_id, [_jpeg(1), big])
    assert resp.status_code == 200
    with qa_factory() as s:
        assert len(s.scalars(select(Media)).all()) == 1


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FWEB-1: a file after an oversize one in a no-JS batch is never read or stored",
)
def test_upload_batch_continues_after_an_oversize_file(
    small_limits_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    """Plan Task 9: "a file goes over its limit → 413 for that file, with the reason; the rest
    of the batch continues"."""
    from reno_agents.db.models import Media

    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    big = _jpeg(9) + b"\x00" * (1024 * 1024 + 10)
    with TestClient(small_limits_app, follow_redirects=False) as c:
        assert login(c, user.email).status_code == 303
        _upload(c, unit_id, [_jpeg(1), big, _jpeg(2)])
    with qa_factory() as s:
        assert len(s.scalars(select(Media)).all()) == 2  # the first and the third


def test_upload_to_unknown_unit_is_404(qa_client: TestClient, qa_make_user: MakeUser) -> None:
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    assert _upload(qa_client, "no-such-unit", [_jpeg(1)]).status_code == 404


def test_upload_without_multipart_is_415(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    resp = qa_client.post(
        f"/units/{unit_id}/media",
        content=b"{}",
        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf(qa_client)},
    )
    assert resp.status_code == 415
    assert_security_headers(resp)


# --- 409: stale submits -------------------------------------------------------------------------


def test_assess_twice_enqueues_one_job(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    from reno_agents.db.models import Job

    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    assert _upload(qa_client, unit_id, [_jpeg(1)]).status_code == 200
    assert post(qa_client, f"/units/{unit_id}/assess").status_code == 303
    assert post(qa_client, f"/units/{unit_id}/assess").status_code == 303
    with qa_factory() as s:
        assert len(s.scalars(select(Job)).all()) == 1


def test_assess_without_before_media_is_422(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    unit_id = _units(qa_factory, 1)[0]
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    assert post(qa_client, f"/units/{unit_id}/assess").status_code == 422


def test_assess_in_wrong_stage_is_409(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    unit_id = _units(qa_factory, 1, stage=Stage.IN_PROGRESS.value)[0]
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    assert post(qa_client, f"/units/{unit_id}/assess").status_code == 409


# --- new unit form --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code, label, status",
    [
        ("A", "x", 303),
        ("A" * 40, "x", 303),
        ("A" * 41, "x", 422),
        ("", "x", 422),
        ("-A", "x", 422),
        ("A1", "", 422),
        ("A2", "L" * 120, 303),
        ("A3", "L" * 121, 422),
        ("A4", "two\nlines", 422),
        ("<b>", "x", 422),
    ],
)
def test_new_unit_validation(
    qa_client: TestClient, qa_make_user: MakeUser, code: str, label: str, status: int
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    resp = post(qa_client, "/units", {"code": code, "label": label})
    assert resp.status_code == status, resp.text[:200]


def test_duplicate_unit_code_is_422(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    assert post(qa_client, "/units", {"code": "DUP-1", "label": "a"}).status_code == 303
    assert post(qa_client, "/units", {"code": "DUP-1", "label": "b"}).status_code == 422
    with qa_factory() as s:
        assert len(s.scalars(select(Unit).where(Unit.code == "DUP-1")).all()) == 1


def test_admin_creating_unit_without_pm_leaves_it_unassigned(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    assert post(qa_client, "/units", {"code": "ADM-1", "label": "a"}).status_code == 303
    with qa_factory() as s:
        unit = s.scalars(select(Unit).where(Unit.code == "ADM-1")).one()
        assert unit.pm_user_id is None


def test_pm_cannot_assign_another_pm(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    pm = qa_make_user("pm")
    other = qa_make_user("pm")
    assert login(qa_client, pm.email).status_code == 303
    resp = post(qa_client, "/units", {"code": "PM-1", "label": "a", "pm_user_id": other.id})
    assert resp.status_code == 303
    with qa_factory() as s:
        unit = s.scalars(select(Unit).where(Unit.code == "PM-1")).one()
        assert unit.pm_user_id == pm.id


# --- plan threshold is strict > ----------------------------------------------------------------


def test_threshold_constant_is_default_15000(qa_app: FastAPI) -> None:
    assert qa_app.state.settings.approval_threshold == Decimal("15000")
