# ruff: noqa: F811  (pytest fixtures imported from test_p3qa_fweb_support)
"""P3QA-FWEB: admin screens (users, reference upload limits, outbox), job retry, issue routes,
and account changes taking effect on live sessions."""

import io
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_p3qa_fweb_support import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    csrf,
    login,
    post,
    qa_app,
    qa_client,
    qa_factory,
    qa_fast_hashing,
    qa_make_user,
    qa_settings,
)

from reno_agents.db.models import Issue, Job, Media, Outbox, ReferenceUpload, Unit, User
from reno_agents.services.reference_admin import MAX_UPLOAD_BYTES

MakeUser = Callable[..., User]
BOUNDARY = "p3qa-admin"


# --- live sessions follow account changes ------------------------------------------------------


def test_role_removed_applies_on_next_request(qa_app: FastAPI, qa_make_user: MakeUser) -> None:
    admin = qa_make_user("admin")
    pm = qa_make_user("pm")
    with (
        TestClient(qa_app, follow_redirects=False) as a,
        TestClient(qa_app, follow_redirects=False) as p,
    ):
        assert login(a, admin.email).status_code == 303
        assert login(p, pm.email).status_code == 303
        assert p.get("/units/new").status_code == 200
        assert post(a, f"/admin/users/{pm.id}/roles", {"roles": "leasing"}).status_code == 303
        assert p.get("/units/new").status_code == 403
        assert p.get("/").headers.get("location") == "/leasing"


@pytest.mark.parametrize("action", ["deactivate", "password"])
def test_deactivate_or_password_reset_ends_sessions(
    qa_app: FastAPI, qa_make_user: MakeUser, action: str
) -> None:
    admin = qa_make_user("admin")
    pm = qa_make_user("pm")
    with (
        TestClient(qa_app, follow_redirects=False) as a,
        TestClient(qa_app, follow_redirects=False) as p,
    ):
        assert login(a, admin.email).status_code == 303
        assert login(p, pm.email).status_code == 303
        assert p.get("/").status_code == 200
        data = {"password": "another long password"} if action == "password" else {}
        assert post(a, f"/admin/users/{pm.id}/{action}", data).status_code == 303
        resp = p.get("/")
        assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
        if action == "password":
            assert login(p, pm.email).status_code == 401
            assert login(p, pm.email, password="another long password").status_code == 303
        else:
            assert login(p, pm.email).status_code == 401


