"""Task 11: the admin screens (users, settings, reference uploads, outbox).

Every admin route is for the ``admin`` role only; the role x route matrix lives in
``access_rows_admin.py``. These tests cover what each screen does.
"""

import csv
import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import PASSWORD, ROLES, LoginAs, csrf, extract_csrf, login
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import utcnow
from reno_agents.db.models import Outbox, ReferenceUpload, User
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import reference_admin
from reno_agents.services.reference_admin import MAX_UPLOAD_BYTES, active_reference
from reno_agents.web.app import create_app

LABOR_HEADER = "task_code,category,task_name,unit,rate,currency,typical_hours_per_unit,trade\n"
LABOR_OK = LABOR_HEADER + "L-TEST-1,Demolition,Test task,sq_ft,1.50,USD,0.1,demo\n"
HOSTILE = "<script>alert(1)</script>"
LABOR_BAD = LABOR_HEADER + f"L-TEST-2,Demolition,Test task,sq_ft,{HOSTILE},USD,0.1,demo\n"
NON_ADMINS = [r for r in ROLES if r != "admin"]
ADMIN_GETS = [
    "/admin/users",
    "/admin/settings",
    "/admin/reference",
    "/admin/outbox",
]


@pytest.fixture(autouse=True)
def _fresh_reference_cache() -> None:
    reference_admin.clear_cache()


@pytest.fixture
def admin(client: TestClient, login_as: LoginAs) -> User:
    return login_as("admin")


def post(client: TestClient, path: str, data: dict[str, object] | None = None) -> Response:
    return client.post(path, data={**(data or {}), "csrf_token": csrf(client)})


def upload(client: TestClient, kind: str, content: bytes | str, name: str = "x.csv") -> Response:
    body = content.encode() if isinstance(content, str) else content
    return client.post(
        f"/admin/reference/{kind}?csrf_token={csrf(client)}",
        files={"file": (name, body, "text/csv")},
    )


def user_by_email(factory: sessionmaker[Session], email: str) -> User:
    with factory() as s:
        user = s.scalar(select(User).where(User.email == email))
        assert user is not None
        s.expunge(user)
        return user


# --- Access ----------------------------------------------------------------------------------


@pytest.mark.parametrize("role", NON_ADMINS)
@pytest.mark.parametrize("path", ADMIN_GETS)
def test_admin_only_403_for_others(
    client: TestClient, login_as: LoginAs, role: str, path: str
) -> None:
    login_as(role)
    assert client.get(path).status_code == 403


@pytest.mark.parametrize("path", ADMIN_GETS)
def test_admin_pages_render_for_admin(client: TestClient, admin: User, path: str) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    assert "admin.css" in resp.text
    # the sub-navigation links every admin page
    for target in ("/admin/users", "/admin/settings", "/admin/reference", "/admin/outbox"):
        assert f'href="{target}' in resp.text


def test_non_admin_cannot_post_anything(
    client: TestClient, login_as: LoginAs, make_user: Callable[..., User]
) -> None:
    login_as("pm")
    victim = make_user("qa_reviewer")
    for path, data in [
        (
            "/admin/users",
            {"email": "n@example.com", "display_name": "N", "roles": "pm", "password": PASSWORD},
        ),
        (f"/admin/users/{victim.id}/roles", {"roles": "admin"}),
        (f"/admin/users/{victim.id}/deactivate", {}),
        (f"/admin/users/{victim.id}/password", {"password": "another long password"}),
    ]:
        assert post(client, path, data).status_code == 403


# --- Users -----------------------------------------------------------------------------------


