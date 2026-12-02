"""Phase 3: auth columns, job heartbeat, scope-line room, outbox, activity, reference uploads.

- ``users``: ``failed_logins``, ``locked_until``, ``session_epoch`` (login lockout, sessions).
- ``jobs``: ``heartbeat_at`` (TD-006).
- ``issues.room``: stored rooms mapped onto intake's fixed room list (TD-017).
- ``scope_lines.room``: new, back-filled from the line's issue (TD-014).
- ``media``: unique ``(unit_id, sha256)`` becomes ``(unit_id, sha256, phase)``.
- New tables ``outbox``, ``activity`` and ``reference_uploads``.

Downgrade drops the new columns and tables. It cannot restore free-text issue rooms. It refuses,
before changing anything, while one unit holds the same media bytes in two phases.

Online only: the room normalisation reads rows, so ``alembic upgrade --sql`` stops at 0003.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from reno_agents.db.base import UtcDateTime

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A frozen copy of ``media.intake.normalize_room`` as of this migration. Migrations never import
# app code that may change later.
_ROOMS = (
    "Kitchen", "Bath 1", "Bath 2", "Bedroom 1", "Bedroom 2", "Bedroom 3",
    "Living", "Entry", "Exterior", "Other",
)  # fmt: skip
_ROOM_MAX_CHARS = 40
_OUTBOX_WHERE = "dedupe_key IS NOT NULL"
_ACTIVE_WHERE = "active"


def _normalize_room(room: str | None) -> str:
    label = " ".join((room or "").strip()[:_ROOM_MAX_CHARS].split())
    if not label:
        return "Other"  # issues.room is NOT NULL
    key = label.casefold()
    candidates = [key, key.removesuffix(" room")] if key.endswith(" room") else [key]
    for candidate in candidates:
        for known in _ROOMS:
            if candidate == known.casefold():
                return known
    return "Other"


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("migration 0003 normalises stored rooms and must run online (no --sql)")
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("failed_logins", sa.Integer(), server_default=sa.text("0"), nullable=False)
        )
        batch_op.add_column(sa.Column("locked_until", UtcDateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("session_epoch", sa.Integer(), server_default=sa.text("0"), nullable=False)
        )

    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("heartbeat_at", UtcDateTime(), nullable=True))

    bind = op.get_bind()
    issues = sa.table("issues", sa.column("id", sa.String()), sa.column("room", sa.String()))
    for issue_id, room in bind.execute(sa.select(issues.c.id, issues.c.room)).all():
        mapped = _normalize_room(room)
        if mapped != room:
            bind.execute(issues.update().where(issues.c.id == issue_id).values(room=mapped))

    with op.batch_alter_table("scope_lines", schema=None) as batch_op:
        batch_op.add_column(sa.Column("room", sa.String(), nullable=True))
    op.execute(
        "UPDATE scope_lines SET room = "
        "(SELECT issues.room FROM issues WHERE issues.id = scope_lines.issue_id) "
        "WHERE issue_id IS NOT NULL"
    )

    with op.batch_alter_table("media", schema=None) as batch_op:
        batch_op.drop_constraint("uq_media_unit_id_sha256", type_="unique")
        batch_op.create_unique_constraint(
            "uq_media_unit_id_sha256_phase", ["unit_id", "sha256", "phase"]
        )

    op.create_table(
        "outbox",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("to", sa.JSON(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", UtcDateTime(), nullable=False),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("sent_at", UtcDateTime(), nullable=True),
        sa.Column("dedupe_key", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox")),
    )
    with op.batch_alter_table("outbox", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_outbox_status"), ["status"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_outbox_next_attempt_at"), ["next_attempt_at"], unique=False
        )
        batch_op.create_index(
            "uq_outbox_dedupe_key",
            ["dedupe_key"],
            unique=True,
            sqlite_where=sa.text(_OUTBOX_WHERE),
            postgresql_where=sa.text(_OUTBOX_WHERE),
        )

    op.create_table(
        "activity",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("actor_user_id", sa.String(length=36), nullable=True),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name=op.f("fk_activity_actor_user_id_users")
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_activity_unit_id_units")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_activity")),
    )
    with op.batch_alter_table("activity", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_activity_actor_user_id"), ["actor_user_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_activity_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "reference_uploads",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("uploaded_by", sa.String(length=36), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["uploaded_by"], ["users.id"], name=op.f("fk_reference_uploads_uploaded_by_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reference_uploads")),
    )
    with op.batch_alter_table("reference_uploads", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_reference_uploads_uploaded_by"), ["uploaded_by"], unique=False
        )
        batch_op.create_index(
            "uq_reference_uploads_kind_active",
            ["kind"],
            unique=True,
            sqlite_where=sa.text(_ACTIVE_WHERE),
            postgresql_where=sa.text(_ACTIVE_WHERE),
        )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("migration 0003 checks stored media and must run online (no --sql)")
    # Check first: on SQLite DDL isn't transactional, so a failure half-way leaves a broken schema.
    duplicates = op.get_bind().execute(
        sa.text("SELECT 1 FROM media GROUP BY unit_id, sha256 HAVING count(*) > 1 LIMIT 1")
    )
    if duplicates.first() is not None:
        raise RuntimeError(
            "cannot downgrade 0003: some units hold the same media bytes in two phases, which "
            "0002's unique (unit_id, sha256) forbids; remove the duplicate rows first"
        )

    with op.batch_alter_table("media", schema=None) as batch_op:
        batch_op.drop_constraint("uq_media_unit_id_sha256_phase", type_="unique")
        batch_op.create_unique_constraint("uq_media_unit_id_sha256", ["unit_id", "sha256"])

    op.drop_table("reference_uploads")
    op.drop_table("activity")
    op.drop_table("outbox")

    with op.batch_alter_table("scope_lines", schema=None) as batch_op:
        batch_op.drop_column("room")

    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.drop_column("heartbeat_at")

    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("session_epoch")
        batch_op.drop_column("locked_until")
        batch_op.drop_column("failed_logins")
