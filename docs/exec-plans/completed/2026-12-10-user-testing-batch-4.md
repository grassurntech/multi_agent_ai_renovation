# User Testing Batch 4: Delivery and Oversight Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Outcome:** Shipped in PRs #27 (overview and milestones), #28 (vendors and commissions) and #29 (task order and the admin vendor summary). Open: TD-044, TD-045, TD-046.

**Goal:** The PM sees, at the top of each unit page, the unit, timeline and budget status with a
severity, plus the milestones. The PM can commission tasks to vendors at a quoted price, with the
asset manager approving any quote over plan, and record those vendors' invoices. The PM can say
which task must finish before another. The admin gets a summary of every vendor across units.

**Architecture:**
- **Three PRs**, each with its own migration and branch, cut from `main` after the previous one
  merges:
  - **PR 1 (Tasks 1–6), overview:** the two dates, the leased mark, milestones, the three
    statuses, and the dashboard labels.
  - **PR 2 (Tasks 7–12), vendors:** the vendor list, commissions and their approvals, invoices
    against commissions, and the money changes.
  - **PR 3 (Tasks 13–17), order and summary:** "must finish before" links in the one scheduler,
    and the admin vendor summary.
- **Severity is worked out once, in `calc/status.py`.** It is pure and built on
  `alerts.evaluate_unit`, so "Late" and "Over" are exactly the daily run's escalations.
  `services/overview.py` gathers the facts; templates only display them.
- **A quote edit makes a new commission row.** The old version stays committed until the new one
  is.
- **The schedule becomes a graph.** Each task waits for the tasks in the nearest earlier trade
  step that has tasks, plus its links. With no links it must give **exactly** today's dates.

**Tech Stack:** Python 3.11, FastAPI, Jinja2, htmx 2 (vendored), SQLAlchemy, Alembic, pytest,
ruff, mypy, uv.

**Spec:** [docs/design-docs/delivery-and-oversight.md](../../design-docs/delivery-and-oversight.md)

**Before Task 1:**
- Branch `user-testing-batch-4-overview` from `design/user-testing-batch-4`, so the design and
  this plan travel with PR 1.
- Run `uv run alembic heads`. It should be `0007`, and the migrations here are 0008, 0009 and
  0010.
- "Work started" is the unit's first `Event.FIRST_PO_SIGNED` stage event.

## Global Constraints

- **CSP:** no inline `<script>`, no `style=` attributes, and no `on*=` handlers. Scripts go in
  `static/*.js`.
- **Templates:** Jinja2 autoescape stays on. Never use `|safe` on user, model or file text.
  Severity is shown as a word plus a class (`status-on-track`, `status-at-risk`, `status-late`),
  never as colour alone.
- **Changes:**
  - Every state change is a POST with a CSRF token.
  - Roles are checked in the route and again in the service.
  - Ids are looked up through the unit, so another unit's task, link or commission gives 404.
  - Every new route gets a row in an `access_rows_*.py` file, and `test_access_matrix.py` stays
    green.
- **Who:**
  - Ready-to-lease date: the unit's PM (`_require_unit_pm`).
  - Move-in date: the unit's PM, or `leasing`/`admin` while the unit is `ready_to_lease`.
  - Leased and undo leased: `leasing` or `admin`, while the unit is `ready_to_lease`.
  - Commissions, invoices and task links: the unit's PM.
  - Add or edit a vendor: `pm` or `admin`. Deactivate a vendor: `admin`.
  - Deciding a commission approval: an active `asset_manager` who didn't request it.
  - Vendor summary: `admin`.
- **Money is computed by code only.**
  - Parse money with `web/forms.parse_money`. A quote is ≥ 0 and ≤ `MAX_ESTIMATE`, stored to
    the cent with `to_money`.
  - Never take a plan cost, total or share from a form.
- **Dates:** `<input type="date">` values go through `date.fromisoformat`, and an empty value
  means none. A bad value is 422 with the field named, never 500.
- **Every change is logged** with `log_activity(s, unit_id, *, actor_id, action, detail)`. The
  detail holds the old and new values.
- **Public repo:** tests use made-up vendors with `example.com` emails. No real names, phones or
  addresses.
- **Copy (exact):**
  - "Set the ready-to-lease date first"
  - "Handover after move-in"
  - "On screen only, no email"
  - "Quote over plan by {amount}"
  - "Invoiced {amount} over quote"
  - "Not started"
  - "Committed (orders)" (PR 1 only)
- **Status levels:** `not_started`, `on_track`, `at_risk`, `late`. Labels: "Not started",
  "On track", "At risk", and "Late" for timeline and unit or "Over" for budget.

## Review Focus

1. **A unit with no baseline, no tasks, or a schedule that can't be worked out** (`ValueError`)
   still shows its overview: "Not started", or "Finish can't be worked out", never a 500. Owner:
   Task 4.
2. **Two tabs commission the same task to different vendors.** The second save is refused with
   409, because a task is in at most one open commission. Owner: Task 9.
