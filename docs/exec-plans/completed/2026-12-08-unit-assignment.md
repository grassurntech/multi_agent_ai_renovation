# Unit Assignment Implementation Plan

> **Outcome (2026-12-08):** shipped in PR #16 (merged). Rule 2 and review changed the result: only a person's approve or reject keeps an asset manager on a unit, namesakes show their email, and job links show only to those who may follow them.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** each unit has a PM, a field inspector and a QA reviewer, and people see and act on only their own units.

**Architecture:** one visibility rule, written once as a SQL condition in `services/access.py` and used by both lists and single-unit lookups. Assignments are two new columns on `units`, changed only through `services/assignment.py`. Routes ask "can you see it?" (404) before "may you do this?" (403).

**Tech Stack:** FastAPI, Jinja2 (`StrictUndefined`), HTMX, SQLAlchemy, Alembic, SQLite and PostgreSQL, pytest, uv, ruff, mypy.

**Spec:** [docs/design-docs/unit-assignment.md](../../design-docs/unit-assignment.md)

## Global Constraints

- **Work in a separate git worktree**, on a new branch `unit-assignment` cut from the head of `user-testing-batch-2` (or from `main` once that has merged). The owner's running app reads templates from the main checkout. Copy the spec, this plan and the index rows (`CLAUDE.md`, `docs/design-docs/index.md`) into the worktree and commit them first.
- Never upgrade, back up or read the owner's database. Never open `.env` or `data/local/`. No real model call.
- A unit someone may not see answers exactly like one that does not exist (404). The role check comes first (403), then visibility.
- Admins gain no new screen. Which roles may open which screens does not change.
- Existing tests that now fail because nobody is assigned are fixed by **assigning people in the test**, never by loosening a rule or patching `services/access.py`.
- Strict CSP: no inline script or style. Grassurn tokens only. The repo is public.
- Push and open the PR only with the owner's OK. This is its own PR.
- Checks: `env ADK_DISABLE_LOAD_DOTENV=1 LITELLM_MODE=PRODUCTION uv run pytest -q` (about 12 minutes: run in the background), `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src`.

## Review Focus

