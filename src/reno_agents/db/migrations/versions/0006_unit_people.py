"""A field inspector and a QA reviewer on each unit.

- ``units``: ``inspector_user_id`` and ``qa_user_id``, both optional, referencing ``users``.

Nothing is backfilled: the units start with nobody in the new slots. Downgrade drops the columns
and who was assigned.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("inspector_user_id", "qa_user_id")


def upgrade() -> None:
    with op.batch_alter_table("units", schema=None) as batch_op:
        for name in _COLUMNS:
            batch_op.add_column(sa.Column(name, sa.String(length=36), nullable=True))
            batch_op.create_foreign_key(
                batch_op.f(f"fk_units_{name}_users"), "users", [name], ["id"]
            )
            batch_op.create_index(batch_op.f(f"ix_units_{name}"), [name], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("units", schema=None) as batch_op:
        for name in _COLUMNS:
            batch_op.drop_index(batch_op.f(f"ix_units_{name}"))
            batch_op.drop_constraint(batch_op.f(f"fk_units_{name}_users"), type_="foreignkey")
            batch_op.drop_column(name)
