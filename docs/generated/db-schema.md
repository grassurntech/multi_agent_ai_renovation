# Database Schema (generated)

> Generated file — do not hand-edit. Regenerate from the schema source after migrations:
> `uv run python scripts/gen_db_schema.py`

## `activity`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `actor_user_id` | `String(length=36)` | yes | `users.id` |
| `action` | `String()` | no |  |
| `detail` | `JSON()` | no |  |
| `at` | `UtcDateTime(timezone=True)` | no |  |

## `approvals`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `kind` | `String()` | no |  |
| `total` | `DecimalType(length=40)` | no |  |
| `original_total` | `DecimalType(length=40)` | yes |  |
| `requested_by` | `String(length=36)` | yes | `users.id` |
| `decided_by` | `String(length=36)` | yes | `users.id` |
| `decision` | `String()` | no |  |
| `note` | `String()` | yes |  |
| `decided_at` | `UtcDateTime(timezone=True)` | yes |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `budget` | `DecimalType(length=40)` | yes |  |

## `baselines`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `version` | `Integer()` | no |  |
| `start_on` | `Date()` | no |  |
| `planned_finish` | `Date()` | no |  |
| `approved_budget` | `DecimalType(length=40)` | no |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (unit_id, version)

## `commission_tasks`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `commission_id` (PK) | `String(length=36)` | no | `commissions.id` |
| `task_id` (PK) | `String(length=36)` | no | `tasks.id` |
| `weight` | `DecimalType(length=40)` | no |  |

## `commissions`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `vendor_id` | `String(length=36)` | no | `vendors.id` |
| `quote` | `DecimalType(length=40)` | no |  |
| `plan_cost` | `DecimalType(length=40)` | no |  |
| `status` | `String()` | no |  |
| `approval_id` | `String(length=36)` | yes | `approvals.id` |
| `replaces_id` | `String(length=36)` | yes | `commissions.id` |
| `budget_raise` | `DecimalType(length=40)` | no |  |
| `invoiced_at_cancel` | `DecimalType(length=40)` | yes |  |
| `created_by` | `String(length=36)` | yes | `users.id` |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `decided_by` | `String(length=36)` | yes | `users.id` |
| `decided_at` | `UtcDateTime(timezone=True)` | yes |  |

## `cost_entries`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `scope_line_id` | `String(length=36)` | no | `scope_lines.id` |
| `kind` | `String()` | no |  |
| `amount` | `DecimalType(length=40)` | no |  |
| `invoice_ref` | `String()` | yes |  |
| `entered_by` | `String(length=36)` | yes | `users.id` |
| `at` | `UtcDateTime(timezone=True)` | no |  |
| `commission_id` | `String(length=36)` | yes | `commissions.id` |

## `daily_summaries`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `run_date` | `Date()` | no |  |
| `highlights` | `String()` | no |  |
| `body` | `String()` | no |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (run_date)