3. **A quote typed as "$2,400", "2.400,00", "-5" or 10^12** gets a 422 naming the field. "$2,400"
   is accepted as 2400.00, as `parse_money` does elsewhere. Owner: Task 11.
4. **Clearing the ready-to-lease date after the work is complete, or setting it in the past**, is
   refused, and the stored date is unchanged. Owner: Task 3.
5. **A crafted POST links a task of another unit, or the same task to itself**: 404 for another
   unit, 422 for the same task. Nothing is stored. Owner: Task 14.

---

## PR 1: overview and milestones (branch `user-testing-batch-4-overview`)

### Task 1: Migration 0008, the dates

**Files:**
- Create: `src/reno_agents/db/migrations/versions/0008_unit_dates.py`
- Modify: `src/reno_agents/db/models.py` (`Unit`)
- Test: `tests/db/test_migration_0008.py`
- Regenerate: `docs/generated/db-schema.md`

**Interfaces:**
- Produces: `Unit.ready_by: date | None`, `Unit.move_in_on: date | None`,
  `Unit.leased_on: date | None`. All are nullable with no default.

- [x] **Step 1: Write the failing test** `test_0008_adds_unit_dates`: upgrade to head on a fresh
  SQLite DB, insert a unit, and assert the three columns exist and read `None`. Then
  `test_0008_downgrade_drops_them`: downgrade to the previous revision, and the columns are gone.
  Follow `tests/db/test_migration_0007.py`.
- [x] **Step 2:** Run `uv run pytest tests/db/test_migration_0008.py -v`. Expect FAIL.
- [x] **Step 3:** Add the migration (`op.add_column` ×3, and drop them in downgrade) and the
  three model fields, with a comment naming migration 0008.
- [x] **Step 4:** Run the test. Expect PASS. Then run `uv run python scripts/gen_db_schema.py`.
- [x] **Step 5: Commit** "feat: ready-to-lease, move-in and leased dates on a unit".

### Task 2: `calc/status.py`, the three statuses

**Files:**
- Create: `src/reno_agents/calc/status.py`
- Test: `tests/calc/test_status.py`

**Interfaces:**
- Consumes: `calc.alerts.Escalation`, `domain.enums.EscalationKind`.
- Produces:

```python
class Level(StrEnum): NOT_STARTED = "not_started"; ON_TRACK = "on_track"; AT_RISK = "at_risk"; LATE = "late"

@dataclass(frozen=True)
class Reason:
    text: str
    screen_only: bool = False      # True: "On screen only, no email"

@dataclass(frozen=True)
class Status:
    level: Level
    reasons: tuple[Reason, ...] = ()

def unit_status(escalations: Sequence[Escalation], *, blocked: int) -> Status
def timeline_status(
    escalations: Sequence[Escalation], *, slip_days: int | None, handover: date | None,
    ready_by: date | None, move_in_on: date | None, ready: bool,
) -> Status
def budget_status(
    escalations: Sequence[Escalation], *, approved: Decimal | None, projected: Decimal,
) -> Status
```

Rules:
- **Unit:** LATE if any `BLOCKED` escalation, AT_RISK if `blocked > 0`, otherwise ON_TRACK.
- **Timeline:**
  - `slip_days is None` gives NOT_STARTED.
  - LATE if any `SLIP` escalation, AT_RISK if `slip_days >= 1`.
  - The date checks apply when `not ready`:
    - `handover > ready_by` is LATE, "{n} days past the ready-to-lease date";
    - `handover == ready_by` is AT_RISK;
    - `move_in_on` and `handover >= move_in_on` is LATE, "Handover after move-in".
  - All date-check reasons are `screen_only=True`. The level is the worst of all the rules.
- **Budget:** `approved is None` gives NOT_STARTED. LATE if any `OVERSPEND` escalation, AT_RISK
  if `projected > approved`, otherwise ON_TRACK.

- [x] **Step 1: Write the failing tests** with exact values:
  - `test_slip_of_8_days_is_late_with_default_settings`: build the escalations with
    `evaluate_unit(..., planned_finish=date(2027,1,17), projected_finish=date(2027,1,25))`, then
    `timeline_status(..., slip_days=8, ...)` is LATE.
  - `test_slip_of_3_days_is_at_risk`.
  - `test_slip_of_0_with_handover_on_ready_by_is_at_risk_and_screen_only`.
  - `test_handover_on_move_in_is_late_handover_after_move_in`: reason text is
    "Handover after move-in" and `screen_only` is True.
  - `test_ready_unit_ignores_date_checks`.
  - `test_budget_10_point_1_pct_over_is_late_and_10_pct_is_at_risk` (approved 10000; projected
    11010 and 11000).
  - `test_no_baseline_is_not_started`.
  - `test_blocked_three_days_is_late_one_day_at_risk` (`blocked_alert_days=2`).
- [x] **Step 2:** Run `uv run pytest tests/calc/test_status.py -v`. Expect FAIL (no module).
- [x] **Step 3:** Implement as specified. There are no thresholds of its own: Late comes only
  from the escalations passed in.
- [x] **Step 4:** Run. Expect PASS.
- [x] **Step 5: Commit** "feat: unit, timeline and budget status from the escalation rules".

