# User Testing Batch 3: The Plan Page Implementation Plan

> **Outcome (2026-12-10):** shipped in PR #19 (line editing, supply and install, labor rates, unit
> budget) and PR #20 (list view, grouping and sorting, budget bar). Follow-up in PR #31: photo links
> open with the issue boxes drawn. Open Lows are TD-030, TD-037, TD-038, TD-047 and TD-048.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Before a scope is submitted, the PM can edit any field of any line, add and delete
hand-added lines, price a line as supply and install or with their own labor rate, and set a unit
budget that only tightens approval. An asset manager can edit a scope waiting for them, then
decide it. The plan page gains a list view, grouping and sorting, and a budget bar.

**Architecture:**
- **Two PRs.**
  - **PR 1 (Tasks 1–9), money and data:** one migration (`0007`), new pricing helpers, line
    editing services, budget rules, the Planner re-run rule, downstream changes, and the edit
    panel.
  - **PR 2 (Tasks 10–13), presentation:** list view, grouping and sorting, and the budget bar.
    No migration.
- **The line is the source of truth.** Every field change goes through one service,
  `edit_line`, which re-prices the line in code and writes an activity row of old and new
  values.
- **The plan form keeps only "included".** It still auto-saves as it does today. The route
  builds the `ScopeSelection` from the stored lines plus the checkboxes (`selection_from_rows`),
  so `submit_scope` and `save_scope_draft` keep their signatures.
- **The budget folds into the existing guard.** The approval threshold passed to the lifecycle
  is `min(company limit, unit budget)`, so `lifecycle.py` doesn't change.

**Tech Stack:** Python 3.11, FastAPI, Jinja2, htmx 2 (vendored), SQLAlchemy, Alembic, pytest,
ruff, mypy, uv.

**Spec:** [docs/design-docs/user-testing-2026-12.md](../../design-docs/user-testing-2026-12.md) § Batch 3 design

## Global Constraints

- **CSP.** No inline `<script>`, no `style=` attributes and no `on*=` handlers. The budget bar's
  geometry goes in SVG attributes.
- **Templates.** Jinja2 autoescape stays on. Never use `|safe` on user, model or file text.
- **Changes.** Every state change is a POST with a CSRF token. Roles are checked in the route and
  again in the service. Line ids are looked up through the unit, so another unit's line gives
  404. Every new route gets a row in `tests/web/access_rows_plan.py`.