1. Several roles: someone who sees a unit through one role tries to act with another (a unit's reviewer who is also a PM edits its issues). Expect 403 (Task 4).
2. A People box saved from an old tab after someone else changed it. Expect 409 and nothing changed (Task 6).
3. An assigned person is deactivated or loses the role mid-unit. Expect: they see nothing, the box says so, alerts go to admins, no page errors (Tasks 1, 6, 8).
4. Right after the upgrade, units mid-lifecycle (including `qa_review`) have nobody. Expect: only admins see them, and after an admin assigns, the flow continues (Tasks 2, 5, 7).
5. Direct addresses of another's unit: photo, thumbnail, frame, PDF, zip, section fragment, job poll, job retry. Expect 404 (Task 3).

## Decisions made in planning

- `people_changed` audit rows are the record of former PMs; no history table.
- Order matters: visibility (Task 3) lands before action rules (Task 4).
- `reno` command line is unchanged; its units start with nobody.

---

### Task 1: Columns and the visibility rule

**Files:**
- Create: `src/reno_agents/db/migrations/versions/0006_unit_people.py`, `src/reno_agents/services/access.py`
- Modify: `src/reno_agents/db/models.py` (`Unit`), `docs/generated/db-schema.md` (`uv run python scripts/gen_db_schema.py`), `tests/qa/test_p3qa_fcore_cli.py` and `tests/qa/test_p3rc_fcore_cli_migration.py` (head becomes `0006`)
- Test: `tests/db/test_migration_0006.py`, `tests/services/test_access.py`

**Interfaces (produces):**
- `Unit.inspector_user_id: str | None`, `Unit.qa_user_id: str | None` (optional FK `users.id`, like `pm_user_id`).
- `holds(user: User | None, role: str) -> bool`: active and has the role.
- `is_pm(unit, user) -> bool`, `is_inspector(unit, user) -> bool`, `is_reviewer(unit, user) -> bool`: holds the role **and** is in that slot.
- `is_worker(unit, user) -> bool`: `is_inspector or is_pm`.
- `visible(user: User) -> ColumnElement[bool]`: condition over `Unit`.
- `workable(user: User) -> ColumnElement[bool]`: units where `is_worker`.
- `can_see(s: Session, user: User, unit_id: str) -> bool`: uses `visible`, so there is one rule.
- `visible_units(s, user) -> list[Unit]`: sorted by `(code, id)`.

- [ ] **Step 1: Failing tests**, one per row of the spec's "Who sees which units", plus:

```python
def test_several_roles_see_the_union(session): ...      # pm slot on A, reviewer slot on B → {A, B}
def test_a_slot_counts_only_with_the_role_and_active(session): ...  # role removed → False; deactivated → False
def test_asset_manager_sees_pending_or_own_decision_only(session):
    # pending → seen; decided_by == them → seen; decided by another → not; decision "auto" → not
def test_leasing_alone_gives_no_unit_visibility(session): ...  # ready unit, leasing role → can_see False
def test_nobody_assigned_is_admin_only(session): ...
```

Migration test: upgrade from `0005` keeps rows with both columns NULL; downgrade drops them; one head `0006`.

- [ ] **Step 2:** run them; expect failures on the missing module and columns.
- [ ] **Step 3:** implement. `visible`: `true()` for an admin; otherwise `or_` of the slot conditions for roles held, plus `exists()` over `Approval` for an asset manager; `false()` when empty.
- [ ] **Step 4:** run the new tests and `tests/db`; regenerate the schema doc; expect pass.
- [ ] **Step 5:** commit `feat: unit people columns and the visibility rule`.

### Task 2: Assigning people

**Files:**
- Create: `src/reno_agents/services/assignment.py`
- Modify: `src/reno_agents/services/qa_review.py` (add `barred_reviewers`), `src/reno_agents/web/unit_view.py` (`audit_section`)
- Test: `tests/services/test_assignment.py`, `tests/web/test_unit_page.py`

**Interfaces:**
- Consumes: Task 1.
- Produces: `barred_reviewers(s, unit: Unit) -> set[str]` in `qa_review.py`: the current PM, every former PM (`from_id` of this unit's `people_changed` rows with `slot == "pm"`), and `acted_as_pm(s, unit.id)`.
- Produces: `Slot = Literal["pm", "inspector", "qa"]`; `set_people(s, unit_id: str, *, actor_id: str, changes: Mapping[Slot, tuple[str | None, str | None]]) -> list[Slot]`. Each value is `(expected, new)`. Returns the slots actually changed.

Rules, in this order, all checked before anything is written (lock with `lock_unit`):
- Actor active; admin may change any slot; `is_pm(unit, actor)` may change `inspector` only; otherwise `PermissionError`.
- Stored value differs from `expected` → `GuardFailed(["Someone else changed the people on this unit. Reload and try again."])`.
- `new == stored` → skipped, nothing logged.
- A new person must be active and hold the role, else `ValueError`.
- New reviewer in `barred_reviewers` → `ValueError`; new PM equal to the reviewer (after this save) → `ValueError`.
- One `log_activity(..., action="people_changed", detail={"slot", "from_id", "to_id"})` per changed slot.

- [ ] **Step 1: Failing tests:**

```python
def test_admin_sets_all_three_and_each_is_logged(session): ...
def test_unit_pm_may_set_the_inspector_only(session): ...   # pm or qa slot → PermissionError, nothing written
def test_admin_who_is_the_pm_may_pick_the_reviewer_but_not_themselves(session): ...
def test_a_former_pm_cannot_become_the_reviewer(session): ...
def test_someone_who_acted_as_pm_cannot_become_the_reviewer(session): ...
def test_the_reviewer_cannot_be_made_pm(session): ...
def test_stale_expected_value_changes_nothing(session): ...  # GuardFailed; other slots in the call unwritten
def test_inactive_or_wrong_role_is_refused(session): ...
def test_clearing_a_slot_and_a_no_op_save(session): ...
def test_assignment_works_in_every_stage(session): ...      # including qa_review
```

Web: the audit log shows `Field inspector: Not assigned → <name>`, never a raw id.

- [ ] **Steps 2–4:** fail, implement, pass. In `audit_section`, render `people_changed` rows with slot titles "Project manager", "Field inspector", "QA reviewer" and display names.
- [ ] **Step 5:** commit `feat: assign a PM, inspector and reviewer to a unit`.

### Task 3: A unit you can't see is not found

**Files:**
- Modify: `web/deps.py` (`unit_for`), every caller in `web/routes/` (`changes`, `plan`, `pos`, `qa`, `tracking` call it directly), `web/routes/media.py` (`media_access`), `web/routes/jobs.py` (`retry`), `web/routes/uploads.py` (`upload_page` uses it for `?unit_id=`)
- Modify tests: `tests/web/access_matrix.py`, `test_access_matrix.py`, `access_rows_*.py`
- Create: `tests/web/assign_support.py`

**Interfaces:**
- Consumes: `can_see`.
- Produces: `unit_for(unit_id: str, user: User = Depends(current_user), s: Session = DB) -> Unit`. Direct calls become `unit_for(unit_id, user, s)`; the changed signature makes a missed call fail loudly.
- Produces: `assign(factory, unit_id, *users: User) -> None` in `assign_support.py`: puts each user in the slot(s) of their roles, and adds a pending approval for an asset manager.

- `media_access` must not use `unit_for`: full media if `can_see`; else, for a leasing user on a ready unit, `after` photos only; else 404.
- `retry`: a job whose unit the user cannot see → 404; visible but not its PM and not admin → 403 as today.
- `POST /approvals/{id}/decide` is unchanged (an already-decided request still answers 409).

- [ ] **Step 1: Failing test**, generated from the matrix so a new route cannot skip it:

```python
UNIT_ROWS = [r for r in ALL_ROWS if "{unit_id}" in r.path or "{job_id}" in r.path]

@pytest.mark.parametrize("row", UNIT_ROWS, ids=...)
def test_an_unassigned_person_gets_not_found(app, world, make_user, row):
    for role in sorted(row.allowed - {"admin", "leasing"}):
        ...  # sign in holding only `role`, assign nobody
        assert resp.status_code == 404, (row.key, role)
```

Also: `test_leasing_sees_after_photos_of_a_ready_unit_only` and, for admin, the existing matrix still passes with nobody assigned.

- [ ] **Step 2:** run; expect most rows to return 200/303 today.
- [ ] **Step 3:** implement. In `test_access_matrix`, the harness (never a row's `params`) calls `assign` for the signed-in user on the unit the row uses, so allowed roles still succeed. The unassigned test skips that call, clears any slot `params` filled, and deletes the unit's approvals so an asset manager cannot see it that way.
- [ ] **Step 4:** run `tests/web`; fix failures by assigning in the tests and seed helpers (`seed_units.py`, `plan_support.py`, `qa_support.py`, `tracking_support.py`, `upload_helpers.py`). Expect pass.
- [ ] **Step 5:** commit `feat: units you cannot see are not found`.

### Task 4: Acting needs the matching slot

**Files:**
- Modify: `web/deps.py` (remove `is_unit_pm`), `web/routes/plan.py` (`require_unit_pm`), `units.py`, `pos.py`, `tracking.py` (its own `is_unit_pm`), `issues.py`, `uploads.py`, `qa.py`; `web/templates/units/_header.html`
- Modify: `services/planning.py` (`_require_scope_pm`), `services/coordination.py` (`_require_unit_pm`), `services/qa_review.py` (`_require_reviewer`, `request_qa_rerun`)
- Test: `tests/web/test_slot_actions.py`, existing service tests

**Interfaces:**
- Consumes: `is_pm`, `is_worker`, `is_reviewer`, `barred_reviewers`.
- Produces: `require_worker(unit: Unit, user: User) -> None` in `web/deps.py` (`PermissionError`), used by every route in `issues.py` with `REVIEWERS` and by both upload routes. `/units/{id}/plan` (queue the Planner) stays PM-only and needs `is_pm`.

- PM checks become strict `is_pm`: no "any PM while the unit has none".
- `_require_reviewer`: must be `is_reviewer`, then not in `barred_reviewers`. `request_qa_rerun`: `is_reviewer` or `is_pm`.
- `qa_page`: the decide form needs `is_reviewer` and not barred; the re-run button `is_reviewer` or `is_pm`.
- Unit header: "Issues" and "Upload photos" only when `can_work` (passed by `unit_page`).

- [ ] **Step 1: Failing tests:**

```python
def test_a_reviewer_who_is_also_a_pm_cannot_edit_or_upload(client, ...): ...   # 403 on every issues and upload route
def test_inspector_and_unit_pm_can(client, ...): ...
def test_admin_who_is_not_assigned_cannot_upload(client, ...): ...
def test_no_pm_means_no_pm_actions(client, ...): ...        # scope submit, sign PO, tracking: refused
def test_only_the_assigned_reviewer_decides_qa(session): ...
def test_header_offers_issues_and_upload_only_to_the_worker(client, ...): ...
```

- [ ] **Steps 2–4:** fail, implement, pass the whole suite (assign in service-test fixtures).
- [ ] **Step 5:** commit `feat: acting on a unit needs the matching slot`.

### Task 5: Lists and figures cover only your units

**Files:**
- Modify: `services/daily.py` (`portfolio_facts`, `_facts`), `web/routes/dashboard.py`, `templates/dashboard/index.html`, `routes/uploads.py` (picker), `routes/approvals.py` (PO query), `routes/leasing.py`
- Test: `tests/web/test_dashboard.py`, `test_uploads.py`, `test_approvals.py`, `test_leasing.py`

**Interfaces:**
- Produces: `portfolio_facts(s, today, settings, units: Sequence[Unit] | None = None)`. With `units`, every figure, `decisions_pending` included, counts only those; `None` (the daily run) counts all.

- Dashboard: `units = visible_units(s, user)`; table, figures and filter choices come from it. Empty and not admin: "No units are assigned to you yet."
- Upload picker: `workable(user)`. PO list: `Unit.pm_user_id == user.id` only.
- Leasing: `holds(user, "leasing") or holds(user, "admin")` → every ready unit; otherwise ready and visible.

- [ ] **Step 1: Failing tests:** two PMs, one unit each, with budgets, pending approvals, draft POs and QA reports: each sees only their own numbers, rows and filter names; admin sees both; empty message; picker omits a unit seen only as reviewer; leasing page per role; nav pages return 200 for a user with no units.
- [ ] **Steps 2–4:** fail, implement, pass.
- [ ] **Step 5:** commit `feat: dashboard and lists show only your units`.

### Task 6: The People box

**Files:**
- Create: `web/routes/people.py`, `web/templates/units/_people.html`, `tests/web/access_rows_people.py`
- Modify: `web/app.py` (include the router), `web/unit_view.py`, `routes/units.py`, `templates/units/page.html` (below the header), `static/units.css`
- Test: `tests/web/test_people.py`

**Interfaces:**
- Consumes: `set_people`, `barred_reviewers`, `form_data` from `routes/plan.py`.
- Produces: `people_context(s, unit, viewer) -> list[PersonRow]` with `slot, title, current_id, current_name, note, editable, choices`.
- Route: `POST /units/{unit_id}/people`, `require_roles("admin", "pm")`, then `unit_for`; 303 back to the unit.

- Fields per editable slot: `<slot>` and hidden `was_<slot>`. Read them from `form_data`, because FastAPI treats an empty `Form` value as absent: a slot is submitted when `was_<slot>` is present; empty means cleared.
- `note`: "no longer active" or "no longer holds the role", else none. Such a person stays selected in the list, so saving other slots keeps them.
- Choices: active holders of the role; reviewer choices leave out `barred_reviewers`.
- Read-only text for an empty slot: "Not assigned"; for the reviewer, "Not assigned (an admin chooses)".

- [ ] **Step 1: Failing tests:** who gets a select for which slot; save, clear, unchanged save; unit PM posting `qa` → 403 and nothing written; stale `was_` → 409; the deactivated-person note; names are escaped; box usable at 360 px (no fixed widths).
- [ ] **Steps 2–4:** fail, implement, pass (including the access matrix).
- [ ] **Step 5:** commit `feat: the People box on the unit page`.

### Task 7: Finding units that need people

**Files:**
- Modify: `services/assignment.py`, `routes/dashboard.py`, `templates/dashboard/index.html`
- Test: `tests/web/test_dashboard.py`

**Interfaces:**
- Produces: `missing_people(unit: Unit, users: Mapping[str, User]) -> list[Slot]`: slots that are empty or whose person no longer counts; `[]` for a ready-to-lease unit.

- Admin only: filter checkbox `needs=1` labelled "Needs people", and a `tag warn` "Needs people" on the row. Others who add `needs=1` get their normal list.

- [ ] **Step 1: Failing tests** for each case above, plus pager links keeping `needs=1`.
- [ ] **Steps 2–4:** fail, implement (load the users once, not per row), pass.
- [ ] **Step 5:** commit `feat: admins can filter for units that need people`.

### Task 8: Email goes to the right people

**Files:**
- Modify: `services/daily.py`
- Test: `tests/services/test_daily.py`

- `_summary_recipients`: active admins.
- An alert goes to the PM only if `holds(pm, "pm")` and the address is deliverable; otherwise to active admins, with `NO_PM_NOTE = "No active PM is assigned to this unit, so this goes to the admins."`

- [ ] **Step 1: Failing tests:** summary to admins only; alert to the unit PM; PM deactivated or role removed → admins with the note; no deliverable admin → counted unrouted, run still succeeds.
- [ ] **Steps 2–4:** fail, implement, pass.
- [ ] **Step 5:** commit `feat: daily summary to admins`.

### Task 9: Checks and handover

- [ ] Full suite, ruff, format, mypy.
- [ ] Browser walk on a throwaway database: one user per role, assign, follow one unit from upload to leasing; check 360 px.
- [ ] CLAUDE.md Rule 2: `qa-functional` and `qa-adversarial`; fix; re-run the affected one; report.
- [ ] Ask the owner before pushing. Tell them the upgrade needs `alembic upgrade head`, and that inspectors and reviewers see nothing until assigned.
- [ ] After the PR, Rule 1: `ARCHITECTURE.md`, `docs/SECURITY.md` (the access rule), `docs/product-specs/web-app.md` (who sees and does what), `docs/design-docs/reno-agents-system.md` § 2, `QUALITY_SCORE.md`, tech-debt tracker; move this plan to `completed/`.

## Open questions

None.