### Task 3: `services/unit_dates.py`, and the work-complete guard

**Files:**
- Create: `src/reno_agents/services/unit_dates.py`
- Modify:
  - `src/reno_agents/domain/lifecycle.py`: `TransitionContext.ready_by_set: bool | None = None`,
    checked in `_complete_work`;
  - `src/reno_agents/services/coordination.py`: `mark_work_complete` passes
    `ready_by_set=unit.ready_by is not None`.
- Test: `tests/services/test_unit_dates.py`, `tests/domain/test_lifecycle.py` (update the
  WORK_COMPLETED callers)

**Interfaces:**
- Produces:

```python
MAX_AHEAD_DAYS = 730
def set_ready_by(s, unit_id: str, when: date | None, *, actor_id: str, today: date) -> Unit
def set_move_in(s, unit_id: str, when: date | None, *, actor_id: str, today: date) -> Unit
def mark_leased(s, unit_id: str, *, actor_id: str, leased_on: date, move_in_on: date | None, today: date) -> Unit
def undo_leased(s, unit_id: str, *, actor_id: str) -> Unit
```

- Errors: `PermissionError` for the wrong person, `ValueError` for a bad value or stage.
- Activity actions: `ready_by_changed`, `move_in_changed`, `unit_leased`,
  `unit_lease_undone`, each with `{"old": iso-or-None, "new": iso-or-None}`.

Rules:
- **Ready-to-lease date:**
  - `when < today` is refused: "The ready-to-lease date can't be in the past".
  - `when > today + MAX_AHEAD_DAYS` is refused.
  - `when is None` is refused once the stage is `complete` or later.
  - Setting it is allowed in any stage up to and including `qa_review`, and refused once
    `ready_to_lease`.
- **Move-in date:** may be in the past (a tenant already in) and at most 730 days ahead.
- **Leased:** `mark_leased` needs stage `ready_to_lease`, `leased_on is None`, and
  `leased_on <= today`.
- **Guard:** `_complete_work` raises `GuardFailed(["the ready-to-lease date check is required to
  complete work"])` when `ready_by_set is None`. When it is `False`, it adds
  "Set the ready-to-lease date first" to the same reasons list as the rooms.

- [x] **Step 1: Write the failing tests:**
  - `test_pm_sets_ready_by_and_it_is_logged`;
  - `test_ready_by_in_the_past_is_refused_and_unchanged` (Review Focus 4);
  - `test_clearing_ready_by_after_complete_is_refused` (Review Focus 4);
  - `test_other_pm_cannot_set_ready_by`;
  - `test_leasing_sets_move_in_only_when_ready`;
  - `test_mark_leased_then_undo`;
  - `test_mark_leased_twice_is_refused`;
  - `test_work_complete_without_ready_by_names_both_reasons`: a unit with a missing after photo
    and no date gets both reasons in one `GuardFailed`.
- [x] **Step 2:** Run. Expect FAIL.
- [x] **Step 3:** Implement, and update the existing lifecycle tests to pass `ready_by_set=True`.
- [x] **Step 4:** Run `uv run pytest tests/services tests/domain -q`. Expect PASS.
- [x] **Step 5: Commit** "feat: ready-to-lease and move-in dates; leased mark; work complete
  needs the date".

### Task 4: `services/overview.py`

**Files:**
- Create: `src/reno_agents/services/overview.py`
- Modify: `src/reno_agents/services/daily.py`. Add a public
  `unit_spend(s, unit_id) -> tuple[Decimal, Decimal]`, the same as `_spend`, and keep `_spend`
  as its alias.
- Test: `tests/services/test_overview.py`

**Interfaces:**
- Consumes: Task 2; `daily.unit_projection`, `daily.unit_spend`; `alerts.evaluate_unit`;
  `unit_view.latest_baseline`.
- Produces:

```python
@dataclass(frozen=True)
class Milestone:
    name: str            # "Assessed","Scope approved","Work started","Work complete","Ready to lease","Leased","Move-in"
    planned: date | None
    actual: date | None
    is_next: bool

@dataclass(frozen=True)
class MoneyFacts:
    budget: Decimal | None; approved: Decimal | None; committed: Decimal
    invoiced: Decimal; balance: Decimal | None; projected: Decimal
    committed_label: str           # "Committed (orders)" in PR 1

@dataclass(frozen=True)
class Overview:
    unit: Status; timeline: Status; budget: Status
    tasks_done: int; tasks_total: int; blocked: int
    planned_finish: date | None; projected_finish: date | None
    finish_unavailable: bool
    ready_by: date | None; move_in_on: date | None; leased_on: date | None
    money: MoneyFacts
    milestones: tuple[Milestone, ...]

def unit_overview(s, unit: Unit, *, today: date, settings: Settings) -> Overview
def committed_total(s, unit_id: str) -> Decimal     # PR 1: sum of issued PO totals
```

