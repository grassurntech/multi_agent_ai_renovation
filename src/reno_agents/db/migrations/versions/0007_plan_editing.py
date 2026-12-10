"""Editing the plan (user testing batch 3): two ways to price a line, edit history and a budget.

- ``scope_lines``: ``supply_install`` (default false) and ``si_price`` (one price for materials and
  labor); ``labor_rate``, the rate the line is priced at, and ``labor_rate_overridden``;
  ``source`` (``planner`` or ``manual``); ``planner_original``, the Planner's first values of the
  editable fields; ``edited_by`` and ``edited_at``, set once anyone changes the line.
- ``units``: ``budget``, optional.
- ``approvals``: ``budget``, the unit's budget when the scope was submitted.

Existing lines become ``planner`` lines nobody has touched, with no first values. Downgrade drops
the new columns and what they hold.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09 12:00:00.000000
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LINE_COLUMNS = (
    "supply_install",
    "si_price",
    "labor_rate",
    "labor_rate_overridden",
    "source",
    "planner_original",
    "edited_by",
    "edited_at",
)


def _decimal() -> sa.types.TypeEngine[Any]:
    # The app's decimal columns: fixed-point text on SQLite, Numeric(18, 6) elsewhere.
    return sa.Numeric(18, 6).with_variant(sa.String(length=40), "sqlite")


def upgrade() -> None:
    with op.batch_alter_table("units", schema=None) as batch_op:
        batch_op.add_column(sa.Column("budget", _decimal(), nullable=True))

    with op.batch_alter_table("approvals", schema=None) as batch_op:
        batch_op.add_column(sa.Column("budget", _decimal(), nullable=True))

    with op.batch_alter_table("scope_lines", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("supply_install", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch_op.add_column(sa.Column("si_price", _decimal(), nullable=True))
        batch_op.add_column(sa.Column("labor_rate", _decimal(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "labor_rate_overridden", sa.Boolean(), server_default=sa.false(), nullable=False
            )
        )
        batch_op.add_column(
            sa.Column("source", sa.String(), server_default=sa.text("'planner'"), nullable=False)
        )
        batch_op.add_column(sa.Column("planner_original", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("edited_by", sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_foreign_key(
            batch_op.f("fk_scope_lines_edited_by_users"), "users", ["edited_by"], ["id"]
        )
        batch_op.create_index(batch_op.f("ix_scope_lines_edited_by"), ["edited_by"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("scope_lines", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_scope_lines_edited_by"))
        batch_op.drop_constraint(batch_op.f("fk_scope_lines_edited_by_users"), type_="foreignkey")
        for name in reversed(_LINE_COLUMNS):
            batch_op.drop_column(name)

    with op.batch_alter_table("approvals", schema=None) as batch_op:
        batch_op.drop_column("budget")

    with op.batch_alter_table("units", schema=None) as batch_op:
        batch_op.drop_column("budget")