- **Who edits a line, and when.**
  - **The unit's PM** while the unit is `planned`.
  - **An active `asset_manager`** while the unit is `awaiting_am_approval`, provided they may
    decide its pending scope approval (they didn't request it).
  - Nobody else, and no other stage.
- **Money is computed by code only.** Use `line_cost_at_rate` or `price_line`. Never take a
  total from a form.
  - Prices and rates are ≥ 0, and a line's figures must stay at or under `MAX_ESTIMATE`.
  - Quantity is > 0 and ≤ `MAX_MEASURED_QTY`.
  - A scope total is ≤ `MAX_SCOPE_TOTAL`.
- **Limits:** description 1–300 characters (`DESCRIPTION_MAX`), cleaned with `clean_text`; at
  most 100 hand-added lines per unit (`MAX_MANUAL_LINES = 100`).
- **Tier floor.** The tier of a line linked to an issue must be ≥
  `apply_floor(Tier.LOW, issue.severity, ref.tier_rules)`. A line with no issue has no floor.
- **Catalog only for items.** An install-only line's item is a SKU in
  `ref.catalog.active(today)`. Purchase orders only ever list such items.
- **Prompts.** Nothing a person types on the plan page is sent to the Planner. Descriptions reach
  the QA agent only through the existing `_free_text`.
- **Budget.** The approval limit is `min(settings.approval_threshold, unit.budget)`, and a scope
  at or under it is approved automatically.
  - Over the budget, the approval shows "over budget by" the difference.
  - Once a unit has any scope `Approval`, the PM may only set a budget ≤ the current one, or set
    one where there was none.
  - An asset manager deciding the unit's approval may set any value or clear it.
- **Activity actions** (exact strings): `scope_line_edited`, `scope_line_added`,
  `scope_line_deleted`, `scope_lines_included`, `unit_budget_changed`.
- **Migrations** never import app code. Don't edit earlier migrations.
- **Checks that must pass:** `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run mypy src` and `uv run pytest`. The two local config test failures caused by a
  developer `.env` are known (fixed on `claude/vibrant-nobel-f53451`).
- **Branches.**
  - PR 1 is built on `user-testing-batch-3`, cut from `design/user-testing-batch-3` so the
    design doc travels with it.
  - PR 2 is built on `user-testing-batch-3-views`, cut from `main` after PR 1 merges.

## Review Focus

1. **Two tabs.** The PM saves a line in one tab, then ticks a box in an older tab. The older tab
   is refused with the reload message, and nothing is overwritten. (Task 7)
2. **An item retired mid-edit.** The item was active when the panel opened but isn't when it's
   saved. The save is refused with a field error naming the item. (Task 3)
3. **Budget typed as `$12,000` or `12000.5.5`.** `$`, commas and spaces are stripped. Anything
   still not a number gets a field error, never a 500. (Task 8)
4. **A crafted POST.** A POST that deletes a Planner line, edits another unit's line, or edits
   after the asset manager has decided is refused (409 or 404), and nothing is written.
   (Tasks 3 and 7)
5. **Switching back to Install only.** When a supply-and-install line goes back to install only,
   its price is cleared. The line then needs an item or an estimate and a labor rate before
   submit. (Task 3)

---

## PR 1: editing, pricing and the budget

### Task 1: Migration 0007 and models

**Files:**
- Create: `src/reno_agents/db/migrations/versions/0007_plan_editing.py`
- Modify: `src/reno_agents/db/models.py` (`Unit`, `ScopeLine`, `Approval`)
- Modify: `docs/generated/db-schema.md` (regenerate: `uv run python scripts/gen_db_schema.py`)
- Test: `tests/db/test_migration_0007.py` (follow `tests/db/test_migration_0006.py`)

**Interfaces:**
- Produces:
  - `Unit.budget: Mapped[Decimal | None]`
  - `ScopeLine`:
    - `supply_install: Mapped[bool]` (default False)
    - `si_price: Mapped[Decimal | None]`
    - `labor_rate: Mapped[Decimal | None]`
    - `labor_rate_overridden: Mapped[bool]` (default False)
    - `source: Mapped[str]` (default `"planner"`)
    - `planner_original: Mapped[dict[str, Any] | None]` (JSON)
    - `edited_by: Mapped[str | None]` (FK `users.id`)
    - `edited_at: Mapped[datetime | None]`
  - `Approval.budget: Mapped[Decimal | None]`
  - Money columns use the existing money `DecimalType`. `labor_rate` uses the quantity-style
    6-decimal type.

- [x] **Step 1: Write the failing test.**
  - `test_0007_upgrade_adds_columns_with_defaults`: an existing scope line reads
    `source == "planner"`, `supply_install is False`, `labor_rate_overridden is False`, and
    `planner_original is None`. An existing unit reads `budget is None`.
  - `test_0007_downgrade_drops_columns`.
- [x] **Step 2: Run it and see it fail.** Run: `uv run pytest tests/db/test_migration_0007.py -v`.
  Expected: FAIL (no revision 0007).
- [x] **Step 3: Write the migration** (`down_revision = "0006"`), with server defaults for the
  NOT NULL columns, and add the model fields.
- [x] **Step 4: Run the test and the migration suite.** Run:
  `uv run pytest tests/db -v`. Expected: PASS.
- [x] **Step 5: Regenerate the schema doc, then commit:**
  `feat: migration 0007 for plan editing and the unit budget`.

### Task 2: Pricing core

**Files:**
- Modify: `src/reno_agents/calc/costing.py`
- Modify: `src/reno_agents/services/planning.py` (`_priced_line`, `_placeholder`, `_labor`
  callers, `_checked_choices`)
- Test: `tests/calc/test_costing.py`, `tests/services/test_planning.py`

**Interfaces:**
- Produces, in `calc/costing.py`:
  - `line_cost_at_rate(measured_qty: Decimal, item: InventoryItem | None, rate: Decimal | None,
    estimate: Decimal | None = None) -> LineCost`. Labor is `rate × qty`, or 0 when `rate` is
    None. `line_cost` delegates to it with `labor.rate`.
  - `class MissingPrice(Exception)` and `class MissingLaborRate(Exception)`.
  - `approval_limit(threshold: Decimal, budget: Decimal | None) -> Decimal` returns
    `min(threshold, budget)`, or `threshold` when there's no budget.
  - `over_budget(total: Decimal, budget: Decimal | None) -> Decimal | None` returns the excess
    (`total - budget`) when it's > 0, else None.
- Produces, in `services/planning.py`:
  - `effective_labor_rate(line: ScopeLine, ref: Reference) -> Decimal | None` returns
    `line.labor_rate` if set, else the company rate for `line.task_code`, else None.
  - `price_line(line: ScopeLine, *, item: InventoryItem | None, ref: Reference) -> LineCost`:
    - supply and install: needs `si_price`, else `MissingPrice`. Returns
      `LineCost(None, materials=si_price, labor=0, total=si_price)`.
    - install only: `line_cost_at_rate(qty, item, effective_labor_rate(...), estimate=pm_estimate
      if procurement_needed else None)`.
  - `snapshot(line: ScopeLine) -> dict[str, str | bool | None]`, the editable fields as strings:
    `description`, `room`, `tier`, `task_code`, `measured_qty`, `qty_unit`, `supply_install`,
    `primary_sku`, `labor_rate`, `si_price`, `pm_estimate`, `included`.

- [x] **Step 1: Write the failing tests.**
  - `test_line_cost_at_rate_zero_rate_counts_as_entered`: rate `Decimal("0")` gives labor 0.00.
  - `test_approval_limit_only_tightens`:
    - `approval_limit(15000, 12000) == 12000`;
    - `approval_limit(15000, 60000) == 15000`;
    - `approval_limit(15000, None) == 15000`.
  - `test_over_budget`: `over_budget(12500, 12000) == 500`, `over_budget(12000, 12000) is None`,
    `over_budget(1, None) is None`.
  - `test_price_line_supply_install`: an S/I line with `si_price=780` gives total 780.00, labor 0
    and `purchase_qty` None. With no price it raises `MissingPrice`.
  - `test_price_line_override_beats_company_rate`: `labor_rate=4.50` × 12 sq ft gives labor
    54.00, even though the task has a company rate.
  - `test_reconcile_sets_source_original_and_rate`: lines from `run_planning` have
    `source == "planner"`, `labor_rate` equal to the company rate (or None), and
    `planner_original == snapshot(line)`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.** `_priced_line` and `_placeholder` set `source`, `labor_rate` and
  `planner_original`. Every planning pricing path calls `price_line` (or `line_cost_at_rate`
  with `effective_labor_rate`), not `_labor`.
- [x] **Step 4: Run** `uv run pytest tests/calc tests/services/test_planning.py -v`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: price lines from their own labor rate or a supply-and-install
  price`.

### Task 3: Line editing services

**Files:**
- Create: `src/reno_agents/services/scope_edit.py`
- Test: `tests/services/test_scope_edit.py`

**Interfaces:**
- Consumes: `price_line` and `snapshot` (Task 2), and `lock_unit`, `_active_user_with_role` and
  `clean_text` from `planning.py`. Make the last two public, as `active_user_with_role` and
  `clean_text` (already public), and update their callers.
- Produces:
  ```python
  @dataclass(frozen=True)
  class LineEdit:
      description: str
      room: str               # normalized with media.intake.normalize_room; must be in ROOMS
      tier: Tier
      task_code: str | None   # must be in ref.labor or None
      measured_qty: Decimal
      qty_unit: str           # norm_unit; 1..UNIT_MAX
      supply_install: bool
      sku: str | None         # install only: active catalog SKU, or None = procurement needed
      estimate: Decimal | None   # procurement-needed materials estimate
      labor_rate: Decimal | None # None = use the company rate
      si_price: Decimal | None
      included: bool
      issue_id: str | None    # add_line only; edit_line keeps the line's issue

  class LineEditError(ValueError):  # .errors: dict[str, str], field name -> message
  class StaleLine(Exception): ...

  def editor_role(s, unit_id: str, actor_id: str) -> Literal["pm", "asset_manager"]
  def edit_line(s, line_id: str, edit: LineEdit, *, actor_id: str, expected: str,
                ref: Reference, today: date) -> ScopeLine
  def add_line(s, unit_id: str, edit: LineEdit, *, actor_id: str,
               ref: Reference, today: date) -> ScopeLine
  def delete_line(s, line_id: str, *, actor_id: str, expected: str) -> None
  def line_version(line: ScopeLine) -> str   # sha256 of snapshot(line) + edited_at, first 16 hex
  def line_history(s, line_id: str) -> list[Activity]   # scope_line_* rows for this line, newest first
  ```
- Rules:
  - **Permissions.** `editor_role` locks the unit, then raises `PermissionError` unless the
    actor matches the "who edits" rule in Global Constraints. An asset manager also needs a
    `pending` scope approval they didn't request.
  - **Staleness.** `expected != line_version(line)` raises `StaleLine`. Only proposed,
    non-change-request lines of the unit can be edited or deleted; any other line raises
    `LookupError`.
  - **Validation.** All of it runs before anything is written, and every error goes into
    `LineEditError.errors`, keyed by the form's field name.
  - **Picking an item outside the line's group.** The line takes that item's
    `substitution_group`. Its `fallback_skus` are the other active items of that group, as
    `coordination.link_procurement_item` sets them.
  - **Supply and install.** It clears `primary_sku`, `fallback_skus`, `pm_estimate`,
    `purchase_qty` and the labor rate, and sets `procurement_needed=False`. Switching back to
    install only clears `si_price`.
  - **Labor rate.** A typed rate sets `labor_rate_overridden=True`. A blank one reverts to the
    company rate (`labor_rate` = company rate or None, `overridden=False`).
  - **Writing an edit:**
    - re-price with `price_line`;
    - store the costs;
    - set `edited_by` and `edited_at`;
    - refresh the flags (`unit_mismatch`, `labor_rate_missing`);
    - log `scope_line_edited` with `detail={"line_id": ..., "changes": {field: [old, new]}}`,
      covering only the fields that changed. If nothing changed, write nothing.
  - **Asset manager edits.** Keep `approval_id` equal to the pending approval's id when the line
    is included, and None when it isn't. Then set `approval.total` to the sum of the included
    lines with that approval. A total of 0, or one over `MAX_SCOPE_TOTAL`, raises
    `LineEditError`.
  - **`add_line`.**
    - It needs a description and a room.
    - An `issue_id` must be one of the unit's open issues, and then that issue's floor applies.
    - Over `MAX_MANUAL_LINES` raises `LineEditError({"_": ...})`.
    - The line is stored with `source="manual"`, `planner_original=None`, touched, and logged as
      `scope_line_added`.
  - **`delete_line`.** Only `source == "manual"` lines can be deleted; a Planner line raises
    `PermissionError`. It logs `scope_line_deleted` with the line's snapshot.
  - **Missing price or rate.** These aren't errors here: a draft may be incomplete.

- [x] **Step 1: Write the failing tests** (`tests/services/test_scope_edit.py`):
  - `test_pm_edits_every_field_and_history_records_old_new`;
  - `test_am_edits_pending_scope_and_approval_total_follows`;
  - `test_am_who_requested_cannot_edit`, `test_am_cannot_edit_after_decision` (approved or
    rejected raises `PermissionError`), and `test_pm_cannot_edit_while_awaiting`;
  - `test_tier_below_floor_refused`: a safety issue's line moved to `low` gives
    `errors["tier"]`;
  - `test_item_outside_group_moves_group_and_fallbacks`;
  - `test_inactive_item_refused` (Review Focus 2);
  - `test_supply_install_clears_item_and_rate`, and
    `test_back_to_install_only_clears_price_and_needs_item` (Review Focus 5);
  - `test_blank_rate_reverts_to_company_rate`;
  - `test_stale_version_refused_and_nothing_written`;
  - `test_other_units_line_is_lookup_error` (Review Focus 4);
  - `test_add_line_needs_room_and_description`, `test_add_line_issue_floor_applies` and
    `test_add_line_cap_100`;
  - `test_delete_planner_line_refused` and `test_delete_manual_line_logs_snapshot`;
  - `test_description_over_300_refused` and `test_qty_zero_refused`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement `scope_edit.py`.**
- [x] **Step 4: Run** `uv run pytest tests/services/test_scope_edit.py -v`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: edit, add and delete scope lines with a traced history`.

### Task 4: Submit rules and the unit budget

**Files:**
- Modify: `src/reno_agents/services/planning.py` (`submit_scope`, `save_scope_draft`,
  `_write_choices`)
- Create: `set_budget` in `src/reno_agents/services/planning.py`
- Test: `tests/services/test_planning.py`, `tests/services/test_budget.py`

**Interfaces:**
- Consumes: `approval_limit`, `MissingPrice`, `MissingLaborRate` and `effective_labor_rate`
  (Task 2), and `editor_role` (Task 3).
- Produces:
  - `set_budget(s, unit_id: str, budget: Decimal | None, *, actor_id: str) -> None`, which
    raises `PermissionError`, `ValueError` or `BudgetLocked(ValueError)`.
  - `BUDGET_STAGES_PM = (Stage.DRAFT, Stage.ASSESSED, Stage.PLANNED)`.
- Rules:
  - **`submit_scope`** refuses an included line in either of these cases, before anything is
    written:
    - a supply-and-install line with no `si_price` (`MissingPrice`);
    - an install-only line where `effective_labor_rate` is None (`MissingLaborRate`).
  - **The approval limit.** `TransitionContext.approval_threshold` becomes
    `approval_limit(settings.approval_threshold, unit.budget)`, and `Approval.budget =
    unit.budget` is stored at each submission.
  - **`save_scope_draft`.** A change to `included` on a line sets that line's `edited_by` and
    `edited_at`. One `scope_lines_included` row is logged per save that changes anything, with
    `detail={"changes": {line_id: [old, new]}}`.
  - **Who may change the budget.** The unit's PM in `BUDGET_STAGES_PM`. An asset manager may
    in `awaiting_am_approval`, under the same rule as `editor_role`. Anyone else gets
    `PermissionError`; any other stage gets `ValueError`.
  - **The PM's lock.** Once any `Approval(kind="scope")` exists for the unit, the PM may only
    set a budget when it's not None and either the current budget is None or the new one ≤ the
    current one. Otherwise `BudgetLocked`.
  - **Valid values.** A budget is > 0 and ≤ `MAX_SCOPE_TOTAL`, or None.
  - **Logging.** Each change logs `unit_budget_changed` with `{"old": ..., "new": ...}`.

- [x] **Step 1: Write the failing tests:**
  - `test_submit_refuses_si_line_without_price`;
  - `test_submit_refuses_missing_labor_rate`, and `test_submit_accepts_rate_typed_as_zero`;
  - `test_budget_tightens_auto_approval`: budget 10,000 and total 12,000 go to the asset
    manager, with `Approval.budget == 10000`.
  - `test_budget_above_limit_does_not_loosen`: budget 60,000 and total 20,000 still go to the
    asset manager.
  - `test_no_budget_uses_company_limit`.
  - `test_pm_can_lower_not_raise_or_clear_after_submit`: also after a send-back to `planned`.
  - `test_pm_may_set_budget_where_none_after_submit`.
  - `test_am_deciding_may_raise_or_clear`.
  - `test_budget_must_be_positive`.
  - `test_draft_include_change_marks_touched_and_logs_once`.
  - Update the existing tests that submit lines with no labor rate: give their fixtures a task
    code with a rate, or an explicit rate.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/services tests/qa tests/e2e -q`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: a unit budget that only tightens approval, and submit needs
  every price`.

### Task 5: Re-running the Planner keeps touched lines

**Files:**
- Modify: `src/reno_agents/services/planning.py` (`run_planning`)
- Modify: `src/reno_agents/web/routes/plan.py` (`FLAG_LABELS`)
- Test: `tests/services/test_planning.py`

**Interfaces:**
- Produces: `FLAG_ISSUE_REMOVED = "issue_removed"`, labelled "Its issue was removed".
- Rule:
  - A line is **kept** when it's proposed, not a change request, and either touched
    (`edited_at` set, or `source == "manual"`) or linked to an issue that has a touched line.
  - Kept lines are never deleted.
  - The Planner is called only with open issues that have no kept line. If there are none, no
    model call is made, and the stage event still applies.
  - A kept line whose issue is now removed gets `FLAG_ISSUE_REMOVED`.

- [x] **Step 1: Write the failing tests:**
  - `test_rerun_keeps_touched_and_siblings_replans_rest`: issue A has one edited line and one
    untouched; issue B is untouched. Both of A's lines survive unchanged, B's are replaced, and
    the fake Planner receives only B.
  - `test_rerun_keeps_manual_lines`.
  - `test_rerun_with_everything_kept_makes_no_model_call`.
  - `test_kept_line_of_removed_issue_flagged`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/services/test_planning.py -v`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: re-running the Planner keeps lines people touched`.

### Task 6: Downstream (change requests, QA, tracking, purchase orders)

**Files:**
- Modify: `src/reno_agents/services/coordination.py` (`ChangeLine`, `_change_line`,
  `submit_change_request`, `apply_change_request`'s re-check at line ~1097)
- Modify: `src/reno_agents/services/qa_review.py` (the LINE row)
- Modify: `src/reno_agents/web/routes/tracking.py` and `templates/tracking/page.html`
- Test: `tests/services/test_coordination.py`, `tests/services/test_qa_review.py`,
  `tests/web/test_tracking.py`

**Interfaces:**
- `ChangeLine` gains `supply_install: bool = False`, `si_price: Decimal | None = None` and
  `labor_rate: Decimal | None = None`. They're priced through `price_line`, with the same
  missing-price and missing-rate refusals as submit.
- **The budget rule for change requests.** A request needs the asset manager when
  `change_request_needs_asset_manager(...)` is true, or when `over_budget(new_total,
  unit.budget)` isn't None. Apply it in both places that call the former.
- **The QA LINE row.** For a supply-and-install line, the installed text is exactly
  `supplied and installed by the contractor`.
- **Tracking.** A supply-and-install line shows no installed-item form. Its costs of either kind
  count against its total, as today.

- [x] **Step 1: Write the failing tests:**
  - `test_change_request_si_line_priced_and_no_po`;
  - `test_change_request_custom_rate`;
  - `test_change_request_over_budget_goes_to_am_every_time`: the unit is already over budget,
    and a $10 request is still pending.
  - `test_qa_row_names_supply_and_install`;
  - `test_si_line_never_on_a_po`: on approval, the purchase orders list no supply-and-install
    line.
  - `test_tracking_si_line_has_no_installed_form`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/services tests/web/test_tracking.py -q`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: supply-and-install lines and the budget through change
  requests, QA and tracking`.

### Task 7: The edit panel on the plan page

**Files:**
- Modify: `src/reno_agents/web/routes/plan.py`
- Create: `src/reno_agents/web/templates/plan/_line.html` and `plan/_edit_panel.html`
- Modify: `src/reno_agents/web/templates/plan/plan.html`, `static/plan.js` and `static/plan.css`
- Modify: `tests/web/access_rows_plan.py` and `tests/web/plan_support.py`
- Test: `tests/web/test_plan_edit.py`

**Interfaces:**
- Consumes: Task 3's services, and `line_version` and `line_history`.
- Routes, each answering 404 for a line not on this unit and 409 (`STALE_MESSAGE`) on
  `StaleLine`:
  - `POST /units/{unit_id}/plan/lines`: add a line.
  - `POST /units/{unit_id}/plan/lines/{line_id}`: edit, with hidden `line_seen` =
    `line_version`.
  - `POST /units/{unit_id}/plan/lines/{line_id}/delete`: hidden `line_seen`.
- **Form field names:** `description`, `room`, `tier`, `task_code`, `quantity`, `qty_unit`,
  `supply` (`install` or `supply_install`), `sku` (empty = procurement needed), `estimate`,
  `labor_rate`, `si_price`, `included` and `issue_id` (add only).
  - Money fields accept `$`, commas and spaces.
  - A bad value comes back as `LineEditError.errors[field]`, re-rendering the panel with 422.
- **Responses:**
  - With htmx, the re-rendered `_line.html` plus out-of-band swaps of `#plan-total` and
    `#choices-seen`, so the plan form's next auto-save isn't stale.
  - Without htmx, a 303 to `/units/{unit_id}/plan#line-{id}`.
- **Markup.** Each line card is `_line.html`.
  - The include checkbox stays in `.plan-form` (PM only, as today).
  - The panel is a `<details>` "Edit line". Its fields belong to a `<form id="edit-{line_id}">`
    rendered **outside** `.plan-form`, through the `form="edit-{line_id}"` attribute. HTML
    doesn't allow nested forms.
  - The plan form's `hx-trigger` ignores events from fields whose `form` isn't the plan form.
- **The panel shows:**
  - "Planner: …" for each field that differs from `planner_original`;
  - the change history from `line_history`: who, when, field and old → new;
  - "Rate overridden" when `labor_rate_overridden`.
- **The page.**
  - The inline swap `<select>` and estimate `<input>` move into the panel.
  - The plan form now sends only `include` values. The route builds the selection with
    included ids from the form and swaps and estimates from `selection_from_rows`.
  - `price_selection` uses `price_line`. Its "needs a price" list in the total box also names
    included lines missing a supply-and-install price or a labor rate.
- **Who sees the panel.** The PM while `planned`; an asset manager allowed by `editor_role`
  while awaiting (they get the panel's `included` field instead of the card checkbox). Anyone
  else sees read-only cards.
- **"Add line"** opens the same panel, empty, at the end of the page.
- **Access rows:**
  - `pm` may add, edit and delete in the `planned` stage;
  - `asset_manager` may add, edit and delete in `awaiting_am_approval`;
  - every other role gets 403.

- [x] **Step 1: Write the failing tests** (`tests/web/test_plan_edit.py`):
  - `test_pm_edits_line_and_total_updates`;
  - `test_htmx_edit_returns_line_and_oob_total_and_choices_seen`;
  - `test_old_tab_checkbox_after_panel_save_is_stale` (Review Focus 1);
  - `test_am_edits_awaiting_scope_then_approves`;
  - `test_edit_errors_return_422_with_field_message`;
  - `test_money_field_accepts_dollar_and_commas`;
  - `test_crafted_delete_of_planner_line_409_or_403` and `test_edit_other_units_line_404`;
  - `test_no_js_edit_redirects_to_line_anchor`;
  - `test_total_box_lists_missing_rate_and_si_price`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/web -q`. Expected: PASS, including
  `test_access_matrix.py`.
- [x] **Step 5: Commit:** `feat: edit, add and delete plan lines from the plan page`.

### Task 8: The budget form, approval banners and the change-request form

**Files:**
- Create: `src/reno_agents/web/templates/plan/_budget_form.html`
- Modify: `src/reno_agents/web/routes/uploads.py` and `templates/uploads/page.html`, to show the
  form
- Modify: `src/reno_agents/web/routes/plan.py`, `templates/plan/plan.html` and
  `templates/approvals/inbox.html`
- Modify: `src/reno_agents/web/routes/changes.py` and `templates/changes/new.html`
- Modify: `tests/web/access_rows_plan.py`
- Test: `tests/web/test_budget.py`, `tests/web/test_changes.py`

**Interfaces:**
- Consumes: `set_budget` and `BudgetLocked` (Task 4), and `over_budget` (Task 2).
- **Route:** `POST /units/{unit_id}/budget`, with a field `budget`, where blank means clear. It
  answers 303 back to the `back` page (`upload` or `plan`; anything else means `plan`). A bad
  value or `BudgetLocked` re-renders that page with 422 and the message.
  - **`BudgetLocked` message:** "After the scope has been submitted, the budget can only be
    lowered."
- **Where the form shows:**
  - on the upload page for the unit's PM in `BUDGET_STAGES_PM`;
  - on the plan page for the PM (in `planned`) and for an asset manager allowed while awaiting.
- **Banners.** Awaiting and decided approvals with `over_budget(approval.total,
  approval.budget)` show "Over budget by {currency} {amount}." This applies on the plan page and
  on each inbox item.
- **The change-request form** gains `supply`, `si_price` and `labor_rate`, using the same parsing
  as Task 7.
- **Access rows:**
  - `pm` may change the budget in `draft`, `assessed` and `planned`;
  - `asset_manager` may in `awaiting_am_approval`;
  - every other role gets 403.

- [x] **Step 1: Write the failing tests:**
  - `test_pm_sets_budget_on_upload_page`;
  - `test_budget_dollar_commas_parsed` and `test_budget_garbage_is_422` (Review Focus 3);
  - `test_budget_raise_after_submit_shows_locked_message`;
  - `test_inbox_shows_over_budget_by`;
  - `test_change_request_form_supply_install`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/web -q`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: the unit budget on the upload and plan pages, and over-budget
  approvals`.

### Task 9: PR 1 checks and handover

- [x] **Step 1: Run every check** in Global Constraints. Expected: all pass, apart from the known
  `.env` config failures.
- [x] **Step 2: Walk it in the browser** with the sample data:
  - set a budget;
  - assess and plan;
  - edit a line to supply and install;
  - override a rate;
  - add and delete a line;
  - re-run the Planner and see the edits kept;
  - submit over budget;
  - as the asset manager, edit and approve;
  - confirm the purchase orders have no supply-and-install line.
- [x] **Step 3: Run the two QA agents in parallel** (CLAUDE.md Rule 2). Fix every Critical and
  High finding, then re-run the affected agent.
- [x] **Step 4: Ask the owner** before pushing `user-testing-batch-3` and opening PR 1. After it
  merges, do the Rule 1 docs sync:
  - `web-app.md`;
  - `SECURITY.md` (who edits, and the budget rule);
  - `db-schema.md`;
  - the tech-debt tracker, for any open Low findings;
  - this plan's PR 1 status.

## PR 2: views, grouping and the budget bar

### Task 10: Grouping, sorting and the remembered view

**Files:**
- Create: `src/reno_agents/web/plan_view.py`
- Test: `tests/web/test_plan_view.py`

**Interfaces:**
- Consumes: `LineView` from `routes/plan.py`. Add `tier: str`, `room_key: str`,
  `total_value: Decimal` and `needs_attention: bool` to it. `needs_attention` is true when the
  line needs a price or a rate, or has any flag.
- Produces:
  ```python
  VIEWS = ("tiers", "list"); GROUPS = ("tier", "room"); SORTS = ("room", "tier", "total", "attention")
  @dataclass(frozen=True)
  class ViewChoice: view: str; group: str; sort: str      # defaults: tiers, tier, room
  def parse_view(query: Mapping[str, str], cookie: str | None) -> ViewChoice   # query > cookie > default; unknown values ignored
  def cookie_value(choice: ViewChoice) -> str              # "tiers.tier.room"
  @dataclass(frozen=True)
  class LineGroup: key: str; label: str; count: int; subtotal: str; lines: list[LineView]
  def group_lines(lines: Sequence[LineView], choice: ViewChoice) -> list[LineGroup]
  ```
- **Grouping.**
  - Tier groups come in the order High, Medium, Low. Room groups follow the room list order,
    with "No room" last.
  - A subtotal counts included lines only.
- **Sorting.**
  - `total` sorts descending; `attention` puts lines that need attention first, then sorts by
    room.
  - Ties keep the line id order, so the result is stable.
- **The Tiers view** is always three tier columns. With `group=room`, each column gets room
  subheadings.
- **The cookie.** `plan_view` is set on the plan page response whenever the query names any
  choice: `Path=/units`, `SameSite=Lax`, `HttpOnly`, max-age 1 year.

- [x] **Step 1: Write the failing tests:**
  - `test_parse_view_query_beats_cookie_and_ignores_unknown`;
  - `test_group_by_room_order_and_subtotals_included_only`;
  - `test_sort_attention_first_then_room_stable`;
  - `test_tiers_view_with_room_grouping_subheads_each_column`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/web/test_plan_view.py -v`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: group and sort plan lines, remembered per browser`.

### Task 11: The list view and the controls

**Files:**
- Create: `src/reno_agents/web/templates/plan/_list.html` and `plan/_controls.html`
- Modify: `templates/plan/plan.html`, `routes/plan.py` (`plan_page` reads `ViewChoice` and sets
  the cookie) and `static/plan.css`
- Test: `tests/web/test_plan.py`

**Interfaces:**
- **The controls.** A GET form with `view`, `group` and `sort` controls, plus a submit button
  (works without JavaScript). The current choices are marked with `aria-current` or `checked`.
- **The list.** A `<table>` with one row per line and these columns: Included, Tier, Room,
  Description, Quantity, Supply, Rate or price, Total, Flags. Rows sit under group header rows
  that show the count and subtotal.
  - The row's "Edit line" opens the same `_edit_panel.html` from Task 7, in a row beneath it.
  - The include checkbox keeps the plan form's auto-save.

- [x] **Step 1: Write the failing tests:**
  - `test_list_view_renders_rows_and_group_headers`;
  - `test_controls_work_without_js_via_query`;
  - `test_list_view_include_checkbox_still_autosaves`;
  - `test_edit_panel_from_list_row_saves`.
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/web -q`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: a list view of the plan with grouping and sorting controls`.

### Task 12: The budget bar

**Files:**
- Create: `src/reno_agents/web/templates/plan/_budget_bar.html`
- Modify: `src/reno_agents/web/plan_view.py`, `templates/plan/_total.html` (so the bar refreshes
  with the total) and `static/plan.css`
- Test: `tests/web/test_plan_view.py` and `tests/web/test_plan.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class BarSegment: tier: str; x: int; width: int            # SVG units, viewBox 0 0 1000 24
  @dataclass(frozen=True)
  class BudgetBar: segments: list[BarSegment]; budget_x: int | None; limit_x: int
                   over: bool; text: str
  def budget_bar(included_by_tier: Mapping[str, Decimal], budget: Decimal | None,
                 limit: Decimal) -> BudgetBar
  ```
- **The scale** is `max(included total, limit, budget or 0)`, mapped to 1000 units.
- **Segments** run High, then Medium, then Low, left to right.
- **`over`** is true when the total is over `approval_limit(limit, budget)`.
- **`text`** is exactly:
  - with a budget: `"{cur} {total} included · budget {cur} {budget} · company limit {cur} {limit}"`;
  - without one: `"{cur} {total} included · company limit {cur} {limit}"`.
- **The SVG** uses only attributes. `over` adds a class that turns the segments red. The text is
  rendered as text below the bar, and the SVG gets `role="img"` and `aria-label` = `text`.

- [x] **Step 1: Write the failing tests:**
  - `test_budget_bar_scale_and_marks`: total 9,420, budget 12,000 and limit 15,000 give a
    `limit_x` of 1000, a `budget_x` of 800, segment widths summing to 628, and `over` False.
  - `test_budget_bar_over_budget`;
  - `test_budget_bar_no_budget_measures_limit`;
  - `test_bar_has_no_style_attribute` (CSP).
- [x] **Step 2: Run them and see them fail.**
- [x] **Step 3: Implement.**
- [x] **Step 4: Run** `uv run pytest tests/web -q`. Expected: PASS.
- [x] **Step 5: Commit:** `feat: a budget bar on the plan page`.

### Task 13: PR 2 checks and handover

- [x] **Step 1: Run every check** in Global Constraints.
- [x] **Step 2: Walk it in the browser:**
  - switch views;
  - group by room;
  - sort by needs attention;
  - reload and see the view remembered;
  - edit from a list row;
  - watch the bar turn red over budget;
  - repeat with JavaScript off.
- [x] **Step 3: Run the two QA agents in parallel** (Rule 2), then fix Critical and High findings
  and re-run.
- [x] **Step 4: Ask the owner** before pushing `user-testing-batch-3-views` and opening PR 2.
  After it merges, do the Rule 1 docs sync:
  - `web-app.md` and `DESIGN.md` (the list view and the bar);
  - move this plan to `completed/` with its outcome;
  - mark batch 3 shipped in the user-testing doc.
