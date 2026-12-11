"""Every table. Enum-valued columns are plain strings holding the Phase 1 ``StrEnum`` values.

No DB CHECK constraints on those sets: services validate, so changing a set never needs a
migration. Relationships are deliberately absent; query by foreign key.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Float, ForeignKey, Index, String, UniqueConstraint, false, text
from sqlalchemy.orm import Mapped, mapped_column

from reno_agents.db.base import Base, new_id, utcnow


def _pk() -> Mapped[str]:
    return mapped_column(String(36), primary_key=True, default=new_id)


def _fk(target: str) -> Mapped[str]:
    return mapped_column(String(36), ForeignKey(target), index=True)


def _fk_opt(target: str) -> Mapped[str | None]:
    return mapped_column(String(36), ForeignKey(target), index=True, nullable=True)


def _now() -> Mapped[datetime]:
    return mapped_column(default=utcnow)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = _pk()
    email: Mapped[str] = mapped_column(unique=True)
    display_name: Mapped[str]
    roles: Mapped[list[str]] = mapped_column(JSON, default=list)
    password_hash: Mapped[str | None]
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = _now()
    # Phase 3 (migration 0003): login lockout and session invalidation.
    failed_logins: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    locked_until: Mapped[datetime | None]
    # Bumped on password change or deactivation; a session carrying an older epoch is refused.
    session_epoch: Mapped[int] = mapped_column(default=0, server_default=text("0"))


class Unit(Base):
    __tablename__ = "units"

    id: Mapped[str] = _pk()
    code: Mapped[str] = mapped_column(unique=True)
    label: Mapped[str]
    bedrooms: Mapped[int | None]
    bathrooms: Mapped[Decimal | None]
    sq_ft: Mapped[int | None]
    stage: Mapped[str] = mapped_column(default="draft", index=True)
    pm_user_id: Mapped[str | None] = _fk_opt("users.id")
    approved_on: Mapped[date | None]
    completed_on: Mapped[date | None]
    created_at: Mapped[datetime] = _now()
    # Not being renovated (migration 0004): issue categories and rooms a run leaves out.
    ignore_categories: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    ignore_rooms: Mapped[list[str]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    # The same, in a person's words (migration 0005). Sent to the Assessor as one line of data.
    ignore_note: Mapped[str] = mapped_column(default="", server_default=text("''"))
    # Who inspects and who reviews (migration 0006); changed through ``services.assignment``.
    inspector_user_id: Mapped[str | None] = _fk_opt("users.id")
    qa_user_id: Mapped[str | None] = _fk_opt("users.id")
    # Optional (migration 0007). Only ever tightens approval; changed through ``set_budget``.
    budget: Mapped[Decimal | None]
    # Migration 0008, changed through ``services.unit_dates``: the date we aim to hand the unit to
    # leasing, the tenant's move-in date, and the day leasing marked it leased.
    ready_by: Mapped[date | None]
    move_in_on: Mapped[date | None]
    leased_on: Mapped[date | None]


class StageEvent(Base):
    __tablename__ = "stage_events"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    event: Mapped[str]
    from_stage: Mapped[str]
    to_stage: Mapped[str]
    actor_user_id: Mapped[str | None] = _fk_opt("users.id")
    note: Mapped[str | None]
    at: Mapped[datetime] = _now()


class Media(Base):
    __tablename__ = "media"
    # The same bytes may be stored once per phase: a before photo re-uploaded as after evidence
    # gets its own row (migration 0003).
    __table_args__ = (UniqueConstraint("unit_id", "sha256", "phase"),)

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    phase: Mapped[str]  # before | progress | after
    room: Mapped[str | None]
    kind: Mapped[str]  # photo | video
    mime: Mapped[str]
    storage_key: Mapped[str]
    sha256: Mapped[str]
    bytes: Mapped[int]
    width: Mapped[int | None]
    height: Mapped[int | None]
    duration_s: Mapped[Decimal | None]
    uploaded_by: Mapped[str | None] = _fk_opt("users.id")
    created_at: Mapped[datetime] = _now()


class MediaFrame(Base):
    __tablename__ = "media_frames"
    __table_args__ = (UniqueConstraint("media_id", "ts_s"),)

    id: Mapped[str] = _pk()
    media_id: Mapped[str] = _fk("media.id")
    ts_s: Mapped[Decimal]
    storage_key: Mapped[str]


class Issue(Base):
    __tablename__ = "issues"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    room: Mapped[str]
    category: Mapped[str]
    description: Mapped[str]
    severity: Mapped[str]
    est_quantity: Mapped[Decimal | None]
    quantity_unit: Mapped[str | None]
    confirmed_quantity: Mapped[Decimal | None]
    confidence: Mapped[float] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(default=False)
    removed: Mapped[bool] = mapped_column(default=False)
    source: Mapped[str]  # assessor | manual
    edited_by: Mapped[str | None] = _fk_opt("users.id")
    created_at: Mapped[datetime] = _now()
    # Migration 0004. ``removed_reason`` is a ``RemovalReason``; None on rows removed before it.
    removed_reason: Mapped[str | None]
    removed_note: Mapped[str | None]
    removed_at: Mapped[datetime | None]
    kept_despite_ignore: Mapped[bool] = mapped_column(default=False, server_default=false())


class IssueEvidence(Base):
    __tablename__ = "issue_evidence"

    id: Mapped[str] = _pk()
    issue_id: Mapped[str] = _fk("issues.id")
    media_id: Mapped[str] = _fk("media.id")
    ts_s: Mapped[Decimal | None]
    # Where in the image the issue is, as fractions from the top-left (migration 0004). All four
    # or none.
    box_x1: Mapped[float | None] = mapped_column(Float)
    box_y1: Mapped[float | None] = mapped_column(Float)
    box_x2: Mapped[float | None] = mapped_column(Float)
    box_y2: Mapped[float | None] = mapped_column(Float)


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    kind: Mapped[str]  # scope | change_request | commission
    total: Mapped[Decimal]
    original_total: Mapped[Decimal | None]
    requested_by: Mapped[str | None] = _fk_opt("users.id")
    decided_by: Mapped[str | None] = _fk_opt("users.id")
    decision: Mapped[str] = mapped_column(default="pending")  # pending|approved|rejected|auto
    note: Mapped[str | None]
    decided_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _now()
    # The unit's budget when this scope was submitted (migration 0007), for "over budget by".
    budget: Mapped[Decimal | None]


class ScopeLine(Base):
    __tablename__ = "scope_lines"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    issue_id: Mapped[str | None] = _fk_opt("issues.id")
    approval_id: Mapped[str | None] = _fk_opt("approvals.id")
    tier: Mapped[str]
    description: Mapped[str]
    task_code: Mapped[str | None]
    substitution_group: Mapped[str | None]
    primary_sku: Mapped[str | None]
    fallback_skus: Mapped[list[str]] = mapped_column(JSON, default=list)
    fallback_shortfall: Mapped[int] = mapped_column(default=0)
    measured_qty: Mapped[Decimal]
    qty_unit: Mapped[str]
    purchase_qty: Mapped[int | None]
    materials: Mapped[Decimal]
    labor: Mapped[Decimal]
    total: Mapped[Decimal]
    procurement_needed: Mapped[bool]
    procurement_note: Mapped[str | None]
    pm_estimate: Mapped[Decimal | None]
    flags: Mapped[list[str]] = mapped_column(JSON, default=list)
    included: Mapped[bool] = mapped_column(default=True)
    installed_sku: Mapped[str | None]
    is_change_request: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(default="proposed")  # proposed | approved | done
    created_at: Mapped[datetime] = _now()
    # Normalised room (intake's fixed list). From the issue, or given on a change request with no
    # issue (TD-014). Migration 0003 back-fills it from the issue.
    room: Mapped[str | None]
    # Migration 0007. A supply-and-install line has one price (``si_price``) and no item, labor
    # rate or purchase order. Otherwise ``labor_rate`` is the rate per ``qty_unit`` it is priced
    # at, and ``labor_rate_overridden`` says a person typed it.
    supply_install: Mapped[bool] = mapped_column(default=False, server_default=false())
    si_price: Mapped[Decimal | None]
    labor_rate: Mapped[Decimal | None]
    labor_rate_overridden: Mapped[bool] = mapped_column(default=False, server_default=false())
    source: Mapped[str] = mapped_column(default="planner", server_default=text("'planner'"))
    # The Planner's first values of the editable fields; None on hand-added and older lines.
    planner_original: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # A set ``edited_at`` means a person touched the line: a Planner re-run keeps it.
    edited_by: Mapped[str | None] = _fk_opt("users.id")
    edited_at: Mapped[datetime | None]


class Baseline(Base):
    __tablename__ = "baselines"
    __table_args__ = (UniqueConstraint("unit_id", "version"),)

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    version: Mapped[int]
    start_on: Mapped[date]
    planned_finish: Mapped[date]
    approved_budget: Mapped[Decimal]
    created_at: Mapped[datetime] = _now()


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    scope_line_id: Mapped[str] = _fk("scope_lines.id")
    trade: Mapped[str]
    hours: Mapped[Decimal]
    remaining_hours: Mapped[Decimal]
    status: Mapped[str] = mapped_column(default="not_started")
    planned_start: Mapped[date]
    planned_finish: Mapped[date]
    materials_ready: Mapped[date | None]
    blocked_since: Mapped[date | None]
    done_on: Mapped[date | None]
    rework: Mapped[bool] = mapped_column(default=False)


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    supplier: Mapped[str]
    status: Mapped[str] = mapped_column(default="draft")  # draft | issued
    signed_by: Mapped[str | None] = _fk_opt("users.id")
    signed_at: Mapped[datetime | None]
    expected_delivery: Mapped[date | None]
    total: Mapped[Decimal]
    created_at: Mapped[datetime] = _now()


class PoLine(Base):
    __tablename__ = "po_lines"

    id: Mapped[str] = _pk()
    po_id: Mapped[str] = _fk("purchase_orders.id")
    scope_line_id: Mapped[str] = _fk("scope_lines.id")
    sku: Mapped[str]
    qty: Mapped[int]
    unit_cost: Mapped[Decimal]
    amount: Mapped[Decimal]


class CostEntry(Base):
    __tablename__ = "cost_entries"

    id: Mapped[str] = _pk()
    scope_line_id: Mapped[str] = _fk("scope_lines.id")
    kind: Mapped[str]  # materials | labor
    amount: Mapped[Decimal]
    invoice_ref: Mapped[str | None]
    entered_by: Mapped[str | None] = _fk_opt("users.id")
    at: Mapped[datetime] = _now()
    # Set on a vendor's invoice (migration 0009).
    commission_id: Mapped[str | None] = _fk_opt("commissions.id")


class TaskLink(Base):
    """The PM's "must finish before": ``before_task_id`` finishes, then ``after_task_id`` starts
    (migration 0010). Changed only through ``services.task_links``."""

    __tablename__ = "task_links"
    __table_args__ = (UniqueConstraint("before_task_id", "after_task_id"),)

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    before_task_id: Mapped[str] = _fk("tasks.id")
    after_task_id: Mapped[str] = _fk("tasks.id")
    created_by: Mapped[str | None] = _fk_opt("users.id")
    created_at: Mapped[datetime] = _now()


class Vendor(Base):
    """A company-wide record of a contractor (migration 0009). Vendors never sign in: the
    contact details are a business contact."""

    __tablename__ = "vendors"

    id: Mapped[str] = _pk()
    name: Mapped[str]
    name_key: Mapped[str] = mapped_column(unique=True)  # the trimmed name, case-folded
    trades: Mapped[list[str]] = mapped_column(JSON, default=list)
    contact_name: Mapped[str] = mapped_column(default="", server_default=text("''"))
    phone: Mapped[str] = mapped_column(default="", server_default=text("''"))
    email: Mapped[str] = mapped_column(default="", server_default=text("''"))
    note: Mapped[str] = mapped_column(default="", server_default=text("''"))
    active: Mapped[bool] = mapped_column(default=True)
    created_by: Mapped[str | None] = _fk_opt("users.id")
    created_at: Mapped[datetime] = _now()


class Commission(Base):
    """One vendor, some of a unit's tasks and the vendor's quote for them (migration 0009).

    Changed only through ``services.commissions``. A new quote or task list is a new row naming
    the one it replaces.
    """

    __tablename__ = "commissions"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    vendor_id: Mapped[str] = _fk("vendors.id")
    quote: Mapped[Decimal]
    plan_cost: Mapped[Decimal]  # what was left of the plan for these tasks when it was quoted
    status: Mapped[str]  # pending | committed | rejected | cancelled | superseded
    approval_id: Mapped[str | None] = _fk_opt("approvals.id")
    replaces_id: Mapped[str | None] = _fk_opt("commissions.id")
    # What this quote still adds to the approved budget.
    budget_raise: Mapped[Decimal] = mapped_column(default=Decimal("0"))
    # What had been invoiced when it was cancelled; anything billed later is over quote.
    invoiced_at_cancel: Mapped[Decimal | None]
    created_by: Mapped[str | None] = _fk_opt("users.id")
    created_at: Mapped[datetime] = _now()
    decided_by: Mapped[str | None] = _fk_opt("users.id")
    decided_at: Mapped[datetime | None]


class CommissionTask(Base):
    __tablename__ = "commission_tasks"

    commission_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("commissions.id"), primary_key=True, index=True
    )
    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tasks.id"), primary_key=True, index=True
    )
    # What was left of the plan for this task when the commission was made. The quote and every
    # invoice are split over the commission's lines by these, so later changes elsewhere can't
    # move the split.
    weight: Mapped[Decimal] = mapped_column(default=Decimal("0"))


class QaReport(Base):
    __tablename__ = "qa_reports"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    result: Mapped[str]
    flags: Mapped[list[Any]] = mapped_column(JSON, default=list)
    scope_pct: Mapped[Decimal]
    photo_pct: Mapped[Decimal]
    budget_pct: Mapped[Decimal]
    timeline_pct: Mapped[Decimal]
    not_verifiable: Mapped[int]
    photos_not_verifiable: Mapped[int]
    not_verifiable_line_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    budget_spent: Mapped[Decimal]
    budget_approved: Mapped[Decimal]
    planned_finish: Mapped[date]
    actual_finish: Mapped[date | None]
    line_verdicts: Mapped[Any] = mapped_column(JSON)
    photo_results: Mapped[Any] = mapped_column(JSON)
    summary: Mapped[str]
    model: Mapped[str]
    reviewer_id: Mapped[str | None] = _fk_opt("users.id")
    # pending | passed | failed | superseded
    decision: Mapped[str] = mapped_column(default="pending")
    review_note: Mapped[str | None]
    created_at: Mapped[datetime] = _now()


class EscalationSent(Base):
    __tablename__ = "escalations_sent"
    __table_args__ = (UniqueConstraint("unit_id", "kind", "key"),)

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    kind: Mapped[str]
    key: Mapped[str]
    magnitude: Mapped[Decimal]
    sent_at: Mapped[datetime] = _now()


class DailySummary(Base):
    __tablename__ = "daily_summaries"

    id: Mapped[str] = _pk()
    run_date: Mapped[date] = mapped_column(unique=True)
    highlights: Mapped[str]
    body: Mapped[str]
    created_at: Mapped[datetime] = _now()


# A unit has at most one queued or running job of each kind (migration 0002). Unit-less jobs, such
# as the daily run, are not constrained: NULLs are distinct in a unique index.
JOB_UNFINISHED_WHERE = "status IN ('queued', 'running')"


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index(
            "uq_jobs_unit_id_kind_unfinished",
            "unit_id",
            "kind",
            unique=True,
            sqlite_where=text(JOB_UNFINISHED_WHERE),
            postgresql_where=text(JOB_UNFINISHED_WHERE),
        ),
    )

    id: Mapped[str] = _pk()
    kind: Mapped[str]
    unit_id: Mapped[str | None] = _fk_opt("units.id")
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(default="queued", index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int] = mapped_column(default=3)
    run_after: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    locked_by: Mapped[str | None]
    locked_at: Mapped[datetime | None]
    error: Mapped[str | None]
    created_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None]
    heartbeat_at: Mapped[datetime | None]  # set while a live handler runs (TD-006)


class Lock(Base):
    __tablename__ = "locks"

    name: Mapped[str] = mapped_column(primary_key=True)
    holder: Mapped[str]
    expires_at: Mapped[datetime]


# One address per row; a set dedupe key is unique (it names the message and its recipient).
OUTBOX_DEDUPE_WHERE = "dedupe_key IS NOT NULL"


class Outbox(Base):
    """An email waiting to be sent, written in the same transaction as the change it reports.

    The worker sends pending rows after commit and retries with backoff (``notify.outbox``).
    """

    __tablename__ = "outbox"
    __table_args__ = (
        Index(
            "uq_outbox_dedupe_key",
            "dedupe_key",
            unique=True,
            sqlite_where=text(OUTBOX_DEDUPE_WHERE),
            postgresql_where=text(OUTBOX_DEDUPE_WHERE),
        ),
    )

    id: Mapped[str] = _pk()
    to: Mapped[list[str]] = mapped_column(JSON)  # exactly one address
    subject: Mapped[str]
    body: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending", index=True)  # pending | sent | failed
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    last_error: Mapped[str | None]
    created_at: Mapped[datetime] = _now()
    sent_at: Mapped[datetime | None]
    dedupe_key: Mapped[str | None]


class Activity(Base):
    """A human action on a unit that isn't a stage change (installed item, task status, ...)."""

    __tablename__ = "activity"

    id: Mapped[str] = _pk()
    unit_id: Mapped[str] = _fk("units.id")
    actor_user_id: Mapped[str | None] = _fk_opt("users.id")
    action: Mapped[str]
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = _now()


# At most one active upload per kind.
REFERENCE_ACTIVE_WHERE = "active"


class ReferenceUpload(Base):
    """An inventory or labor-rates CSV uploaded by an admin. The active one replaces the file
    named in settings (``services.reference_admin.active_reference``). Rows are never edited."""

    __tablename__ = "reference_uploads"
    __table_args__ = (
        Index(
            "uq_reference_uploads_kind_active",
            "kind",
            unique=True,
            sqlite_where=text(REFERENCE_ACTIVE_WHERE),
            postgresql_where=text(REFERENCE_ACTIVE_WHERE),
        ),
    )

    id: Mapped[str] = _pk()
    kind: Mapped[str]  # inventory | labor
    content: Mapped[str]
    sha256: Mapped[str]
    row_count: Mapped[int]
    uploaded_by: Mapped[str | None] = _fk_opt("users.id")
    active: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = _now()
