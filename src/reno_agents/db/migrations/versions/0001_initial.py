"""Initial schema.

Revision ID: 0001
Revises:
Create Date: 2026-11-27 15:05:47.104606
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from reno_agents.db.base import DecimalType, UtcDateTime

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "daily_summaries",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("run_date", sa.Date(), nullable=False),
        sa.Column("highlights", sa.String(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_daily_summaries")),
        sa.UniqueConstraint("run_date", name=op.f("uq_daily_summaries_run_date")),
    )
    op.create_table(
        "locks",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("holder", sa.String(), nullable=False),
        sa.Column("expires_at", UtcDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_locks")),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=False),
        sa.Column("roles", sa.JSON(), nullable=False),
        sa.Column("password_hash", sa.String(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
    )
    op.create_table(
        "units",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("bedrooms", sa.Integer(), nullable=True),
        sa.Column("bathrooms", DecimalType(), nullable=True),
        sa.Column("sq_ft", sa.Integer(), nullable=True),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("pm_user_id", sa.String(length=36), nullable=True),
        sa.Column("approved_on", sa.Date(), nullable=True),
        sa.Column("completed_on", sa.Date(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["pm_user_id"], ["users.id"], name=op.f("fk_units_pm_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_units")),
        sa.UniqueConstraint("code", name=op.f("uq_units_code")),
    )
    with op.batch_alter_table("units", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_units_pm_user_id"), ["pm_user_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_units_stage"), ["stage"], unique=False)

    op.create_table(
        "approvals",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("total", DecimalType(), nullable=False),
        sa.Column("original_total", DecimalType(), nullable=True),
        sa.Column("requested_by", sa.String(length=36), nullable=True),
        sa.Column("decided_by", sa.String(length=36), nullable=True),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("decided_at", UtcDateTime(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["decided_by"], ["users.id"], name=op.f("fk_approvals_decided_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["requested_by"], ["users.id"], name=op.f("fk_approvals_requested_by_users")
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_approvals_unit_id_units")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approvals")),
    )
    with op.batch_alter_table("approvals", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_approvals_decided_by"), ["decided_by"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_approvals_requested_by"), ["requested_by"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_approvals_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "baselines",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("start_on", sa.Date(), nullable=False),
        sa.Column("planned_finish", sa.Date(), nullable=False),
        sa.Column("approved_budget", DecimalType(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_baselines_unit_id_units")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_baselines")),
        sa.UniqueConstraint("unit_id", "version", name=op.f("uq_baselines_unit_id_version")),
    )
    with op.batch_alter_table("baselines", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_baselines_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "escalations_sent",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("magnitude", DecimalType(), nullable=False),
        sa.Column("sent_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["units.id"], name=op.f("fk_escalations_sent_unit_id_units")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_escalations_sent")),
        sa.UniqueConstraint(
            "unit_id", "kind", "key", name=op.f("uq_escalations_sent_unit_id_kind_key")
        ),
    )
    with op.batch_alter_table("escalations_sent", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_escalations_sent_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "issues",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("room", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=False),
        sa.Column("severity", sa.String(), nullable=False),
        sa.Column("est_quantity", DecimalType(), nullable=True),
        sa.Column("quantity_unit", sa.String(), nullable=True),
        sa.Column("confirmed_quantity", DecimalType(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("needs_review", sa.Boolean(), nullable=False),
        sa.Column("removed", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("edited_by", sa.String(length=36), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["edited_by"], ["users.id"], name=op.f("fk_issues_edited_by_users")
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_issues_unit_id_units")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_issues")),
    )
    with op.batch_alter_table("issues", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_issues_edited_by"), ["edited_by"], unique=False)
        batch_op.create_index(batch_op.f("ix_issues_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "jobs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("run_after", UtcDateTime(), nullable=False),
        sa.Column("locked_by", sa.String(), nullable=True),
        sa.Column("locked_at", UtcDateTime(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("finished_at", UtcDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_jobs_unit_id_units")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
    )
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_jobs_run_after"), ["run_after"], unique=False)
        batch_op.create_index(batch_op.f("ix_jobs_status"), ["status"], unique=False)
        batch_op.create_index(batch_op.f("ix_jobs_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "media",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("phase", sa.String(), nullable=False),
        sa.Column("room", sa.String(), nullable=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("mime", sa.String(), nullable=False),
        sa.Column("storage_key", sa.String(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("duration_s", DecimalType(), nullable=True),
        sa.Column("uploaded_by", sa.String(length=36), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_media_unit_id_units")),
        sa.ForeignKeyConstraint(
            ["uploaded_by"], ["users.id"], name=op.f("fk_media_uploaded_by_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_media")),
        sa.UniqueConstraint("unit_id", "sha256", name=op.f("uq_media_unit_id_sha256")),
    )
    with op.batch_alter_table("media", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_media_unit_id"), ["unit_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_media_uploaded_by"), ["uploaded_by"], unique=False)

    op.create_table(
        "purchase_orders",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("supplier", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("signed_by", sa.String(length=36), nullable=True),
        sa.Column("signed_at", UtcDateTime(), nullable=True),
        sa.Column("expected_delivery", sa.Date(), nullable=True),
        sa.Column("total", DecimalType(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["signed_by"], ["users.id"], name=op.f("fk_purchase_orders_signed_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["units.id"], name=op.f("fk_purchase_orders_unit_id_units")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_purchase_orders")),
    )
    with op.batch_alter_table("purchase_orders", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_purchase_orders_signed_by"), ["signed_by"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_purchase_orders_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "qa_reports",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("result", sa.String(), nullable=False),
        sa.Column("flags", sa.JSON(), nullable=False),
        sa.Column("scope_pct", DecimalType(), nullable=False),
        sa.Column("photo_pct", DecimalType(), nullable=False),
        sa.Column("budget_pct", DecimalType(), nullable=False),
        sa.Column("timeline_pct", DecimalType(), nullable=False),
        sa.Column("not_verifiable", sa.Integer(), nullable=False),
        sa.Column("photos_not_verifiable", sa.Integer(), nullable=False),
        sa.Column("not_verifiable_line_ids", sa.JSON(), nullable=False),
        sa.Column("budget_spent", DecimalType(), nullable=False),
        sa.Column("budget_approved", DecimalType(), nullable=False),
        sa.Column("planned_finish", sa.Date(), nullable=False),
        sa.Column("actual_finish", sa.Date(), nullable=True),
        sa.Column("line_verdicts", sa.JSON(), nullable=False),
        sa.Column("photo_results", sa.JSON(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("reviewer_id", sa.String(length=36), nullable=True),
        sa.Column("decision", sa.String(), nullable=False),
        sa.Column("review_note", sa.String(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["reviewer_id"], ["users.id"], name=op.f("fk_qa_reports_reviewer_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["units.id"], name=op.f("fk_qa_reports_unit_id_units")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_qa_reports")),
    )
    with op.batch_alter_table("qa_reports", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_qa_reports_reviewer_id"), ["reviewer_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_qa_reports_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "stage_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("from_stage", sa.String(), nullable=False),
        sa.Column("to_stage", sa.String(), nullable=False),
        sa.Column("actor_user_id", sa.String(length=36), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name=op.f("fk_stage_events_actor_user_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["units.id"], name=op.f("fk_stage_events_unit_id_units")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stage_events")),
    )
    with op.batch_alter_table("stage_events", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_stage_events_actor_user_id"), ["actor_user_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_stage_events_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "issue_evidence",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("issue_id", sa.String(length=36), nullable=False),
        sa.Column("media_id", sa.String(length=36), nullable=False),
        sa.Column("ts_s", DecimalType(), nullable=True),
        sa.ForeignKeyConstraint(
            ["issue_id"], ["issues.id"], name=op.f("fk_issue_evidence_issue_id_issues")
        ),
        sa.ForeignKeyConstraint(
            ["media_id"], ["media.id"], name=op.f("fk_issue_evidence_media_id_media")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_issue_evidence")),
    )
    with op.batch_alter_table("issue_evidence", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_issue_evidence_issue_id"), ["issue_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_issue_evidence_media_id"), ["media_id"], unique=False)

    op.create_table(
        "media_frames",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("media_id", sa.String(length=36), nullable=False),
        sa.Column("ts_s", DecimalType(), nullable=False),
        sa.Column("storage_key", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["media_id"], ["media.id"], name=op.f("fk_media_frames_media_id_media")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_media_frames")),
        sa.UniqueConstraint("media_id", "ts_s", name=op.f("uq_media_frames_media_id_ts_s")),
    )
    with op.batch_alter_table("media_frames", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_media_frames_media_id"), ["media_id"], unique=False)

    op.create_table(
        "scope_lines",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("issue_id", sa.String(length=36), nullable=True),
        sa.Column("approval_id", sa.String(length=36), nullable=True),
        sa.Column("tier", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=False),
        sa.Column("task_code", sa.String(), nullable=True),
        sa.Column("substitution_group", sa.String(), nullable=True),
        sa.Column("primary_sku", sa.String(), nullable=True),
        sa.Column("fallback_skus", sa.JSON(), nullable=False),
        sa.Column("fallback_shortfall", sa.Integer(), nullable=False),
        sa.Column("measured_qty", DecimalType(), nullable=False),
        sa.Column("qty_unit", sa.String(), nullable=False),
        sa.Column("purchase_qty", sa.Integer(), nullable=True),
        sa.Column("materials", DecimalType(), nullable=False),
        sa.Column("labor", DecimalType(), nullable=False),
        sa.Column("total", DecimalType(), nullable=False),
        sa.Column("procurement_needed", sa.Boolean(), nullable=False),
        sa.Column("procurement_note", sa.String(), nullable=True),
        sa.Column("pm_estimate", DecimalType(), nullable=True),
        sa.Column("flags", sa.JSON(), nullable=False),
        sa.Column("included", sa.Boolean(), nullable=False),
        sa.Column("installed_sku", sa.String(), nullable=True),
        sa.Column("is_change_request", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["approval_id"], ["approvals.id"], name=op.f("fk_scope_lines_approval_id_approvals")
        ),
        sa.ForeignKeyConstraint(
            ["issue_id"], ["issues.id"], name=op.f("fk_scope_lines_issue_id_issues")
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"], ["units.id"], name=op.f("fk_scope_lines_unit_id_units")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scope_lines")),
    )
    with op.batch_alter_table("scope_lines", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_scope_lines_approval_id"), ["approval_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_scope_lines_issue_id"), ["issue_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_scope_lines_unit_id"), ["unit_id"], unique=False)

    op.create_table(
        "cost_entries",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("scope_line_id", sa.String(length=36), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("amount", DecimalType(), nullable=False),
        sa.Column("invoice_ref", sa.String(), nullable=True),
        sa.Column("entered_by", sa.String(length=36), nullable=True),
        sa.Column("at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["entered_by"], ["users.id"], name=op.f("fk_cost_entries_entered_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["scope_line_id"],
            ["scope_lines.id"],
            name=op.f("fk_cost_entries_scope_line_id_scope_lines"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cost_entries")),
    )
    with op.batch_alter_table("cost_entries", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_cost_entries_entered_by"), ["entered_by"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_cost_entries_scope_line_id"), ["scope_line_id"], unique=False
        )

    op.create_table(
        "po_lines",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("po_id", sa.String(length=36), nullable=False),
        sa.Column("scope_line_id", sa.String(length=36), nullable=False),
        sa.Column("sku", sa.String(), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("unit_cost", DecimalType(), nullable=False),
        sa.Column("amount", DecimalType(), nullable=False),
        sa.ForeignKeyConstraint(
            ["po_id"], ["purchase_orders.id"], name=op.f("fk_po_lines_po_id_purchase_orders")
        ),
        sa.ForeignKeyConstraint(
            ["scope_line_id"],
            ["scope_lines.id"],
            name=op.f("fk_po_lines_scope_line_id_scope_lines"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_po_lines")),
    )
    with op.batch_alter_table("po_lines", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_po_lines_po_id"), ["po_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_po_lines_scope_line_id"), ["scope_line_id"], unique=False
        )

    op.create_table(
        "tasks",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("unit_id", sa.String(length=36), nullable=False),
        sa.Column("scope_line_id", sa.String(length=36), nullable=False),
        sa.Column("trade", sa.String(), nullable=False),
        sa.Column("hours", DecimalType(), nullable=False),
        sa.Column("remaining_hours", DecimalType(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("planned_start", sa.Date(), nullable=False),
        sa.Column("planned_finish", sa.Date(), nullable=False),
        sa.Column("materials_ready", sa.Date(), nullable=True),
        sa.Column("blocked_since", sa.Date(), nullable=True),
        sa.Column("done_on", sa.Date(), nullable=True),
        sa.Column("rework", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["scope_line_id"], ["scope_lines.id"], name=op.f("fk_tasks_scope_line_id_scope_lines")
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["units.id"], name=op.f("fk_tasks_unit_id_units")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tasks")),
    )
    with op.batch_alter_table("tasks", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_tasks_scope_line_id"), ["scope_line_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_tasks_unit_id"), ["unit_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("tasks", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_tasks_unit_id"))
        batch_op.drop_index(batch_op.f("ix_tasks_scope_line_id"))

    op.drop_table("tasks")
    with op.batch_alter_table("po_lines", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_po_lines_scope_line_id"))
        batch_op.drop_index(batch_op.f("ix_po_lines_po_id"))

    op.drop_table("po_lines")
    with op.batch_alter_table("cost_entries", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_cost_entries_scope_line_id"))
        batch_op.drop_index(batch_op.f("ix_cost_entries_entered_by"))

    op.drop_table("cost_entries")
    with op.batch_alter_table("scope_lines", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_scope_lines_unit_id"))
        batch_op.drop_index(batch_op.f("ix_scope_lines_issue_id"))
        batch_op.drop_index(batch_op.f("ix_scope_lines_approval_id"))

    op.drop_table("scope_lines")
    with op.batch_alter_table("media_frames", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_media_frames_media_id"))

    op.drop_table("media_frames")
    with op.batch_alter_table("issue_evidence", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_issue_evidence_media_id"))
        batch_op.drop_index(batch_op.f("ix_issue_evidence_issue_id"))

    op.drop_table("issue_evidence")
    with op.batch_alter_table("stage_events", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_stage_events_unit_id"))
        batch_op.drop_index(batch_op.f("ix_stage_events_actor_user_id"))

    op.drop_table("stage_events")
    with op.batch_alter_table("qa_reports", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_qa_reports_unit_id"))
        batch_op.drop_index(batch_op.f("ix_qa_reports_reviewer_id"))

    op.drop_table("qa_reports")
    with op.batch_alter_table("purchase_orders", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_purchase_orders_unit_id"))
        batch_op.drop_index(batch_op.f("ix_purchase_orders_signed_by"))

    op.drop_table("purchase_orders")
    with op.batch_alter_table("media", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_media_uploaded_by"))
        batch_op.drop_index(batch_op.f("ix_media_unit_id"))

    op.drop_table("media")
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_jobs_unit_id"))
        batch_op.drop_index(batch_op.f("ix_jobs_status"))
        batch_op.drop_index(batch_op.f("ix_jobs_run_after"))

    op.drop_table("jobs")
    with op.batch_alter_table("issues", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_issues_unit_id"))
        batch_op.drop_index(batch_op.f("ix_issues_edited_by"))

    op.drop_table("issues")
    with op.batch_alter_table("escalations_sent", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_escalations_sent_unit_id"))

    op.drop_table("escalations_sent")
    with op.batch_alter_table("baselines", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_baselines_unit_id"))

    op.drop_table("baselines")
    with op.batch_alter_table("approvals", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_approvals_unit_id"))
        batch_op.drop_index(batch_op.f("ix_approvals_requested_by"))
        batch_op.drop_index(batch_op.f("ix_approvals_decided_by"))

    op.drop_table("approvals")
    with op.batch_alter_table("units", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_units_stage"))
        batch_op.drop_index(batch_op.f("ix_units_pm_user_id"))

    op.drop_table("units")
    op.drop_table("users")
    op.drop_table("locks")
    op.drop_table("daily_summaries")
