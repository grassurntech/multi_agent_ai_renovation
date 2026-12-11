"""Task order (user testing batch 4): "must finish before" links between a unit's tasks.

``task_links`` holds one row per pair, the task that must finish first and the one that waits for
it, unique per pair. Downgrade drops the table; the tasks stay.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-11 22:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from reno_agents.db.base import UtcDateTime

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id(name: str, *, nullable: bool = False) -> sa.Column[str]:
    return sa.Column(name, sa.String(length=36), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "task_links",
        _id("id"),
        _id("unit_id"),
        _id("before_task_id"),
        _id("after_task_id"),
        _id("created_by", nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["units.id"], name=op.f("fk_task_links_unit_id_units")
        ),
        sa.ForeignKeyConstraint(
            ["before_task_id"], ["tasks.id"], name=op.f("fk_task_links_before_task_id_tasks")
        ),
        sa.ForeignKeyConstraint(
            ["after_task_id"], ["tasks.id"], name=op.f("fk_task_links_after_task_id_tasks")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_task_links_created_by_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_links")),
        sa.UniqueConstraint(
            "before_task_id",
            "after_task_id",
            name=op.f("uq_task_links_before_task_id_after_task_id"),
        ),
    )
    with op.batch_alter_table("task_links", schema=None) as batch_op:
        for column in ("unit_id", "before_task_id", "after_task_id", "created_by"):
            batch_op.create_index(batch_op.f(f"ix_task_links_{column}"), [column], unique=False)


def downgrade() -> None:
    op.drop_table("task_links")
