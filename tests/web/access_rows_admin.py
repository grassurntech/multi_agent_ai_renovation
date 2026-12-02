"""Access-matrix rows for ``web/routes/admin.py``: every admin route is admin-only."""

import uuid
from collections.abc import Mapping
from pathlib import Path

from access_matrix import Row, World

from reno_agents.db.models import Outbox, ReferenceUpload, User
from reno_agents.services.users import create_user

ADMIN = frozenset({"admin"})
SAMPLE_LABOR = Path(__file__).resolve().parents[2] / "data" / "sample" / "labor_rates.csv"
LONG_PASSWORD = "a long enough password"


def _target_user(world: World, _user: User | None) -> Mapping[str, str]:
    with world.factory() as s:
        other = create_user(
            s,
            email=f"target-{uuid.uuid4().hex[:8]}@example.com",
            display_name="Target",
            roles=["pm"],
            password=LONG_PASSWORD,
        )
        s.commit()
        return {"user_id": other.id}


def _inactive_upload(world: World, _user: User | None) -> Mapping[str, str]:
    text = SAMPLE_LABOR.read_text()
    with world.factory() as s:
        row = ReferenceUpload(
            kind="labor",
            content=text,
            sha256="0" * 64,
            row_count=text.count("\n") - 1,
            active=False,
        )
        s.add(row)
        s.commit()
        return {"upload_id": row.id}


def _failed_message(world: World, _user: User | None) -> Mapping[str, str]:
    with world.factory() as s:
        row = Outbox(to=["pm@example.com"], subject="Matrix", body="b", status="failed", attempts=5)
        s.add(row)
        s.commit()
        return {"outbox_id": row.id}


ROWS: list[Row] = [
    Row("GET", "/admin/users", ADMIN, ok=frozenset({200})),
    Row(
        "POST",
        "/admin/users",
        ADMIN,
        data={
            "email": "matrix-new@example.com",
            "display_name": "Matrix New",
            "roles": "pm",
            "password": LONG_PASSWORD,
        },
    ),
    Row(
        "POST",
        "/admin/users/{user_id}/roles",
        ADMIN,
        data={"roles": "leasing"},
        params=_target_user,
    ),
    Row("POST", "/admin/users/{user_id}/deactivate", ADMIN, params=_target_user),
    Row("POST", "/admin/users/{user_id}/reactivate", ADMIN, params=_target_user),
    Row(
        "POST",
        "/admin/users/{user_id}/password",
        ADMIN,
        data={"password": "another long password"},
        params=_target_user,
    ),
    Row("GET", "/admin/settings", ADMIN, ok=frozenset({200})),
    Row("GET", "/admin/reference", ADMIN, ok=frozenset({200})),
    # The matrix posts urlencoded fields, so there's no file: the page re-renders with "Choose
    # a CSV file" (422). A real multipart upload is covered in test_admin.py.
    Row(
        "POST",
        "/admin/reference/{kind}",
        ADMIN,
        ok=frozenset({422}),
        params=lambda _w, _u: {"kind": "labor"},
    ),
    Row(
        "POST",
        "/admin/reference/uploads/{upload_id}/activate",
        ADMIN,
        params=_inactive_upload,
    ),
    Row("GET", "/admin/outbox", ADMIN, ok=frozenset({200})),
    Row("POST", "/admin/outbox/retry-all", ADMIN),
    Row("POST", "/admin/outbox/{outbox_id}/retry", ADMIN, params=_failed_message),
]
