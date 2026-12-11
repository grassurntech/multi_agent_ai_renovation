"""Vendors and commissions (user testing batch 4).

- ``vendors``: a company-wide list, unique by case-folded name.
- ``commissions``: one vendor, a unit and a quote, with the plan cost it was measured against, its
  state, the asset manager's approval if it needed one, the version it replaces, what it adds to
  the budget and what had been invoiced if it was cancelled.
- ``commission_tasks``: the tasks a commission covers, each with what was left of its plan then.
- ``cost_entries.commission_id``: set on a vendor's invoice.

Downgrade drops the tables and the column; recorded costs stay, without their commission.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-11 18:00:00.000000
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from reno_agents.db.base import UtcDateTime

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _decimal() -> sa.types.TypeEngine[Any]:
    # The app's decimal columns: fixed-point text on SQLite, Numeric(18, 6) elsewhere.
    return sa.Numeric(18, 6).with_variant(sa.String(length=40), "sqlite")


def _id(name: str, *, nullable: bool = False) -> sa.Column[str]:
    return sa.Column(name, sa.String(length=36), nullable=nullable)


def _fk(table: str, column: str, target: str) -> sa.ForeignKeyConstraint:
    name = op.f(f"fk_{table}_{column}_{target}")
    return sa.ForeignKeyConstraint([column], [f"{target}.id"], name=name)


def _text(name: str) -> sa.Column[str]:
    return sa.Column(name, sa.String(), server_default=sa.text("''"), nullable=False)


def _index(table: str, *columns: str) -> None:
    with op.batch_alter_table(table, schema=None) as batch_op:
        for column in columns:
            batch_op.create_index(batch_op.f(f"ix_{table}_{column}"), [column], unique=False)


def upgrade() -> None:
    op.create_table(
        "vendors",
        _id("id"),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("name_key", sa.String(), nullable=False),
        sa.Column("trades", sa.JSON(), nullable=False),
        _text("contact_name"),
        _text("phone"),
        _text("email"),
        _text("note"),
        sa.Column("active", sa.Boolean(), nullable=False),
        _id("created_by", nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        _fk("vendors", "created_by", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_vendors")),
        sa.UniqueConstraint("name_key", name=op.f("uq_vendors_name_key")),
    )
    _index("vendors", "created_by")

    op.create_table(
        "commissions",
        _id("id"),
        _id("unit_id"),
        _id("vendor_id"),
        sa.Column("quote", _decimal(), nullable=False),
        sa.Column("plan_cost", _decimal(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        _id("approval_id", nullable=True),
        _id("replaces_id", nullable=True),
        sa.Column("budget_raise", _decimal(), nullable=False),
        sa.Column("invoiced_at_cancel", _decimal(), nullable=True),
        _id("created_by", nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        _id("decided_by", nullable=True),
        sa.Column("decided_at", UtcDateTime(), nullable=True),
        _fk("commissions", "unit_id", "units"),
        _fk("commissions", "vendor_id", "vendors"),
        _fk("commissions", "approval_id", "approvals"),
        _fk("commissions", "replaces_id", "commissions"),
        _fk("commissions", "created_by", "users"),
        _fk("commissions", "decided_by", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_commissions")),
    )
    _index(
        "commissions",
        "unit_id",
        "vendor_id",
        "approval_id",
        "replaces_id",
        "created_by",
        "decided_by",
    )

    op.create_table(
        "commission_tasks",
        _id("commission_id"),
        _id("task_id"),
        sa.Column("weight", _decimal(), nullable=False),
        _fk("commission_tasks", "commission_id", "commissions"),
        _fk("commission_tasks", "task_id", "tasks"),
        sa.PrimaryKeyConstraint("commission_id", "task_id", name=op.f("pk_commission_tasks")),
    )
    _index("commission_tasks", "commission_id", "task_id")

    with op.batch_alter_table("cost_entries", schema=None) as batch_op:
        batch_op.add_column(sa.Column("commission_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(
            batch_op.f("fk_cost_entries_commission_id_commissions"),
            "commissions",
            ["commission_id"],
            ["id"],
        )
        batch_op.create_index(
            batch_op.f("ix_cost_entries_commission_id"), ["commission_id"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("cost_entries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_cost_entries_commission_id"))
        batch_op.drop_constraint(
            batch_op.f("fk_cost_entries_commission_id_commissions"), type_="foreignkey"
        )
        batch_op.drop_column("commission_id")
    op.drop_table("commission_tasks")
    op.drop_table("commissions")
    op.drop_table("vendors")