Rules:
- **Started** means stage is `in_progress`, `complete`, `qa_review` or `ready_to_lease`.
- **Not started, or no baseline:** `slip_days=None`.
- **In progress:** projected finish from `unit_projection`. If that raises `ValueError`, set
  `finish_unavailable=True` and `slip_days=None`. The unit and budget statuses are still
  computed.
- **Complete or later:** the finish is `unit.completed_on`, and slip is fixed at that minus
  planned.
- **Escalations:** call `evaluate_unit` once, with that finish standing in for the projected one.
  Pass `settings.slip_alert_days`, `overspend_alert_pct` and `blocked_alert_days`.
- **Handover:** the projected finish before the work is complete, and `today` from then on.
- **Ready:** stage `ready_to_lease`.
- **Balance:** `approved - invoiced`.
- **Milestone actual dates:**
  - Assessed: the first `ASSESSOR_RUN` stage event's date.
  - Scope approved: `approved_on`.
  - Work started: the start event's date. Its planned date is the latest baseline's `start_on`.
  - Work complete: `completed_on`. Its planned date is the baseline's `planned_finish`.
  - Ready to lease: the `QA_PASSED` event. Its planned date is `ready_by`.
  - Leased: `leased_on`.
  - Move-in: planned is `move_in_on`, with no actual.
- **Next milestone:** `is_next` is set on the first milestone with no actual date.

- [x] **Step 1: Write the failing tests:**
  - `test_draft_unit_overview_is_not_started` (Review Focus 1);
  - `test_in_progress_unit_9_days_behind_is_late`;
  - `test_unschedulable_unit_shows_finish_unavailable_not_error` (Review Focus 1: monkeypatch
    `unit_projection` to raise `ValueError`);
  - `test_committed_counts_issued_pos_only`;
  - `test_overview_and_daily_run_agree`: for one in-progress unit, the escalation kinds behind a
    `LATE` status equal the kinds `daily._evaluate` lists in `reasons`;
  - `test_milestones_dates_and_next`;
  - `test_complete_unit_slip_is_fixed_at_actual_finish`.
- [x] **Step 2:** Run. Expect FAIL.
- [x] **Step 3:** Implement.
- [x] **Step 4:** Run `uv run pytest tests/services/test_overview.py tests/services/test_daily.py -q`.
  Expect PASS.
- [x] **Step 5: Commit** "feat: a unit overview with milestones and three statuses".

### Task 5: Web, PR 1

**Files:**
- Create:
  - `src/reno_agents/web/routes/unit_dates.py`;
  - `src/reno_agents/web/templates/units/_overview.html`;
  - `src/reno_agents/web/templates/units/_dates_form.html`;
  - `tests/web/access_rows_overview.py`;
  - `tests/web/test_overview_web.py`.
