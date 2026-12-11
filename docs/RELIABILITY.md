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
| Unit over a cost limit | `RunTooLarge` before media is read or a model called | Web request: 422. Job: failed at once, not retried |
| Two people act at once | SQLite write lock at transaction start; row locks on PostgreSQL | One wins; the other gets 409 "reload" |
| A task-order link would make tasks wait for each other, or a stored one meets later work | The link is refused before anything is written; a change request is refused saying a task-order link is in the way | 422; a stored loop makes a projection "finish unavailable" and never stops the daily run (TD-046) |
| Two tabs give one task to two vendors | The unit is locked, then the task is checked | One commission; the other answers 409 "Task already has a vendor" |
| A plan page that is behind saves or submits | `choices_seen` no longer matches the stored lines | 409 "reload", nothing written; a submit that matches what is stored goes through |
| Submit pressed while a plan save is unanswered | `plan.js` sees the request in flight | Held until it answers, at most 15 s, then sent; the server still checks it |
| A plan save never reaches the server, or the page is left mid-save | — | Not reported: the page can still say "Choices saved" (TD-030) |
| Database busy | SQLite waits up to 30 s for the write lock | Web answers 503 with `Retry-After` |
| Worker dies mid-job | `locked_at` and `heartbeat_at` older than `job_stale_after_s` (900 s) | Requeued once per stale claim; a re-claimed job's old writes are discarded by the claim guard. A live handler beats every 60 s, for at most 8 stale limits (2 h) |
| Large unit | Media is read one batch at a time | A QA or assessment run holds one batch of media in memory |
| Two workers, one job | Atomic claim (`UPDATE … RETURNING` on SQLite, `SKIP LOCKED` on PostgreSQL) | Exactly one claim succeeds; duplicate unfinished jobs per unit and kind are blocked by a unique index |
| Daily run missed, failed or triggered twice | Worker checks every tick after the local run hour; named lock `daily:<date>` plus the stored summary row | A refused or failed run is enqueued again that day (at most 3 failures); a second run sends nothing |
| SMTP down or refusing | Outbox row not sent | Retried with backoff (at most hourly); an outage (a refused certificate counts as one) fails a row only after a day, a permanent refusal after `outbox_max_attempts`; admins can retry |
| SMTP slow or dripping | 30 s per socket read, 120 s per send (a TLS handshake under way then can add 30 s) | The send is cut; one outbox step starts no new send after 60 s, so jobs keep running |
| Server accepts mail, then the result is lost | — | The message can be sent twice (TD-025) |
| Orphaned media files | Daily `sweep_media` job | Deletes files older than 1 h that no row names; refuses if that would be most of what it sees |
| Model answer invalid | Pydantic validation | One retry with the error appended, then the job fails and the queue retries |
| Model down or slow during the daily run | Exception or timeout (`min(300 s, stale/2)`) | Summary still sent with fixed highlights text; all figures are code-rendered |
| One room fills a unit's after-media limit | Uploads refused | Raise `RENO_MAX_MEDIA_PER_UNIT_PHASE`; media can't be deleted (TD-021) |
| A unit has no active PM, inspector or reviewer | Admin dashboard "Needs people" | It waits; its alerts go to admins. Nothing notifies anyone that it waits |
| New code on a database that was not upgraded | Pages fail with a 500; nothing checks at start-up | Stop the app, back up, `alembic upgrade head` (TD-025) |
| Two uploads at once with JavaScript off | One stalls about 30 s and gets 503 | Send it again (TD-035) |

## Runbooks
- **Start:** `uv run alembic upgrade head`, then `uv run reno-worker` (SIGTERM stops it after the current job) and `uv run reno-web`, from the repo root or with `RENO_BASE_DIR` set. First admin: `uv run reno-admin create-admin`.
- **Upgrade:** stop both processes, back up the database, `uv run alembic upgrade head`, start again. After migration 0006, inspectors and QA reviewers see no units until an admin assigns them. After 0008, a PM must set a unit's ready-to-lease date before marking its work complete.
- **A job failed:** an admin reads the error on the jobs page (or `jobs.error`), fixes the cause and retries it there; the unit's PM can retry too.
- **Email failed:** fix SMTP, then retry the rows on the admin outbox page.