def test_create_user_can_then_sign_in(client: TestClient, admin: User, app: FastAPI) -> None:
    resp = post(
        client,
        "/admin/users",
        {
            "email": "New.Person@Example.com",
            "display_name": "New Person",
            "roles": ["pm", "qa_reviewer"],
            "password": "a long enough password",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/users")
    with TestClient(app, follow_redirects=False) as other:
        assert login(other, "new.person@example.com", "a long enough password") == 303
    with app.state.factory() as s:
        created = s.scalar(select(User).where(User.email == "new.person@example.com"))
        assert created is not None and sorted(created.roles) == ["pm", "qa_reviewer"]


@pytest.mark.parametrize(
    "form",
    [
        {
            "email": "not-an-email",
            "display_name": "X",
            "roles": "pm",
            "password": "a long enough password",
        },
        {
            "email": "x@example.com",
            "display_name": "",
            "roles": "pm",
            "password": "a long enough password",
        },
        {"email": "x@example.com", "display_name": "X", "roles": "pm", "password": "short"},
        {
            "email": "x@example.com",
            "display_name": "X",
            "roles": "overlord",
            "password": "a long enough password",
        },
        {
            "email": "x@example.com",
            "display_name": "X",
            "password": "a long enough password",
        },  # no role
        {"email": "x@example.com", "display_name": "X", "roles": "pm"},  # no password
    ],
)
def test_create_user_refuses_bad_input(
    client: TestClient, admin: User, factory: sessionmaker[Session], form: dict[str, str]
) -> None:
    resp = post(client, "/admin/users", form)
    assert resp.status_code == 422
    with factory() as s:
        assert s.scalar(select(User).where(User.email == "x@example.com")) is None


def test_create_user_refuses_a_duplicate_email(
    client: TestClient, admin: User, make_user: Callable[..., User]
) -> None:
    other = make_user("pm", email="dup@example.com")
    resp = post(
        client,
        "/admin/users",
        {
            "email": other.email.upper(),
            "display_name": "Dup",
            "roles": "pm",
            "password": "a long enough password",
        },
    )
    assert resp.status_code == 422


def test_users_page_lists_users_and_never_shows_a_hash(
    client: TestClient, admin: User, make_user: Callable[..., User], factory: sessionmaker[Session]
) -> None:
    other = make_user("pm", email="listed@example.com")
    with factory() as s:
        stored = s.get(User, other.id)
        assert stored is not None and stored.password_hash
        secret_hash = stored.password_hash
    html = client.get("/admin/users").text
    assert "listed@example.com" in html and admin.email in html
    assert secret_hash not in html
    assert "scrypt$" not in html and "password_hash" not in html


def test_roles_can_be_changed(
    client: TestClient, admin: User, make_user: Callable[..., User], factory: sessionmaker[Session]
) -> None:
    other = make_user("pm")
    resp = post(client, f"/admin/users/{other.id}/roles", {"roles": ["asset_manager", "leasing"]})
    assert resp.status_code == 303
    with factory() as s:
        refreshed = s.get(User, other.id)
        assert refreshed is not None and sorted(refreshed.roles) == ["asset_manager", "leasing"]


@pytest.mark.parametrize("roles", [[], ["overlord"]])
def test_roles_refuses_none_or_unknown(
    client: TestClient,
    admin: User,
    make_user: Callable[..., User],
    factory: sessionmaker[Session],
    roles: list[str],
) -> None:
    other = make_user("pm")
    resp = post(client, f"/admin/users/{other.id}/roles", {"roles": roles})
    assert resp.status_code == 422
    with factory() as s:
        refreshed = s.get(User, other.id)
        assert refreshed is not None and refreshed.roles == ["pm"]


def test_unknown_user_is_404(client: TestClient, admin: User) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    assert post(client, f"/admin/users/{missing}/roles", {"roles": "pm"}).status_code == 404
    assert post(client, f"/admin/users/{missing}/deactivate").status_code == 404
    assert (
        post(
            client, f"/admin/users/{missing}/password", {"password": "a long enough password"}
        ).status_code
        == 404
    )


def test_the_last_admin_keeps_the_admin_role_and_stays_active(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    resp = post(client, f"/admin/users/{admin.id}/roles", {"roles": "pm"})
    assert resp.status_code == 422
    assert "last active admin" in resp.text
    resp = post(client, f"/admin/users/{admin.id}/deactivate")
    assert resp.status_code == 422
    with factory() as s:
        still = s.get(User, admin.id)
        assert still is not None and still.active and "admin" in still.roles
    assert client.get("/admin/users").status_code == 200  # still signed in


def test_deactivate_ends_the_users_sessions(
    client: TestClient, admin: User, app: FastAPI, make_user: Callable[..., User]
) -> None:
    other = make_user("pm")
    with TestClient(app, follow_redirects=False) as theirs:
        assert login(theirs, other.email) == 303
        resp = post(client, f"/admin/users/{other.id}/deactivate")
        assert resp.status_code == 303
        gone = theirs.get("/admin/users")
        assert gone.status_code == 303 and gone.headers["location"].startswith("/login")
        assert login(TestClient(app, follow_redirects=False), other.email) == 401


def test_deactivating_an_admin_is_fine_while_another_remains(
    client: TestClient, admin: User, make_user: Callable[..., User], factory: sessionmaker[Session]
) -> None:
    second = make_user("admin")
    assert post(client, f"/admin/users/{second.id}/deactivate").status_code == 303
    with factory() as s:
        refreshed = s.get(User, second.id)
        assert refreshed is not None and not refreshed.active


def test_password_reset_signs_the_user_out_and_the_new_one_works(
    client: TestClient, admin: User, app: FastAPI, make_user: Callable[..., User]
) -> None:
    other = make_user("pm")
    with TestClient(app, follow_redirects=False) as theirs:
        assert login(theirs, other.email) == 303
        resp = post(
            client, f"/admin/users/{other.id}/password", {"password": "brand new passphrase"}
        )
        assert resp.status_code == 303
        assert theirs.get("/admin/users").headers["location"].startswith("/login")
    with TestClient(app, follow_redirects=False) as fresh:
        assert login(fresh, other.email, PASSWORD) == 401
        assert login(fresh, other.email, "brand new passphrase") == 303


def test_password_reset_refuses_a_short_password(
    client: TestClient, admin: User, make_user: Callable[..., User], app: FastAPI
) -> None:
    other = make_user("pm")
    assert (
        post(client, f"/admin/users/{other.id}/password", {"password": "short"}).status_code == 422
    )
    with TestClient(app, follow_redirects=False) as fresh:
        assert login(fresh, other.email, PASSWORD) == 303  # unchanged


def test_hostile_display_name_is_escaped(
    client: TestClient, admin: User, make_user: Callable[..., User], factory: sessionmaker[Session]
) -> None:
    other = make_user("pm")
    with factory() as s:
        row = s.get(User, other.id)
        assert row is not None
        row.display_name = HOSTILE
        s.commit()
    html = client.get("/admin/users").text
    assert HOSTILE not in html
    assert "&lt;script&gt;" in html


# --- Settings --------------------------------------------------------------------------------


@pytest.fixture
def secret_app(web_settings: Settings, factory: sessionmaker[Session]) -> FastAPI:
    settings = web_settings.model_copy(
        update={
            "smtp_host": "smtp.example.com",
            "smtp_user": "mailer-account-name",
            "smtp_password": SecretStr("smtp-password-value-123"),
            "cron_token": SecretStr("cron-token-value-456"),
            "secret_key": SecretStr("signing-key-value-789-abcdefghij"),
            "database_url": "@".join(
                ["postgresql://dbuser:db-password-value-000", "db.example.com/reno"]
            ),
            "gcs_bucket": "example-bucket",
        }
    )
    return create_app(settings, factory, LocalMediaStore(settings.media_root))


def test_settings_page_masks_secrets(secret_app: FastAPI, make_user: Callable[..., User]) -> None:
    admin = make_user("admin")
    with TestClient(secret_app, follow_redirects=False) as c:
        assert login(c, admin.email) == 303
        resp = c.get("/admin/settings")
    assert resp.status_code == 200
    html = resp.text
    for secret in (
        "smtp-password-value-123",
        "cron-token-value-456",
        "signing-key-value-789-abcdefghij",
        "mailer-account-name",  # smtp_user is masked too
        "db-password-value-000",
        "dbuser",
    ):
        assert secret not in html
    for name in ("RENO_SMTP_PASSWORD", "RENO_CRON_TOKEN", "RENO_SECRET_KEY"):
        assert name in html  # the names show, with a set / not set marker
    assert "smtp.example.com" in html  # non-secret values are shown
    assert "restart" in html.lower()


def test_settings_page_shows_models_thresholds_and_paths(
    client: TestClient, admin: User, web_settings: Settings
) -> None:
    html = client.get("/admin/settings").text
    for shown in (
        web_settings.assessor_model,
        web_settings.planner_model,
        str(web_settings.approval_threshold),
        web_settings.currency,
        web_settings.timezone,
        "set in the environment",
    ):
        assert shown in html


def test_settings_unset_secrets_say_not_set(client: TestClient, admin: User) -> None:
    html = client.get("/admin/settings").text
    assert "not set" in html


# --- Reference uploads -----------------------------------------------------------------------


def test_reference_page_lists_forms_help_and_history(client: TestClient, admin: User) -> None:
    html = client.get("/admin/reference").text
    assert 'action="/admin/reference/inventory?csrf_token=' in html
    assert 'action="/admin/reference/labor?csrf_token=' in html
    assert 'enctype="multipart/form-data"' in html
    assert "5 MB" in html
    assert "fix the file" in html  # the refusals that stay are documented
    for refused in ("time", "$", "1,000", "line break"):
        assert refused in html


def test_good_upload_becomes_active_and_the_app_sees_it(
    client: TestClient, admin: User, factory: sessionmaker[Session], web_settings: Settings
) -> None:
    resp = upload(client, "labor", LABOR_OK)
    assert resp.status_code == 303
    with factory() as s:
        rows = s.scalars(select(ReferenceUpload)).all()
        assert [(r.kind, r.active, r.uploaded_by) for r in rows] == [("labor", True, admin.id)]
        reference = active_reference(s, web_settings)
        assert set(reference.labor) == {"L-TEST-1"}
    page = client.get("/admin/reference").text
    assert "Active" in page


def test_bad_csv_shows_row_errors_and_keeps_active(
    client: TestClient, admin: User, factory: sessionmaker[Session], web_settings: Settings
) -> None:
    assert upload(client, "labor", LABOR_OK).status_code == 303
    resp = upload(client, "labor", LABOR_BAD)
    assert resp.status_code == 422
    html = resp.text
    assert "not a money amount" in html and "rate" in html
    assert ">2<" in html  # the row number
    with factory() as s:
        rows = s.scalars(select(ReferenceUpload)).all()
        assert len(rows) == 1 and rows[0].active  # nothing stored, the good one stays
        assert set(active_reference(s, web_settings).labor) == {"L-TEST-1"}


def test_csv_cell_with_script_escaped_in_error_table(client: TestClient, admin: User) -> None:
    html = upload(client, "labor", LABOR_BAD).text
    assert HOSTILE not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_error_table_is_capped_and_page_still_renders(client: TestClient, admin: User) -> None:
    rows = "".join(f"L-{i},Demolition,T,sq_ft,bad,USD,0.1,demo\n" for i in range(700))
    resp = upload(client, "labor", LABOR_HEADER + rows)
    assert resp.status_code == 422
    assert resp.text.count("not a money amount") <= 500


def test_inventory_upload_works_with_the_sample_file(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    sample = Path(__file__).resolve().parents[2] / "data" / "sample" / "inventory.csv"
    assert upload(client, "inventory", sample.read_bytes()).status_code == 303
    with factory() as s:
        row = s.scalar(select(ReferenceUpload).where(ReferenceUpload.kind == "inventory"))
        assert row is not None and row.active and row.row_count > 10


def test_unknown_kind_is_404(client: TestClient, admin: User) -> None:
    assert upload(client, "payroll", LABOR_OK).status_code == 404


def test_no_file_chosen_is_a_clear_message(client: TestClient, admin: User) -> None:
    resp = post(client, "/admin/reference/labor")
    assert resp.status_code == 422
    assert "Choose a CSV file" in resp.text


def test_non_utf8_file_is_refused_with_a_message(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    resp = upload(client, "labor", LABOR_OK.encode() + b"\xff\xfe")
    assert resp.status_code == 422
    assert "UTF-8" in resp.text
    with factory() as s:
        assert s.scalar(select(ReferenceUpload)) is None


def test_file_over_five_mb_is_refused_with_a_message(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    filler = "x" * (MAX_UPLOAD_BYTES + 1000)
    resp = upload(client, "labor", LABOR_HEADER + filler)
    assert resp.status_code == 422
    assert "larger than 5 MB" in resp.text
    with factory() as s:
        assert s.scalar(select(ReferenceUpload)) is None


def test_body_far_over_the_limit_is_413(client: TestClient, admin: User) -> None:
    resp = upload(client, "labor", b"x" * (MAX_UPLOAD_BYTES + 2 * 1024 * 1024))
    assert resp.status_code == 413


def test_only_the_upload_routes_take_big_bodies(client: TestClient, admin: User) -> None:
    resp = client.post(
        "/admin/users?csrf_token=" + csrf(client),
        content=b"x" * (2 * 1024 * 1024),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 413


def test_upload_needs_a_csrf_token(client: TestClient, admin: User) -> None:
    resp = client.post(
        "/admin/reference/labor", files={"file": ("x.csv", LABOR_OK.encode(), "text/csv")}
    )
    assert resp.status_code == 403


def test_history_and_activate_rolls_back(
    client: TestClient, admin: User, factory: sessionmaker[Session], web_settings: Settings
) -> None:
    assert upload(client, "labor", LABOR_OK).status_code == 303
    second = LABOR_HEADER + "L-TEST-9,Demolition,Other task,sq_ft,2.00,USD,0.2,demo\n"
    assert upload(client, "labor", second).status_code == 303
    with factory() as s:
        ordered = s.scalars(select(ReferenceUpload).order_by(ReferenceUpload.created_at)).all()
        first_id, second_id = ordered[0].id, ordered[1].id
        assert [r.active for r in ordered] == [False, True]
    page = client.get("/admin/reference").text
    assert f"/admin/reference/uploads/{first_id}/activate" in page
    assert f"/admin/reference/uploads/{second_id}/activate" not in page  # already active
    resp = post(client, f"/admin/reference/uploads/{first_id}/activate")
    assert resp.status_code == 303
    with factory() as s:
        assert set(active_reference(s, web_settings).labor) == {"L-TEST-1"}


def test_activate_unknown_upload_is_404(client: TestClient, admin: User) -> None:
    resp = post(client, "/admin/reference/uploads/nope/activate")
    assert resp.status_code == 404


def test_stored_content_is_never_served_raw(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    formula = LABOR_HEADER + "L-TEST-1,Demolition,@Home series,sq_ft,1.50,USD,0.1,demo\n"
    assert upload(client, "labor", formula).status_code == 303
    html = client.get("/admin/reference").text
    assert "@Home series" not in html  # the page lists uploads; it doesn't print their cells


# --- Outbox ----------------------------------------------------------------------------------


def _outbox(
    factory: sessionmaker[Session],
    *,
    status: str,
    attempts: int = 5,
    subject: str = "Daily summary",
    error: str | None = "SMTPConnectError: 421",
) -> str:
    with factory() as s:
        row = Outbox(
            to=["pm@example.com"],
            subject=subject,
            body="body",
            status=status,
            attempts=attempts,
            last_error=error,
            next_attempt_at=utcnow() + timedelta(days=1),
            created_at=utcnow() - timedelta(days=2),
        )
        s.add(row)
        s.commit()
        return row.id


def test_outbox_defaults_to_failed_and_filters(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    _outbox(factory, status="failed", subject="Failed one")
    _outbox(factory, status="pending", subject="Pending one", attempts=0, error=None)
    _outbox(factory, status="sent", subject="Sent one", attempts=1, error=None)
    failed = client.get("/admin/outbox").text
    assert "Failed one" in failed and "Pending one" not in failed and "Sent one" not in failed
    assert "SMTPConnectError: 421" in failed
    assert "Pending one" in client.get("/admin/outbox?status=pending").text
    assert "Sent one" in client.get("/admin/outbox?status=sent").text
    assert client.get("/admin/outbox?status=bogus").status_code == 422


def test_outbox_retry_resets_attempts(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    row_id = _outbox(factory, status="failed")
    page = client.get("/admin/outbox?status=failed").text
    assert f"/admin/outbox/{row_id}/retry" in page
    resp = post(client, f"/admin/outbox/{row_id}/retry")
    assert resp.status_code == 303
    with factory() as s:
        row = s.get(Outbox, row_id)
        assert row is not None
        assert (row.status, row.attempts, row.last_error) == ("pending", 0, None)
        assert row.next_attempt_at <= utcnow() + timedelta(seconds=5)


def test_outbox_retry_of_a_row_that_is_not_failed_is_409(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    sent = _outbox(factory, status="sent", attempts=1, error=None)
    assert post(client, f"/admin/outbox/{sent}/retry").status_code == 409
    with factory() as s:
        row = s.get(Outbox, sent)
        assert row is not None and row.status == "sent" and row.attempts == 1


def test_outbox_retry_unknown_is_404(client: TestClient, admin: User) -> None:
    assert post(client, "/admin/outbox/nope/retry").status_code == 404


def test_outbox_retry_all_only_touches_failed_rows(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    a = _outbox(factory, status="failed")
    b = _outbox(factory, status="failed")
    sent = _outbox(factory, status="sent", attempts=1, error=None)
    assert post(client, "/admin/outbox/retry-all").status_code == 303
    with factory() as s:
        statuses = {r.id: r.status for r in s.scalars(select(Outbox))}
    assert statuses == {a: "pending", b: "pending", sent: "sent"}


def test_outbox_hostile_subject_and_error_are_escaped(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    _outbox(factory, status="failed", subject=HOSTILE, error=HOSTILE)
    html = client.get("/admin/outbox").text
    assert HOSTILE not in html and "&lt;script&gt;" in html


def test_outbox_page_never_shows_the_body(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        s.add(
            Outbox(
                to=["pm@example.com"],
                subject="S",
                body="PRIVATE-BODY-TEXT",
                status="failed",
                attempts=5,
            )
        )
        s.commit()
    assert "PRIVATE-BODY-TEXT" not in client.get("/admin/outbox").text


# --- Pages carry CSRF and render at the shared layout -----------------------------------------


@pytest.mark.parametrize("path", ADMIN_GETS)
def test_pages_carry_a_csrf_token(client: TestClient, admin: User, path: str) -> None:
    assert extract_csrf(client.get(path).text) == csrf(client)


# --- Review follow-ups -------------------------------------------------------------------------


def test_reactivate_brings_a_user_back(
    client: TestClient,
    admin: User,
    app: FastAPI,
    make_user: Callable[..., User],
    factory: sessionmaker[Session],
) -> None:
    other = make_user("pm")
    assert post(client, f"/admin/users/{other.id}/deactivate").status_code == 303
    page = client.get("/admin/users").text
    assert f"/admin/users/{other.id}/reactivate" in page
    assert post(client, f"/admin/users/{other.id}/reactivate").status_code == 303
    with factory() as s:
        row = s.get(User, other.id)
        assert row is not None and row.active
    with TestClient(app, follow_redirects=False) as fresh:
        assert login(fresh, other.email) == 303  # same password, same roles


def test_reactivate_unknown_user_is_404(client: TestClient, admin: User) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    assert post(client, f"/admin/users/{missing}/reactivate").status_code == 404


def test_non_admin_cannot_reactivate(
    client: TestClient, login_as: LoginAs, make_user: Callable[..., User]
) -> None:
    login_as("pm")
    victim = make_user("leasing")
    assert post(client, f"/admin/users/{victim.id}/reactivate").status_code == 403


@pytest.fixture
def parse_spy(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    from starlette.formparsers import MultiPartParser

    calls: list[int] = []
    real = MultiPartParser.parse

    async def spy(self: MultiPartParser) -> object:
        calls.append(1)
        return await real(self)

    monkeypatch.setattr(MultiPartParser, "parse", spy)
    return calls


def test_anonymous_multipart_is_not_parsed(client: TestClient, parse_spy: list[int]) -> None:
    resp = client.post(
        "/admin/reference/labor", files={"file": ("x.csv", b"x" * 100_000, "text/csv")}
    )
    assert resp.status_code in (303, 403)  # no session: sign-in or CSRF refusal
    assert parse_spy == []


def test_non_admin_multipart_is_not_parsed(
    client: TestClient, login_as: LoginAs, parse_spy: list[int]
) -> None:
    login_as("pm")
    assert upload(client, "labor", LABOR_OK).status_code == 403
    assert parse_spy == []


def test_admin_multipart_is_parsed_once(
    client: TestClient, admin: User, parse_spy: list[int]
) -> None:
    assert upload(client, "labor", LABOR_OK).status_code == 303
    assert len(parse_spy) == 1


def test_long_cell_text_is_clipped_in_the_error_table(client: TestClient, admin: User) -> None:
    sample = Path(__file__).resolve().parents[2] / "data" / "sample" / "inventory.csv"
    rows = list(csv.reader(sample.read_text().splitlines()))
    header, first = rows[0], rows[1]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for i in range(60):
        row = first[:]
        row[header.index("sku")] = f"BIG-{i}"
        row[header.index("currency")] = "Q" * 9000  # the loader echoes this cell in its error
        writer.writerow(row)
    resp = upload(client, "inventory", out.getvalue())
    assert resp.status_code == 422
    assert len(resp.text) < 150_000  # 60 rows x 9 KB, not echoed whole
    assert "…" in resp.text


def test_bom_and_crlf_files_upload(client: TestClient, admin: User) -> None:
    text = "﻿" + LABOR_OK.replace("\n", "\r\n")
    assert upload(client, "labor", text).status_code == 303


def test_activating_an_upload_that_no_longer_loads_is_422(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    with factory() as s:
        row = ReferenceUpload(
            kind="labor", content=LABOR_BAD, sha256="0" * 64, row_count=1, active=False
        )
        s.add(row)
        s.commit()
        row_id = row.id
    assert post(client, f"/admin/reference/uploads/{row_id}/activate").status_code == 422
    with factory() as s:
        stored = s.get(ReferenceUpload, row_id)
        assert stored is not None and not stored.active


def test_settings_hide_url_credentials_and_directories(
    web_settings: Settings, factory: sessionmaker[Session], make_user: Callable[..., User]
) -> None:
    settings = web_settings.model_copy(
        update={
            "public_url": "@".join(["https://urluser:url-pass-value", "reno.example.com:8443/app"]),
            "database_url": "sqlite:////srv/private-dir/reno.sqlite3",
        }
    )
    app = create_app(settings, factory, LocalMediaStore(settings.media_root))
    admin = make_user("admin")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, admin.email) == 303
        html = c.get("/admin/settings").text
    assert "urluser" not in html and "url-pass-value" not in html
    assert "reno.example.com:8443" in html
    assert "private-dir" not in html and "reno.sqlite3" in html


def test_settings_flag_the_default_secret_key(
    web_settings: Settings, factory: sessionmaker[Session], make_user: Callable[..., User]
) -> None:
    from reno_agents.config import DEFAULT_SECRET_KEY

    settings = web_settings.model_copy(update={"secret_key": SecretStr(DEFAULT_SECRET_KEY)})
    app = create_app(settings, factory, LocalMediaStore(settings.media_root))
    admin = make_user("admin")
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, admin.email) == 303
        html = c.get("/admin/settings").text
    assert "not set: a random key per start" in html
    assert f">{DEFAULT_SECRET_KEY}<" not in html


def test_retry_all_button_says_how_many(
    client: TestClient, admin: User, factory: sessionmaker[Session]
) -> None:
    _outbox(factory, status="failed")
    _outbox(factory, status="failed")
    assert "Retry all 2 failed" in client.get("/admin/outbox").text


def test_reactivate_bumps_the_session_epoch(
    client: TestClient,
    admin: User,
    make_user: Callable[..., User],
    factory: sessionmaker[Session],
) -> None:
    other = make_user("pm")
    with factory() as s:
        before = s.get(User, other.id)
        assert before is not None
        epoch = before.session_epoch
    assert post(client, f"/admin/users/{other.id}/deactivate").status_code == 303
    assert post(client, f"/admin/users/{other.id}/reactivate").status_code == 303
    with factory() as s:
        after = s.get(User, other.id)
        assert after is not None and after.session_epoch >= epoch + 2