- Modify:
  - `web/unit_view.py`: `overview_section`, first in `SECTIONS`;
  - `web/routes/leasing.py`: `tab` query `ready|leased`, plus the lease and move-in forms;
  - `templates/leasing/index.html`;
  - `web/routes/dashboard.py`: `UnitRow.statuses`;
  - `templates/dashboard/*.html`;
  - `static/app.css` (or the project's CSS file): the status classes;
  - `web/app.py`: include the router;
  - `tests/web/test_access_matrix.py`: register the rows file.

**Interfaces:**
- Consumes: Tasks 3 and 4.
- Produces these routes. Each redirects 303 to the page it came from with a notice, or answers
  422 or 403:
  - `POST /units/{unit_id}/ready-by` (form `ready_by`, may be empty);
  - `POST /units/{unit_id}/move-in` (form `move_in_on`);
  - `POST /leasing/{unit_id}/leased` (form `leased_on`, `move_in_on`);
  - `POST /leasing/{unit_id}/leased/undo`.
- Also: `GET /units/{id}/_overview` works through the existing section route.
- Also: `UnitRow.statuses: tuple[Status, Status, Status] | None`. It's set for stages from
  `approved` on, and `None` before.

- [x] **Step 1: Write the failing tests:**
  - `test_unit_page_starts_with_overview`: the order is Unit, Timeline, Budget, then the
    milestones;
  - `test_screen_only_reason_says_no_email`;
  - `test_pm_sets_ready_by_from_unit_page`;
  - `test_bad_date_is_422_naming_field`;
  - `test_leasing_tabs_and_mark_leased`;
  - `test_dashboard_rows_show_three_labels`.
  - Add access rows for the four POSTs: allowed roles as in Global Constraints, everyone else
    403, and another unit 404.
- [x] **Step 2:** Run `uv run pytest tests/web/test_overview_web.py tests/web/test_access_matrix.py -q`.
  Expect FAIL.
- [x] **Step 3:** Implement. Render the sketch in spec §3 with the existing tokens. Trim
  `_timeline.html` and `_budget.html` only where they repeat the overview.
- [x] **Step 4:** Run `uv run pytest tests/web -q`. Expect PASS.
- [x] **Step 5: Commit** "feat: the overview on the unit page, dates and leased forms, dashboard
  statuses".

### Task 6: PR 1 checks
- [x] Run `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -q`.
  Expect all green.
- [x] Walk it in the browser: set a ready-to-lease date; push the unit late; check the overview
  and the dashboard; try "Work complete" with no date; mark leased from the leasing page.
- [x] Rule 2: run `qa-functional` and `qa-adversarial`, fix Critical and High findings, and run
  them again. Ask the owner before pushing, and give the compare link. Do Rule 1 docs after the
  merge.

---

## PR 2: vendors and commissions (branch `user-testing-batch-4-vendors`)

### Task 7: Migration 0009

**Files:**
- Create: `src/reno_agents/db/migrations/versions/0009_vendors.py`
- Modify: `src/reno_agents/db/models.py`
- Test: `tests/db/test_migration_0009.py`
- Regenerate: `docs/generated/db-schema.md`

**Interfaces:**
- Produces these models:
  - `Vendor`: `id`, `name`, `name_key` (unique, `casefold()` of the trimmed name), `trades`
    (JSON list), `contact_name`, `phone`, `email`, `note`, `active` (default True),
    `created_by`, `created_at`.
  - `Commission`: `id`, `unit_id`, `vendor_id`, `quote`, `plan_cost`, `status`, `approval_id`
    (nullable), `replaces_id` (nullable, self), `created_by`, `created_at`, `decided_by`,
    `decided_at`.
    - `status` is one of `pending | committed | rejected | cancelled | superseded`.
      `superseded` is the builder's addition, for an old version once its replacement is
      committed.
  - `CommissionTask`: `commission_id` and `task_id`, together the primary key.
  - `CostEntry.commission_id`: nullable.
- [x] Steps 1–5 as in Task 1:
  - test `test_0009_tables_and_unique_vendor_name_key`, then its downgrade test;
  - implement;
  - regenerate the schema;
  - commit "feat: vendors and commissions tables".

### Task 8: `services/vendors.py`

**Files:**
- Create: `src/reno_agents/services/vendors.py`
- Test: `tests/services/test_vendors.py`

**Interfaces:**
- Produces:

```python
NAME_MAX = 120; CONTACT_MAX = 120; PHONE_MAX = 40; EMAIL_MAX = 254; NOTE_MAX = 500
@dataclass(frozen=True)
class VendorInput:
    name: str; trades: tuple[str, ...]; contact_name: str; phone: str; email: str; note: str
def add_vendor(s, data: VendorInput, *, actor_id: str) -> Vendor
def edit_vendor(s, vendor_id: str, data: VendorInput, *, actor_id: str) -> Vendor
def set_vendor_active(s, vendor_id: str, active: bool, *, actor_id: str) -> Vendor
def active_vendors(s) -> list[Vendor]
```

- Text goes through `clean_text`.
- Trades must be in `TRADE_ORDER`. At least one is required.
- The email is optional, and must contain one `@` when given.
- A duplicate `name_key` gives `ValueError("A vendor with this name already exists")`.

- [x] **Step 1: Write the failing tests:**
  - `test_pm_adds_vendor`;
  - `test_duplicate_name_any_case_refused`;
  - `test_unknown_trade_refused`;
  - `test_only_admin_deactivates`;
  - `test_inactive_vendor_not_in_active_list`.
  - Use `example.com` emails.
- [x] **Steps 2–4:** run, implement, run.
- [x] **Step 5: Commit** "feat: a company vendor list".

### Task 9: `services/commissions.py`

**Files:**
- Create: `src/reno_agents/services/commissions.py`
- Modify: `services/coordination.py`. `mark_work_complete`'s waiting check also blocks on a
  pending `commission` approval, with "a vendor quote is waiting for the asset manager; decide it
  first".
- Test: `tests/services/test_commissions.py`

**Interfaces:**
- Consumes: Tasks 7 and 8; `Approval`, `Baseline`; `log_activity`.
- Produces:

```python
MAX_TASKS_PER_COMMISSION = 100
OPEN = ("pending", "committed")
def task_plan_cost(s, task: Task) -> Decimal
def plan_cost(s, task_ids: Sequence[str]) -> Decimal
def commission_tasks(s, unit_id: str, *, vendor_id: str, task_ids: Sequence[str],
                     quote: Decimal, actor_id: str, today: date) -> Commission
def revise_commission(s, commission_id: str, *, task_ids: Sequence[str], quote: Decimal,
                      actor_id: str, today: date) -> Commission
def cancel_commission(s, commission_id: str, *, actor_id: str) -> Commission
def decide_commission(s, approval_id: str, *, approver_id: str, approve: bool,
                      note: str | None, today: date) -> Baseline | None
def open_commission(s, task_id: str) -> Commission | None
def commissioned_total(s, unit_id: str) -> Decimal      # sum of committed quotes
def line_shares(s, commission: Commission) -> dict[str, Decimal]   # scope_line_id -> share of quote
```

Rules:
- **`task_plan_cost`:**
  - A rework task gives `0`.
  - Otherwise, for its line: `line.materials` if `supply_install`, else `line.labor`.
  - Then subtract the invoices on that line linked to `cancelled` commissions, with a floor of 0.
- **Stages and tasks:** the stage must be `approved` or `in_progress`. Tasks must belong to the
  unit and not be done. No task may be in another open commission (excluding the one being
  revised): otherwise `ValueError("Task already has a vendor")`, which the route answers with 409.
  The vendor must be active.
- **The check:**
  - The quote is compared with the plan cost.
  - For a revision, with `max(plan cost, quote of the version it replaces if that was
    committed)`.
  - At or under that, the commission is committed at once, and the replaced version becomes
    `superseded`.
  - Over it, the commission is `pending`, with an `Approval(kind="commission", total=quote,
    original_total=plan_cost, requested_by=actor, budget=unit.budget)`.
- **`decide_commission`:**
  - Same rules as `decide_change_request`: an active asset manager, not the requester.
  - Approve: status `committed`, and the replaced version becomes `superseded`. Add a new
    `Baseline(version=latest+1, start_on=v1.start_on, planned_finish=latest.planned_finish,
    approved_budget=to_money(latest.approved_budget + quote - max(plan_cost, replaced committed
    quote or 0)))`.
  - Reject: status `rejected`, and the replaced version stays committed.
- **`cancel_commission`:** allowed for `pending` and `committed`. A pending commission's approval
  becomes `decision="withdrawn"`.
- **`line_shares`:** split by `task_plan_cost` share. An equal split if the plan total is 0. The
  rounding remainder goes to the last line, ordered by line id.
- **Activity:** `commission_created`, `commission_revised`, `commission_cancelled`,
  `commission_decided`, with vendor, task ids, and old and new quote.
- **Locking:** before the open-commission check, the unit row is locked with
  `s.get(Unit, unit_id, with_for_update=True, populate_existing=True)`. Services don't import
  `web`.

- [x] **Step 1: Write the failing tests** with exact numbers. Use install-only lines with labor
  1200 and 800, and one supply-and-install line with materials 2000.
  - `test_quote_at_plan_commits` (2000 for the two install-only tasks).
  - `test_quote_over_plan_goes_to_am` (2100: pending, approval total 2100, original 2000).
  - `test_am_approval_raises_budget_by_overage` (baseline +100, dates unchanged).
  - `test_rejected_keeps_previous_version_committed`.
  - `test_revision_down_but_still_over_plan_is_committed_without_approval` (approved 2100,
    revised to 2050).
  - `test_task_in_two_open_commissions_refused` (Review Focus 2).
  - `test_rework_task_plan_cost_zero_free_fix_commits_paid_goes_to_am`.
  - `test_cancelled_invoiced_reduces_plan_cost_for_next_vendor` (1200 labor, 500 invoiced then
    cancelled: plan 700).
  - `test_pm_cannot_decide_own` and `test_work_complete_blocked_while_quote_pending`.
  - `test_shares_split_by_plan_cost_with_remainder_last`.
- [x] **Steps 2–4:** run, implement, run.
- [x] **Step 5: Commit** "feat: commission tasks to vendors; asset manager approves quotes over
  plan".

### Task 10: Invoices against commissions, and the money

**Files:**
- Modify:
  - `services/coordination.py`: add `record_commission_invoice`;
  - `services/daily.py`: `unit_spend`;
  - `services/overview.py`: `committed_total` adds `commissioned_total`, and the label becomes
    "Committed".
- Test: `tests/services/test_commission_money.py`

**Interfaces:**
- Produces:

```python
def record_commission_invoice(s, commission_id: str, *, invoice_ref: str, total: Decimal,
                              actor_id: str) -> list[CostEntry]
def over_quote(s, commission: Commission) -> Decimal | None   # invoiced - quote when > 0
```

Rules:
- **Invoices:**
  - The commission must be `committed` or `cancelled`-with-invoices. The split follows
    `line_shares` scaled to `total`.
  - The kind is `materials` for supply-and-install lines and `labor` otherwise.
  - Entries carry `commission_id`.
  - The existing reference and stage rules apply (reuse `record_invoice`'s checks).
- **Projected spend:** `unit_spend` uses each line's committed share instead of its plan figure.
  - Install-only: `line.materials + share`.
  - Supply-and-install: `share`.
  - Then take `max(that, commission-linked invoices on the line)`.
  - Then apply the existing rule: actual if done, else `max(actual, planned)`.

- [x] **Step 1: Write the failing tests:**
  - `test_invoice_split_by_share_and_kind`;
  - `test_over_quote_flag`;
  - `test_projected_uses_quote_share_not_plan` (plan labor 1200, quote 1500: projected +300);
  - `test_committed_is_pos_plus_commissions`;
  - `test_daily_overspend_uses_new_projection`.
- [x] **Steps 2–4:** run, implement, run `uv run pytest tests/services -q`.
- [x] **Step 5: Commit** "feat: vendor invoices and quotes in committed and projected spend".

### Task 11: Web, PR 2

**Files:**
- Create:
  - `web/routes/vendors.py`;
  - `templates/vendors/index.html`;
  - `templates/tracking/_commissions.html`;
  - `tests/web/access_rows_vendors.py`;
  - `tests/web/test_vendors_web.py`;
  - `tests/web/test_commissions_web.py`.
- Modify:
  - `web/routes/tracking.py`: a vendor column, plus the commission form and routes;
  - `web/routes/approvals.py`: `KIND_LABELS["commission"] = "Vendor quote"`, the inbox text
    "Quote over plan by {amount}", and `decide` dispatching to `decide_commission`;
  - `templates/units/_overview.html`: the over-quote flag;
  - `web/app.py`;
  - `test_access_matrix.py`.

**Interfaces:**
- Produces these routes:
  - `GET /vendors` (pm, admin);
  - `POST /vendors`;
  - `POST /vendors/{vendor_id}`;
  - `POST /vendors/{vendor_id}/active` (admin);
  - `POST /units/{unit_id}/commissions` (form `vendor_id`, `quote`, repeated `task_id`);
  - `POST /units/{unit_id}/commissions/{commission_id}/revise`;
  - `POST /units/{unit_id}/commissions/{commission_id}/cancel`;
  - `POST /units/{unit_id}/commissions/{commission_id}/invoices` (form `invoice_ref`, `total`).
- Task checkboxes sit in the task rows and use `form="commission-form"`, so they're outside a
  nested form.

- [x] **Step 1: Write the failing tests:**
  - `test_pm_commissions_two_tasks_from_tracking`;
  - `test_quote_formats` (Review Focus 3): "$2,400" is accepted as 2400.00; "2.400,00", "-5" and
    "1000000000000" each give a 422 naming the field;
  - `test_second_tab_commission_is_409` (Review Focus 2);
  - `test_am_sees_vendor_quote_in_inbox_and_approves`;
  - `test_leasing_and_inspector_cannot_open_vendors`;
  - access rows for every new route.
- [x] **Steps 2–4:** run, implement, run `uv run pytest tests/web -q`.
- [x] **Step 5: Commit** "feat: vendor pages, commissions on the tracking page, quotes in the
  inbox".

### Task 12: PR 2 checks
- [x] Run the full checks as in Task 6.
- [x] Browser walk: add a vendor; commission paint at plan; commission flooring over plan;
  approve it as the asset manager; record an invoice over the quote; check the overview figures.
- [x] Rule 2, ask before pushing, Rule 1 after the merge, as in Task 6.

---

## PR 3: task order and admin summary (branch `user-testing-batch-4-order`)

### Task 13: The graph scheduler, in `calc/schedule.py`

**Files:**
- Modify: `src/reno_agents/calc/schedule.py`
- Test: `tests/calc/test_schedule_links.py`

**Interfaces:**
- Produces:

```python
class ScheduleLoop(ValueError):
    task_ids: tuple[str, ...]          # the loop, in order
def build_schedule(tasks, start, calendar, hours_per_day=Decimal("8"),
                   links: Sequence[tuple[str, str]] = ()) -> Schedule   # (before_id, after_id)
def project_finish(remaining, today, approval_date, last_done, calendar,
                   hours_per_day=Decimal("8"), links: Sequence[tuple[str, str]] = ()) -> date
```

**The algorithm** (`_plan`):
- **Default edges:** for each trade step that has tasks, every task waits for every task in the
  nearest earlier step that has tasks.
- **Links:** for each link `(a, b)`, where both are in `tasks` (links naming other ids are
  ignored), add `a → b`. If `b`'s step is the nearest earlier step with tasks before `a`'s step, a
  default edge `b → a` exists; remove that one edge.
- **Loops:** detect a cycle with DFS. Raise `ScheduleLoop` with the cycle's task ids. The message
  reads "These tasks would wait for each other: …".
- **Dates:** in topological order (ties broken by `TRADE_ORDER` index, then input order),
  `begin = max(next_workday(start), next_workday(max(pred finish) + 1 day),
  next_workday(materials_ready))`. Then `end = add_working_days(begin, duration)`.

- [x] **Step 1: Write the failing tests:**
  - `test_no_links_matches_trade_order_exactly`: copy today's `_plan` into the test file as
    `_reference_plan`. For 200 seeded random task sets (`random.Random(7)`, 1–12 tasks, random
    trades, hours 1–40, materials dates within 30 days), the old and new schedules are equal.
  - `test_link_within_a_step_serialises`.
  - `test_neighbouring_reversal_paint_after_flooring`.
  - `test_non_neighbouring_reversal_is_a_loop`: fixtures before paint with a flooring task
    raises `ScheduleLoop` naming three tasks.
  - `test_link_to_unknown_id_ignored`.
- [x] **Steps 2–4:** run, implement, run `uv run pytest tests/calc -q`.
- [x] **Step 5: Commit** "feat: the schedule follows 'must finish before' links".

### Task 14: Migration 0010 and `services/task_links.py`

**Files:**
- Create:
  - `db/migrations/versions/0010_task_links.py`;
  - `services/task_links.py`;
  - `tests/db/test_migration_0010.py`;
  - `tests/services/test_task_links.py`.
- Modify:
  - `db/models.py`: `TaskLink`;
  - `services/coordination.py`: `_schedule`, `check_schedule` and `apply_change_request` pass the
    unit's links;
  - `services/daily.py`: `unit_projection` passes the links;
  - `web/unit_view.py`: the roadmap estimate passes the links.
- Regenerate: the schema doc.

**Interfaces:**
- Produces:
  - `TaskLink`: `id`, `unit_id`, `before_task_id`, `after_task_id`, `created_by`, `created_at`.
    Unique on `(before_task_id, after_task_id)`.

```python
MAX_PREDECESSORS = 10; MAX_LINKS_PER_UNIT = 300
def unit_links(s, unit_id: str) -> list[tuple[str, str]]
def add_link(s, unit_id: str, *, before_task_id: str, after_task_id: str,
             actor_id: str, today: date, settings: Settings) -> TaskLink
def remove_link(s, unit_id: str, link_id: str, *, actor_id: str, today: date,
                settings: Settings) -> None
```

- **Who and when:** the unit's PM, while the unit is `approved` or `in_progress`.
- **Refused:**
  - the same task twice: `ValueError("A task can't wait for itself")`;
  - another unit's task: `LookupError`, which is 404;
  - a duplicate link;
  - over the limits;
  - a loop: `ScheduleLoop`, re-raised as `ValueError` naming the tasks' descriptions.
- **Re-planning:** on add or remove, the unit's unfinished tasks are re-planned from
  `max(today, start)` with the links. The baseline is not touched.
- **Activity:** `task_link_added`, `task_link_removed`.

- [x] **Step 1: Write the failing tests:**
  - the migration up and down tests;
  - `test_add_link_replans_unfinished_tasks`;
  - `test_self_link_refused` (Review Focus 5);
  - `test_other_units_task_is_lookup_error` (Review Focus 5);
  - `test_loop_refused_with_descriptions`;
  - `test_eleventh_predecessor_refused`;
  - `test_change_request_schedule_respects_links`;
  - `test_daily_projection_respects_links`.
- [x] **Steps 2–4:** run, implement, run `uv run pytest tests/services tests/db -q`.
- [x] **Step 5: Commit** "feat: 'must finish before' links between a unit's tasks".

### Task 15: The admin vendor summary, and the daily summary line

**Files:**
- Create:
  - `services/vendor_summary.py`;
  - `templates/vendors/summary.html`;
  - `templates/vendors/vendor.html`;
  - `tests/services/test_vendor_summary.py`.
- Modify:
  - `web/routes/vendors.py`: `GET /vendors/summary` and `GET /vendors/{vendor_id}/summary`,
    both admin only;
  - `services/daily.py`: a fact `vendors_late_or_blocked: int` plus names, and a line in
    `_render`;
  - the access rows.

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class VendorRow:
    vendor_id: str; name: str; units_open: int; open_tasks: int; late_tasks: int
    blocked_tasks: int; committed: Decimal; invoiced: Decimal; over_quote: Decimal
def vendor_summary(s, *, today: date) -> list[VendorRow]          # sorted by late desc, name
def vendor_commissions(s, vendor_id: str) -> list[Commission]     # grouped by unit in the template
```

- A task counts as **late** when it isn't done and `planned_finish < today`.
- The daily summary line is "Vendors with late or blocked tasks: {n} ({names})". It's written by
  code, not the model, and the count is in the facts, so `vet_highlights` stays valid.

- [x] **Step 1: Write the failing tests:**
  - `test_summary_counts_open_late_blocked_and_money`;
  - `test_summary_admin_only` (web, with a PM getting 403);
  - `test_daily_summary_has_vendor_line`.
- [x] **Steps 2–4:** run, implement, run.
- [x] **Step 5: Commit** "feat: an admin vendor summary and a daily summary line".

### Task 16: Web for links

**Files:**
- Modify: `web/routes/tracking.py`, `templates/tracking/page.html`, `tests/web/access_rows_tracking.py`
- Test: `tests/web/test_task_links_web.py`

**Interfaces:**
- Produces:
  - `POST /units/{unit_id}/tasks/{task_id}/links` (form `before_task_id`);
  - `POST /units/{unit_id}/links/{link_id}/delete`.
- Each task row lists "Must finish first:" with remove buttons, plus a select of the unit's
  other tasks. A refused link is 422, and the message names the tasks.

- [x] **Step 1: Write the failing tests:**
  - `test_pm_adds_and_removes_link_from_tracking`;
  - `test_loop_message_shown`;
  - `test_crafted_post_other_units_task_404` (Review Focus 5);
  - access rows.
- [x] **Steps 2–4:** run, implement, run `uv run pytest tests/web -q`.
- [x] **Step 5: Commit** "feat: set task order on the progress page".

### Task 17: PR 3 checks
- [x] Run the full checks as in Task 6.
- [x] Browser walk: add a link that reverses paint and flooring; see the dates move and the slip
  show; try a loop; open the admin vendor summary.
- [x] Rule 2, ask before pushing.
- [x] Rule 1 after the merge:
  - update system design §10, the reopened non-goals;
  - mark the design shipped;
  - move this plan to `completed/`.