## `escalations_sent`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `kind` | `String()` | no |  |
| `key` | `String()` | no |  |
| `magnitude` | `DecimalType(length=40)` | no |  |
| `sent_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (unit_id, kind, key)

## `issue_evidence`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `issue_id` | `String(length=36)` | no | `issues.id` |
| `media_id` | `String(length=36)` | no | `media.id` |
| `ts_s` | `DecimalType(length=40)` | yes |  |
| `box_x1` | `Float()` | yes |  |
| `box_y1` | `Float()` | yes |  |
| `box_x2` | `Float()` | yes |  |
| `box_y2` | `Float()` | yes |  |

## `issues`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `room` | `String()` | no |  |
| `category` | `String()` | no |  |
| `description` | `String()` | no |  |
| `severity` | `String()` | no |  |
| `est_quantity` | `DecimalType(length=40)` | yes |  |
| `quantity_unit` | `String()` | yes |  |
| `confirmed_quantity` | `DecimalType(length=40)` | yes |  |
| `confidence` | `Float()` | no |  |
| `needs_review` | `Boolean()` | no |  |
| `removed` | `Boolean()` | no |  |
| `source` | `String()` | no |  |
| `edited_by` | `String(length=36)` | yes | `users.id` |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `removed_reason` | `String()` | yes |  |
| `removed_note` | `String()` | yes |  |
| `removed_at` | `UtcDateTime(timezone=True)` | yes |  |
| `kept_despite_ignore` | `Boolean()` | no |  |

## `jobs`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `kind` | `String()` | no |  |
| `unit_id` | `String(length=36)` | yes | `units.id` |
| `payload` | `JSON()` | no |  |
| `status` | `String()` | no |  |
| `attempts` | `Integer()` | no |  |
| `max_attempts` | `Integer()` | no |  |
| `run_after` | `UtcDateTime(timezone=True)` | no |  |
| `locked_by` | `String()` | yes |  |
| `locked_at` | `UtcDateTime(timezone=True)` | yes |  |
| `error` | `String()` | yes |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `finished_at` | `UtcDateTime(timezone=True)` | yes |  |
| `heartbeat_at` | `UtcDateTime(timezone=True)` | yes |  |

Unique: (unit_id, kind) where (status IN ('queued', 'running'))

## `locks`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `name` (PK) | `String()` | no |  |
| `holder` | `String()` | no |  |
| `expires_at` | `UtcDateTime(timezone=True)` | no |  |

## `media`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `phase` | `String()` | no |  |
| `room` | `String()` | yes |  |
| `kind` | `String()` | no |  |
| `mime` | `String()` | no |  |
| `storage_key` | `String()` | no |  |
| `sha256` | `String()` | no |  |
| `bytes` | `Integer()` | no |  |
| `width` | `Integer()` | yes |  |
| `height` | `Integer()` | yes |  |
| `duration_s` | `DecimalType(length=40)` | yes |  |
| `uploaded_by` | `String(length=36)` | yes | `users.id` |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (unit_id, sha256, phase)

## `media_frames`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `media_id` | `String(length=36)` | no | `media.id` |
| `ts_s` | `DecimalType(length=40)` | no |  |
| `storage_key` | `String()` | no |  |

Unique: (media_id, ts_s)

## `outbox`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `to` | `JSON()` | no |  |
| `subject` | `String()` | no |  |
| `body` | `String()` | no |  |
| `status` | `String()` | no |  |
| `attempts` | `Integer()` | no |  |
| `next_attempt_at` | `UtcDateTime(timezone=True)` | no |  |
| `last_error` | `String()` | yes |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `sent_at` | `UtcDateTime(timezone=True)` | yes |  |
| `dedupe_key` | `String()` | yes |  |

Unique: (dedupe_key) where (dedupe_key IS NOT NULL)

## `po_lines`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `po_id` | `String(length=36)` | no | `purchase_orders.id` |
| `scope_line_id` | `String(length=36)` | no | `scope_lines.id` |
| `sku` | `String()` | no |  |
| `qty` | `Integer()` | no |  |
| `unit_cost` | `DecimalType(length=40)` | no |  |
| `amount` | `DecimalType(length=40)` | no |  |

## `purchase_orders`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `supplier` | `String()` | no |  |
| `status` | `String()` | no |  |
| `signed_by` | `String(length=36)` | yes | `users.id` |
| `signed_at` | `UtcDateTime(timezone=True)` | yes |  |
| `expected_delivery` | `Date()` | yes |  |
| `total` | `DecimalType(length=40)` | no |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

## `qa_reports`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `result` | `String()` | no |  |
| `flags` | `JSON()` | no |  |
| `scope_pct` | `DecimalType(length=40)` | no |  |
| `photo_pct` | `DecimalType(length=40)` | no |  |
| `budget_pct` | `DecimalType(length=40)` | no |  |
| `timeline_pct` | `DecimalType(length=40)` | no |  |
| `not_verifiable` | `Integer()` | no |  |
| `photos_not_verifiable` | `Integer()` | no |  |
| `not_verifiable_line_ids` | `JSON()` | no |  |
| `budget_spent` | `DecimalType(length=40)` | no |  |
| `budget_approved` | `DecimalType(length=40)` | no |  |
| `planned_finish` | `Date()` | no |  |
| `actual_finish` | `Date()` | yes |  |
| `line_verdicts` | `JSON()` | no |  |
| `photo_results` | `JSON()` | no |  |
| `summary` | `String()` | no |  |
| `model` | `String()` | no |  |
| `reviewer_id` | `String(length=36)` | yes | `users.id` |
| `decision` | `String()` | no |  |
| `review_note` | `String()` | yes |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

## `reference_uploads`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `kind` | `String()` | no |  |
| `content` | `String()` | no |  |
| `sha256` | `String()` | no |  |
| `row_count` | `Integer()` | no |  |
| `uploaded_by` | `String(length=36)` | yes | `users.id` |
| `active` | `Boolean()` | no |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (kind) where (active)

## `scope_lines`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `issue_id` | `String(length=36)` | yes | `issues.id` |
| `approval_id` | `String(length=36)` | yes | `approvals.id` |
| `tier` | `String()` | no |  |
| `description` | `String()` | no |  |
| `task_code` | `String()` | yes |  |
| `substitution_group` | `String()` | yes |  |
| `primary_sku` | `String()` | yes |  |
| `fallback_skus` | `JSON()` | no |  |
| `fallback_shortfall` | `Integer()` | no |  |
| `measured_qty` | `DecimalType(length=40)` | no |  |
| `qty_unit` | `String()` | no |  |
| `purchase_qty` | `Integer()` | yes |  |
| `materials` | `DecimalType(length=40)` | no |  |
| `labor` | `DecimalType(length=40)` | no |  |
| `total` | `DecimalType(length=40)` | no |  |
| `procurement_needed` | `Boolean()` | no |  |
| `procurement_note` | `String()` | yes |  |
| `pm_estimate` | `DecimalType(length=40)` | yes |  |
| `flags` | `JSON()` | no |  |
| `included` | `Boolean()` | no |  |
| `installed_sku` | `String()` | yes |  |
| `is_change_request` | `Boolean()` | no |  |
| `status` | `String()` | no |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `room` | `String()` | yes |  |
| `supply_install` | `Boolean()` | no |  |
| `si_price` | `DecimalType(length=40)` | yes |  |
| `labor_rate` | `DecimalType(length=40)` | yes |  |
| `labor_rate_overridden` | `Boolean()` | no |  |
| `source` | `String()` | no |  |
| `planner_original` | `JSON()` | yes |  |
| `edited_by` | `String(length=36)` | yes | `users.id` |
| `edited_at` | `UtcDateTime(timezone=True)` | yes |  |

## `stage_events`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `event` | `String()` | no |  |
| `from_stage` | `String()` | no |  |
| `to_stage` | `String()` | no |  |
| `actor_user_id` | `String(length=36)` | yes | `users.id` |
| `note` | `String()` | yes |  |
| `at` | `UtcDateTime(timezone=True)` | no |  |

## `task_links`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `before_task_id` | `String(length=36)` | no | `tasks.id` |
| `after_task_id` | `String(length=36)` | no | `tasks.id` |
| `created_by` | `String(length=36)` | yes | `users.id` |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (before_task_id, after_task_id)

## `tasks`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `unit_id` | `String(length=36)` | no | `units.id` |
| `scope_line_id` | `String(length=36)` | no | `scope_lines.id` |
| `trade` | `String()` | no |  |
| `hours` | `DecimalType(length=40)` | no |  |
| `remaining_hours` | `DecimalType(length=40)` | no |  |
| `status` | `String()` | no |  |
| `planned_start` | `Date()` | no |  |
| `planned_finish` | `Date()` | no |  |
| `materials_ready` | `Date()` | yes |  |
| `blocked_since` | `Date()` | yes |  |
| `done_on` | `Date()` | yes |  |
| `rework` | `Boolean()` | no |  |

## `units`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `code` | `String()` | no |  |
| `label` | `String()` | no |  |
| `bedrooms` | `Integer()` | yes |  |
| `bathrooms` | `DecimalType(length=40)` | yes |  |
| `sq_ft` | `Integer()` | yes |  |
| `stage` | `String()` | no |  |
| `pm_user_id` | `String(length=36)` | yes | `users.id` |
| `approved_on` | `Date()` | yes |  |
| `completed_on` | `Date()` | yes |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `ignore_categories` | `JSON()` | no |  |
| `ignore_rooms` | `JSON()` | no |  |
| `ignore_note` | `String()` | no |  |
| `inspector_user_id` | `String(length=36)` | yes | `users.id` |
| `qa_user_id` | `String(length=36)` | yes | `users.id` |
| `budget` | `DecimalType(length=40)` | yes |  |
| `ready_by` | `Date()` | yes |  |
| `move_in_on` | `Date()` | yes |  |
| `leased_on` | `Date()` | yes |  |

Unique: (code)

## `users`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `email` | `String()` | no |  |
| `display_name` | `String()` | no |  |
| `roles` | `JSON()` | no |  |
| `password_hash` | `String()` | yes |  |
| `active` | `Boolean()` | no |  |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |
| `failed_logins` | `Integer()` | no |  |
| `locked_until` | `UtcDateTime(timezone=True)` | yes |  |
| `session_epoch` | `Integer()` | no |  |

Unique: (email)

## `vendors`

| Column | Type | Nullable | FK |
|---|---|---|---|
| `id` (PK) | `String(length=36)` | no |  |
| `name` | `String()` | no |  |
| `name_key` | `String()` | no |  |
| `trades` | `JSON()` | no |  |
| `contact_name` | `String()` | no |  |
| `phone` | `String()` | no |  |
| `email` | `String()` | no |  |
| `note` | `String()` | no |  |
| `active` | `Boolean()` | no |  |
| `created_by` | `String(length=36)` | yes | `users.id` |
| `created_at` | `UtcDateTime(timezone=True)` | no |  |

Unique: (name_key)
