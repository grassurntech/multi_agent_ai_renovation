"""Issue review (user testing batch 2): boxes, removal reasons and per-unit ignore lists.

- ``issue_evidence``: ``box_x1``, ``box_y1``, ``box_x2``, ``box_y2``, the box around the issue as
  fractions of the image. All nullable: a box is always optional.
- ``issues``: ``removed_reason``, ``removed_note`` and ``removed_at`` (nullable, so issues removed
  before this have none) and ``kept_despite_ignore`` (default false).
- ``units``: ``ignore_categories`` and ``ignore_rooms``, JSON lists, default empty.

Downgrade drops the new columns and what they hold.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from reno_agents.db.base import UtcDateTime

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BOX = ("box_x1", "box_y1", "box_x2", "box_y2")
_EMPTY_LIST = "'[]'"


def upgrade() -> None:
    with op.batch_alter_table("issue_evidence", schema=None) as batch_op:
        for name in _BOX:
            batch_op.add_column(sa.Column(name, sa.Float(), nullable=True))

    with op.batch_alter_table("issues", schema=None) as batch_op:
        batch_op.add_column(sa.Column("removed_reason", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("removed_note", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("removed_at", UtcDateTime(), nullable=True))
        off = sa.false()
        batch_op.add_column(
            sa.Column("kept_despite_ignore", sa.Boolean(), server_default=off, nullable=False)
        )

    with op.batch_alter_table("units", schema=None) as batch_op:
        for name in ("ignore_categories", "ignore_rooms"):
            batch_op.add_column(
                sa.Column(name, sa.JSON(), server_default=sa.text(_EMPTY_LIST), nullable=False)
            )


def downgrade() -> None:
    with op.batch_alter_table("units", schema=None) as batch_op:
        batch_op.drop_column("ignore_rooms")
        batch_op.drop_column("ignore_categories")

    with op.batch_alter_table("issues", schema=None) as batch_op:
        batch_op.drop_column("kept_despite_ignore")
        batch_op.drop_column("removed_at")
        batch_op.drop_column("removed_note")
        batch_op.drop_column("removed_reason")

    with op.batch_alter_table("issue_evidence", schema=None) as batch_op:
        for name in reversed(_BOX):
            batch_op.drop_column(name)
