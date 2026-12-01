# Reliability

## SLOs / targets
_TBD_

## Failure modes & mitigations
| Failure | Detection | Mitigation |
|---------|-----------|------------|
| Malformed or hostile CSV upload | Loader returns row-numbered `RowError`s | File is not applied; nothing is guessed; size caps bound time and memory |
| Absurd or non-finite number from a model or caller | `ValueError` / `TypeError` from the domain core | Caps on values and durations; QA maths uses a fixed 60-digit Decimal context; raw `decimal` errors are mapped to `ValueError` |
| Guard input missing (approval totals, after-media check, severity, recorded swaps) | `GuardFailed` / `ValueError`, or the line is flagged | Guards fail closed; the caller must supply the facts explicitly |
| Alert noise | Dedup against `escalations_sent` | Slip/overspend re-sent only when worse (and reset by a new baseline); blocked once per episode |
| Job handler raises | Worker catches it | Handler writes roll back; retried with backoff `60·2^(n-1)` s up to `job_max_attempts`, then `failed` with the error stored (truncated) |
| Worker dies mid-job | `locked_at` older than `job_stale_after_s` (900 s) | Requeued once per stale claim; a re-claimed job's old writes are discarded by the claim guard (live-but-slow handlers can still run twice: TD-006) |
| Two workers, one job | Atomic claim (`UPDATE … RETURNING` on SQLite, `SKIP LOCKED` on PostgreSQL) | Exactly one claim succeeds; duplicate unfinished jobs per unit and kind are blocked by a unique index |
| Daily run triggered twice | Named lock `daily:<date>` held by the job id, plus the stored summary row | Second run returns without sending; a failed escalation send isn't recorded, so it retries next day |
| Model answer invalid | Pydantic validation | One retry with the error appended, then the job fails and the queue retries |
| Model down or slow during the daily run | Exception or timeout (`min(300 s, stale/2)`) | Summary still sent with fixed highlights text; all figures are code-rendered |
| Unit can't leave `complete` (zero-budget or empty scope, free-text issue room) | QA job fails every attempt, or `mark_work_complete` raises | No recovery path yet: TD-017 |

## Runbooks
- **Start the worker:** `uv run alembic upgrade head`, then `uv run reno-worker` from the repo root (SIGTERM stops it after the current job).
- **A job failed:** read `jobs.error`; fix the cause, then enqueue the same kind for the unit again.