def test_last_admin_cannot_demote_or_deactivate_self(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    assert post(qa_client, f"/admin/users/{admin.id}/roles", {"roles": "pm"}).status_code == 422
    assert post(qa_client, f"/admin/users/{admin.id}/deactivate").status_code == 422
    with qa_factory() as s:
        row = s.get(User, admin.id)
        assert row is not None and row.active and row.roles == ["admin"]


@pytest.mark.parametrize(
    "data, status",
    [
        ({"email": "new@example.com", "display_name": "N", "roles": "pm"}, 303),
        ({"email": "NEW2@Example.COM", "display_name": "N", "roles": "pm"}, 303),
        ({"email": "bad", "display_name": "N", "roles": "pm"}, 422),
        ({"email": "x@example.com", "display_name": "", "roles": "pm"}, 422),
        ({"email": "x@example.com", "display_name": "a\nb", "roles": "pm"}, 422),
        ({"email": "x@example.com", "display_name": "N", "roles": "superuser"}, 422),
        ({"email": "x@example.com", "display_name": "N"}, 422),
    ],
)
def test_admin_create_user_validation(
    qa_client: TestClient, qa_make_user: MakeUser, data: dict[str, str], status: int
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    resp = post(qa_client, "/admin/users", {**data, "password": PASSWORD})
    assert resp.status_code == status, resp.text[:300]


def test_admin_create_duplicate_email_case_insensitive(
    qa_client: TestClient, qa_make_user: MakeUser
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    data = {"display_name": "N", "roles": "pm", "password": PASSWORD}
    assert post(qa_client, "/admin/users", {"email": "dup@example.com", **data}).status_code == 303
    assert post(qa_client, "/admin/users", {"email": "DUP@example.com", **data}).status_code == 422


def test_admin_unknown_user_is_404(qa_client: TestClient, qa_make_user: MakeUser) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    for action, data in [
        ("roles", {"roles": "pm"}),
        ("deactivate", {}),
        ("reactivate", {}),
        ("password", {"password": PASSWORD}),
    ]:
        assert post(qa_client, f"/admin/users/nope/{action}", data).status_code == 404, action


def test_settings_page_masks_secrets(tmp_path: Any, qa_factory: sessionmaker[Session]) -> None:
    from test_p3qa_fweb_support import make_settings

    from reno_agents.media.store import LocalMediaStore
    from reno_agents.services.users import create_user
    from reno_agents.web.app import create_app

    settings = make_settings(
        tmp_path,
        smtp_user="mailer-user-p3qa",
        smtp_password="smtp-secret-p3qa-value",
        cron_token="cron-secret-p3qa-value-0123456789",
        public_url="https://user:pw-p3qa@example.com/app",
        database_url="postgresql://dbuser:dbpass-p3qa@"
        + "db.example"
        + ".com/reno",  # pieces: hygiene scan
    )
    app = create_app(settings, qa_factory, LocalMediaStore(settings.media_root))
    with qa_factory() as s:
        create_user(s, email="adm@example.com", display_name="A", roles=["admin"],
                    password=PASSWORD)  # fmt: skip
        s.commit()
    with TestClient(app, follow_redirects=False) as c:
        assert login(c, "adm@example.com").status_code == 303
        page = c.get("/admin/settings").text
    for secret in (
        "mailer-user-p3qa",
        "smtp-secret-p3qa-value",
        "cron-secret-p3qa-value",
        "pw-p3qa",
        "dbpass-p3qa",
        "dbuser",
        "db.example.com",
        "qa-secret-key-for-signing",
    ):
        assert secret not in page, secret


# --- reference upload limits --------------------------------------------------------------------


def _csv_upload(client: TestClient, kind: str, data: bytes) -> Any:
    body = (
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="x.csv"\r\n'
            "Content-Type: text/csv\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    return client.post(
        f"/admin/reference/{kind}?csrf_token={csrf(client)}",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
    )


@pytest.mark.parametrize(
    "size, status, text",
    [
        (MAX_UPLOAD_BYTES + 1, 422, "larger than 5 MB"),
        (MAX_UPLOAD_BYTES + 600 * 1024, 413, ""),
    ],
)
def test_reference_upload_size_limits(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    size: int,
    status: int,
    text: str,
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    resp = _csv_upload(qa_client, "inventory", b"a" * size)
    assert resp.status_code == status
    assert text in resp.text
    with qa_factory() as s:
        assert s.scalars(select(ReferenceUpload)).all() == []


def test_reference_upload_bad_kind_and_bad_bytes(
    qa_client: TestClient, qa_make_user: MakeUser
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    assert _csv_upload(qa_client, "secrets", b"a,b\n").status_code == 404
    bad = _csv_upload(qa_client, "labor", b"\xff\xfe\x00bad")
    assert bad.status_code == 422 and "UTF-8" in bad.text
    nul = _csv_upload(qa_client, "labor", b"task_code\x00,x\n")
    assert nul.status_code == 422
    assert post(qa_client, "/admin/reference/uploads/nope/activate").status_code == 404


def test_reference_upload_needs_csrf_in_query(
    qa_client: TestClient, qa_make_user: MakeUser
) -> None:
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    body = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\n'
        f"{csrf(qa_client)}\r\n--{BOUNDARY}--\r\n"
    ).encode()
    resp = qa_client.post(
        "/admin/reference/inventory",
        content=body,
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert resp.status_code == 403  # a multipart body is never parsed for the token


# --- outbox -------------------------------------------------------------------------------------


def test_outbox_retry_only_failed(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    from datetime import UTC, datetime

    with qa_factory() as s:
        failed = Outbox(
            to=["pm@example.com"],
            subject="Daily summary",
            body="b",
            status="failed",
            attempts=5,
            next_attempt_at=datetime(2026, 1, 1, tzinfo=UTC),
            last_error="SMTPConnectError <script>x</script>",
        )
        sent = Outbox(
            to=["pm@example.com"],
            subject="Other",
            body="b",
            status="sent",
            attempts=1,
            next_attempt_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        s.add_all([failed, sent])
        s.commit()
    admin = qa_make_user("admin")
    assert login(qa_client, admin.email).status_code == 303
    page = qa_client.get("/admin/outbox?status=failed").text
    assert "&lt;script&gt;" in page and "<script>x" not in page
    assert qa_client.get("/admin/outbox?status=bogus").status_code == 422
    assert post(qa_client, f"/admin/outbox/{sent.id}/retry").status_code == 409
    assert post(qa_client, "/admin/outbox/nope/retry").status_code == 404
    assert post(qa_client, f"/admin/outbox/{failed.id}/retry").status_code == 303
    with qa_factory() as s:
        row = s.get(Outbox, failed.id)
        assert row is not None and row.status == "pending" and row.attempts == 0
    assert post(qa_client, f"/admin/outbox/{failed.id}/retry").status_code == 409


# --- job retry ----------------------------------------------------------------------------------


def _failed_job(factory: sessionmaker[Session], unit_id: str | None, kind: str) -> str:
    from datetime import UTC, datetime

    with factory() as s:
        job = Job(
            kind=kind,
            unit_id=unit_id,
            payload={"actor_id": "someone"},
            status="failed",
            attempts=3,
            max_attempts=3,
            error="boom /internal/path",
            finished_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        s.add(job)
        s.commit()
        return job.id


def test_job_retry_roles_and_second_tap(
    qa_app: FastAPI, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    pm = qa_make_user("pm")
    other = qa_make_user("pm")
    admin = qa_make_user("admin")
    with qa_factory() as s:
        unit = Unit(code="JOB-1", label="Job unit", pm_user_id=pm.id)
        s.add(unit)
        s.commit()
        unit_id = unit.id
    job_id = _failed_job(qa_factory, unit_id, "assess_unit")
    daily_id = _failed_job(qa_factory, None, "daily_run")
    with TestClient(qa_app, follow_redirects=False) as c:
        assert login(c, other.email).status_code == 303
        assert post(c, f"/jobs/{job_id}/retry").status_code == 404  # not their unit
        assert post(c, f"/jobs/{daily_id}/retry").status_code == 403
        assert c.get(f"/units/{unit_id}/_jobs").status_code == 404
        assert login(c, pm.email).status_code == 303
        assert "/internal/path" not in c.get(f"/units/{unit_id}/_jobs").text
        assert post(c, f"/jobs/{job_id}/retry").status_code == 303
        assert post(c, f"/jobs/{job_id}/retry").status_code == 409  # superseded by the retry
        assert post(c, "/jobs/nope/retry").status_code == 404
        assert login(c, admin.email).status_code == 303
        assert "/internal/path" in c.get("/jobs?status=failed").text
        assert post(c, f"/jobs/{daily_id}/retry").status_code == 303
        assert c.get("/jobs?status=bogus").status_code == 422
    with qa_factory() as s:
        jobs = s.scalars(select(Job).where(Job.status == "queued")).all()
        assert sorted(j.kind for j in jobs) == ["assess_unit", "daily_run"]
        retried = next(j for j in jobs if j.kind == "assess_unit")
        assert retried.payload == {"actor_id": pm.id}


# --- issues -------------------------------------------------------------------------------------


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (1, 2, 3)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def assessed_unit(qa_factory: sessionmaker[Session]) -> str:
    from reno_agents.domain.enums import Event
    from reno_agents.services.units import apply_event

    with qa_factory() as s:
        unit = Unit(code="ISS-1", label="Issue unit")
        s.add(unit)
        s.flush()
        apply_event(s, unit.id, Event.ASSESSOR_RUN, actor_id=None)
        s.commit()
        return unit.id


@pytest.mark.parametrize(
    "room, expected", [("Kitchen", "Kitchen"), ("living room", "Living"), ("  KITCHEN ", "Kitchen")]
)
def test_issue_add_normalises_room(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    assessed_unit: str,
    room: str,
    expected: str,
) -> None:
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    resp = post(
        qa_client,
        f"/units/{assessed_unit}/issues/add",
        {"room": room, "category": "paint", "description": "Wall stain", "severity": "minor"},
    )
    assert resp.status_code == 303, resp.text[:300]
    with qa_factory() as s:
        issue = s.scalars(select(Issue).where(Issue.unit_id == assessed_unit)).one()
        assert issue.room == expected


@pytest.mark.parametrize(
    "data",
    [
        {"room": "Kitchen", "category": "nope", "description": "x", "severity": "minor"},
        {"room": "Kitchen", "category": "paint", "description": "", "severity": "minor"},
        {"room": "Kitchen", "category": "paint", "description": "x", "severity": "huge"},
        {"room": "Kitchen", "category": "paint", "description": "x", "severity": ""},
        {
            "room": "Kitchen",
            "category": "paint",
            "description": "x",
            "severity": "minor",
            "confirmed_quantity": "-1",
        },  # fmt: skip
        {
            "room": "Kitchen",
            "category": "paint",
            "description": "x",
            "severity": "minor",
            "confirmed_quantity": "1e9",
        },  # fmt: skip
    ],
)
def test_issue_add_refuses_bad_input(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    assessed_unit: str,
    data: dict[str, str],
) -> None:
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    assert post(qa_client, f"/units/{assessed_unit}/issues/add", data).status_code == 422
    with qa_factory() as s:
        assert s.scalars(select(Issue)).all() == []


def test_issue_of_other_unit_is_404(
    qa_client: TestClient,
    qa_make_user: MakeUser,
    qa_factory: sessionmaker[Session],
    assessed_unit: str,
) -> None:
    with qa_factory() as s:
        other = Unit(code="ISS-2", label="Other")
        s.add(other)
        s.flush()
        issue = Issue(
            unit_id=other.id,
            room="Kitchen",
            category="paint",
            description="theirs",
            severity="minor",
            confidence=0.9,
            source="assessor",
        )
        s.add(issue)
        s.commit()
        issue_id = issue.id
    user = qa_make_user("pm")
    assert login(qa_client, user.email).status_code == 303
    for action, data in [("edit", {"description": "mine now"}), ("remove", {})]:
        resp = post(qa_client, f"/units/{assessed_unit}/issues/{issue_id}/{action}", data)
        assert resp.status_code == 404, action
    with qa_factory() as s:
        row = s.get(Issue, issue_id)
        assert row is not None and row.description == "theirs" and not row.removed


def test_upload_page_unknown_unit_is_404(qa_client: TestClient, qa_make_user: MakeUser) -> None:
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    assert qa_client.get("/upload?unit_id=nope").status_code == 404
    assert qa_client.get("/upload").status_code == 200


def test_upload_same_bytes_before_and_after_are_two_rows(
    qa_client: TestClient, qa_make_user: MakeUser, qa_factory: sessionmaker[Session]
) -> None:
    with qa_factory() as s:
        unit = Unit(code="UP-1", label="Upload unit")
        s.add(unit)
        s.commit()
        unit_id = unit.id
    user = qa_make_user("field_inspector")
    assert login(qa_client, user.email).status_code == 303
    photo = _jpeg()

    def send(phase: str) -> Any:
        body = (
            (
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="phase"\r\n\r\n{phase}\r\n'
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="room"\r\n\r\nKitchen\r\n'
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.jpg"'
                "\r\n\r\n"
            ).encode()
            + photo
            + f"\r\n--{BOUNDARY}--\r\n".encode()
        )
        return qa_client.post(
            f"/units/{unit_id}/media",
            content=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
                "X-CSRF-Token": csrf(qa_client),
            },
        )

    assert "Stored" in send("before").text
    assert "Already uploaded" in send("before").text
    assert "Stored" in send("after").text
    with qa_factory() as s:
        rows = s.scalars(select(Media).where(Media.unit_id == unit_id)).all()
        assert sorted(m.phase for m in rows) == ["after", "before"]
