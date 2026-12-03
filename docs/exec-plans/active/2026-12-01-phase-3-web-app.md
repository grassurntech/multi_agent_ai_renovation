# Phase 3 — Web App, Delivery and Deploy Implementation Plan

**Status (2026-12-03):** Tasks 1–13 are built (waves 0–1 merged in PR #9; waves 2–3 and the fixes from an early Rule 2 run in PR #10). Tasks 14–16 are open. Open findings are in the [tech-debt tracker](../tech-debt-tracker.md).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A simple, secure web app on top of the Phase 2 services, so field inspectors, PMs, asset
managers, QA reviewers, leasing and admins can run the whole renovation loop from a browser (phone
for uploads). It adds email delivery and a daily schedule, PDFs, admin CSV uploads, cloud media
storage and a deploy path. It also pays down every tech-debt row marked "Phase 3".

**Architecture:** FastAPI serves server-rendered Jinja2 pages with HTMX, with no JavaScript build
step. **Route handlers call Phase 2 services directly** for quick database actions (submit scope,
sign PO, record cost). For anything that calls a model, they **only enqueue a job**; the
`reno-worker` process runs it. A request never calls a model (this resolves TD-012). Emails go
through an **outbox table** written in the same transaction as the change they report, and the
worker sends them after commit. The worker also enqueues the daily run at the configured local
time. Media is stored on local disk or in Google Cloud Storage, behind the existing `MediaStore`
protocol.

**Tech Stack:** Phase 2's stack, plus:
- FastAPI, uvicorn, Jinja2, python-multipart, itsdangerous
- vendored htmx 2.x (MIT) and Montserrat (SIL OFL)
- reportlab (PDFs)
- stdlib `smtplib` and `hashlib.scrypt`
- an optional `gcs` extra with `google-cloud-storage`
- Nixpacks, Docker and Docker Compose

**Spec:** [docs/design-docs/reno-agents-system.md](../../design-docs/reno-agents-system.md) §2, §3, §4, §5.3, §7, §9, §10
**Builds on:** [Phase 2 plan](../completed/2026-11-27-phase-2-agents.md), merged in PR #6. Read
[tool-free-agents.md](../../design-docs/tool-free-agents.md) and
[tech-debt-tracker.md](../tech-debt-tracker.md) first.

**Execution:** subagent-driven, **one session per wave**, like Phase 2. Each session works
test-first and has a fresh reviewer subagent check each task. The coordinating session merges each
wave into the integration branch `phase-3-web` with the owner's OK, then starts the next wave.
Rule 2 QA runs once for the whole phase, in wave 5.

| Wave | Tasks | Starts from |
|---|---|---|
| 0 | Task 1 (settings, deps, migration 0003) + Task 2 (app shell, auth, design system) | `main` |
| 1 (parallel) | Task 3 · Task 4 · Task 5 · Task 6 · Task 7 · Task 7A (agent-first CLI) | `phase-3-web` after wave 0 |
| 2 (parallel) | Task 8 · Task 9 · Task 10 · Task 11 | after wave 1 merge |
| 3 (parallel) | Task 12 · Task 13 | after wave 2 merge |
| 4 | Task 14 (deploy) | after wave 3 merge |
| 5 | Task 15 (end-to-end over HTTP) + Task 16 (Rule 2, docs, close-out) | after wave 4 merge |

**Shared files** are owned by wave 0, and later tasks don't edit them. They are:
- `pyproject.toml`, `uv.lock`, `config.py`, `db/models.py`, migrations
- `tests/conftest.py`, `web/app.py`, `web/deps.py`, `templates/base.html`, `static/app.css`

A later task that needs something new adds its own file instead:
- its own route module under `web/routes/`, registered by the `include_routes()` discovery (Task 2);
- its own template folder;
- `static/<area>.css` for its own styles, which must use only Task 2's tokens;
- its own `tests/<area>/conftest.py`.

## Global Constraints

- Everything in Phase 1 and Phase 2's Global Constraints still holds:
  - Decimal money and strict `>` thresholds
  - no secrets or personal data; `example.com` emails only; no real vendor names or prices
  - Apache-2.0
  - CLAUDE.md Rules 1 and 2
  - the default test run never calls a real model
  - agents stay tool-free and their output is reconciled against the database
- **Nothing is pushed, merged or opened as a PR without the owner's OK.**
- **Requests never call a model.** Model work is always an enqueued job (`assess_unit`, `plan_unit`, `qa_unit`, `daily_run`).
- **The web app owns the stage machine through the services.** No route writes `unit.stage` or inserts `StageEvent` itself.
- **Every state-changing request is a POST with a valid CSRF token.** GET never changes state.
- **Role checks happen in the route and again in the service.** The service rules from Phase 2 stay authoritative:
  - no self-approval;
  - the QA reviewer is not the PM or the user who completed the work;
  - only the unit's PM signs POs.
- **Unit-scoped ids are always looked up through the unit.** If `/units/{unit_id}/media/{media_id}` names a media item from another unit, the response is 404.
- Jinja2 autoescape is on everywhere. No `|safe` on user, model or file-derived text.
- Response headers on every page:
  - `Content-Security-Policy: default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'`
  - `X-Content-Type-Options: nosniff`
  - `Referrer-Policy: same-origin`
- Cookies are `HttpOnly` and `SameSite=Lax`, and also `Secure` when `RENO_APP_ENV=prod`.
- **Design system: Grassurn Tech tokens** (Task 2). The app loads no external fonts, CDNs or analytics; Montserrat and htmx are vendored with their licence files.
- Accessibility: every input has a label, every control is reachable by keyboard, and contrast is at least 4.5:1. Pages must render at 360 px width without horizontal scroll.
- Spec defaults: approval threshold 15,000; daily run 07:00 local; media limits 50 MB / 500 MB / 100 items; session lifetime 12 h.

## Decisions made in this plan (spec left open, or owner decided)

- **Owner decisions (2026-12-01):**
  - one plan in waves;
  - fix every Phase 3 tech-debt row;
  - ship a GCS media adapter as an optional `gcs` extra (S3 stays interface-only);
  - use the **Grassurn Tech design system**.
- **Owner decisions on forkability (2026-12-01):**
  - **Agent-first CLI in wave 1 (Task 7A).** A forker can clone, set one key, and run the Assessor and Planner on their own photos from the command line, without the web app.
  - **Branding stays Grassurn, fixed.** There is no brand setting; a fork that wants other branding edits `static/app.css` and `templates/base.html`.
- **The repo must stay forkable.** The commit-author check in `tests/test_repo_hygiene.py` applies only to the upstream repository. In a fork, contributors' own commit emails must not fail CI. (Task 1.)
- **Scheduler: the worker, not APScheduler.** The spec's §13 lists APScheduler as a designer's call.
  The worker loop already wakes every 2 s, and the daily run already holds a DB lock. So
  `jobs/schedule.py` enqueues `daily_run` once the local time passes `daily_run_hour`, unless a
  `daily_summaries` row or an unfinished `daily_run` job exists for today. That adds no dependency,
  and it fixes TD-015's "refused lock marks the job done" because the next tick re-enqueues. The
  authenticated endpoint `POST /internal/daily-run` (bearer `RENO_CRON_TOKEN`) does the same
  enqueue, for Cloud Scheduler.
- **Outbox for every email.**
  - Services and the daily run write `outbox` rows. Nothing calls `Notifier.send` inside a handler transaction.
  - The worker's `send_outbox` step sends pending rows after commit, one message per recipient. This fixes TD-016's visible recipient list.
  - It retries up to 5 times with backoff.
  - A failed commit can no longer re-send (TD-015, and TD-006's notification half).
- **Passwords:** `hashlib.scrypt(n=2**15, r=8, p=1, dklen=64)` with a 16-byte salt, stored as `scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>`. No new dependency.
  - Lockout after 5 failures for 15 minutes, per account.
  - Login timing is equal whether or not the user exists (verify against a dummy hash).
- **Sessions:** Starlette `SessionMiddleware` with a signed cookie, carrying the user id, a session nonce and the CSRF token.
  - The session is rebuilt on login.
  - `users.session_epoch` is bumped on password change or deactivation, which ends every session.
- **Settings screen is read-only.** Settings come from env vars; the admin page shows effective values with secrets masked. Editing them is out of scope (one company per install).
- **Inventory and labor uploads are stored in the DB** (`reference_uploads`).
  - The active upload of each kind replaces the CSV path from settings.
  - `services/reference_admin.active_reference(s, settings)` caches by the active upload ids.
  - The web app and the worker both call it, so an upload takes effect without a restart.
- **PDFs with reportlab** (BSD licence, pure Python), for POs and QA reports. The spec's "bundle" is a zip: PDF + scope CSV + media index CSV. It holds media **ids and rooms, not media files**, to keep it small.
- **Media serving:** `GET /units/{unit_id}/media/{media_id}` streams from the store, with HTTP Range for video. Evidence jumps use `#t=<ts>` media fragments. Photos get a cached 480 px thumbnail.
- **Uploads:** `static/upload.js` (vanilla, about 100 lines) posts each file on its own with XHR progress and a per-file retry button.
  - The server streams each file to a temp file and rejects it at `max_photo_mb` / `max_video_mb` **while reading**.
  - It passes the bytes to `ingest_file` only once the size is known to be within the limit.
  - Without JS, a plain multipart form still works.
- **htmx 2.0.x** is vendored at `static/vendor/htmx.min.js`, with the version and SHA-256 recorded in `static/vendor/README.md` and checked by a test.
- **Brand assets:** the header shows the text "GRASSURN TECH" with the tokens, not a logo image. No logo files are committed to this Apache-2.0 repo.
- **Time zone:** `RENO_TIMEZONE` (default `UTC`). Everywhere the app or worker needs "today" it uses `local_today(settings)`.
- **Room normalisation (TD-017):** issue rooms go through the same `normalize_room` as media, at Assessor reconcile and on manual add/edit. A migration step maps stored rooms.

## Review Focus

1. **A phone on a flaky connection uploads 40 photos and 3 large videos.** Expected:
   - a failed file can be retried on its own, and the others aren't re-sent or duplicated;
   - a 500 MB video never sits in memory whole;
   - an over-limit file is refused before it's fully read.

   *Tests in Task 9.*
2. **Two people act on the same unit at once.** Examples:
   - the PM re-submits a scope from a stale tab;
   - the asset manager approves while the PM edits;
   - the reviewer decides while QA re-runs.

   Expected: one action wins. The other gets a clear "this unit changed, reload" message (HTTP 409 with the page re-rendered), and no double effect. *Tests in Tasks 10, 12 and 13.*
3. **A user types or edits a URL for something they shouldn't reach:**
   - another unit's media or line;
   - an admin page as a PM;
   - a QA decision as the unit's PM;
   - a POST with no CSRF token.

   Expected: 404 for ids outside the unit, 403 for role failures, 403 for CSRF. No data leaks into the error. *A route × role matrix test in Task 2, extended by every screen task.*
4. **Hostile text in descriptions, notes, filenames, room labels and CSV cells.** It is shown in pages, PDFs, emails and the CSV bundle. Expected:
   - pages escape it;
   - PDFs show it as text;
   - email subjects stay on one line (no header injection);
   - CSV exports neutralise `= + - @` (TD-001).

   *Tests in Tasks 5, 7, 10 and 13.*
5. **SMTP is down, wrong, or slow at 07:00.** Expected:
   - the app keeps working;
   - the daily summary is written once and retried by the outbox;
   - no one gets it twice when the server comes back;
   - the admin page shows failed messages.

   *Tests in Task 5.*

---

## File Structure

```
src/reno_agents/config.py                      (modify, wave 0) web, smtp, timezone, storage, auth settings
src/reno_agents/timeutil.py                    local_today, local_now
src/reno_agents/db/models.py                   (modify, wave 0) new columns and tables below
src/reno_agents/db/migrations/versions/0003_phase3.py
src/reno_agents/jobs/heartbeat.py              heartbeat thread for long handlers (TD-006)
src/reno_agents/jobs/schedule.py               maybe_enqueue_daily
src/reno_agents/jobs/worker.py                 (modify, Task 5) heartbeat, schedule, outbox steps
src/reno_agents/notify/smtp.py                 SmtpNotifier
src/reno_agents/notify/outbox.py               queue_message, send_outbox
src/reno_agents/media/gcs.py                   GcsMediaStore (optional extra)
src/reno_agents/media/factory.py               make_store(settings)
src/reno_agents/services/reference_admin.py    upload_reference, active_reference
src/reno_agents/services/activity.py           log_activity
src/reno_agents/services/users.py              create_user, set_password, set_roles, deactivate
src/reno_agents/web/__init__.py
src/reno_agents/web/app.py                     create_app, include_routes
src/reno_agents/web/deps.py                    db session, current_user, require_roles, unit_for
src/reno_agents/web/security.py                hash_password, verify_password, csrf, headers middleware
src/reno_agents/web/errors.py                  error → status/page mapping
src/reno_agents/web/forms.py                   parse_money, parse_date helpers for form fields
src/reno_agents/web/pdf.py                     po_pdf, qa_report_pdf
src/reno_agents/web/bundle.py                  qa_bundle_zip, safe_csv_cell
src/reno_agents/web/cli.py                     reno-admin
src/reno_agents/web/routes/{auth,dashboard,units,media,uploads,issues,jobs,plan,approvals,pos,tracking,changes,qa,leasing,admin,internal}.py
src/reno_agents/web/templates/…                base.html + one folder per route module
src/reno_agents/web/static/{app.css,upload.js,vendor/htmx.min.js,vendor/README.md,fonts/…}
nixpacks.toml, Dockerfile, docker-compose.yml, .dockerignore
docs/deploy/cloud-run.md, docs/deploy/docker.md
tests/web/conftest.py                          app, client, login_as, csrf helpers
tests/web/test_*.py, tests/e2e/test_web_lifecycle.py
```

---

### Task 1: Settings, dependencies and migration 0003

**Files:**
- Modify:
  - `pyproject.toml`, `uv.lock`, `src/reno_agents/config.py`, `src/reno_agents/db/models.py`
  - `.env.example`
  - `docs/generated/db-schema.md` (regenerated)
  - `.github/workflows/ci.yml`: add `--extra gcs` to the test sync, and set `RENO_UPSTREAM_REPO_CHECKS=1` only when `github.repository == 'grassurntech/multi_agent_ai_renovation'`
  - `tests/test_repo_hygiene.py`: `test_commit_author_emails_are_allowed` skips unless `RENO_UPSTREAM_REPO_CHECKS=1`
- Create: `src/reno_agents/timeutil.py`, `src/reno_agents/db/migrations/versions/0003_phase3.py`
- Test: `tests/test_config.py` (extend), `tests/db/test_migration_0003.py`, `tests/test_timeutil.py`

**Interfaces:**
- Produces new `Settings` fields:
  - `app_env: Literal["dev","prod"]="dev"`
  - `secret_key: SecretStr = SecretStr("changeme")` (in `prod`, `changeme` or fewer than 32 characters → `ValidationError`)
  - `public_url: str = "http://localhost:8000"`
  - `timezone: str = "UTC"` (validated with `zoneinfo.ZoneInfo`)
  - `session_max_age_s: int = 43200`
  - `login_max_failures: int = 5`
  - `login_lockout_s: int = 900`
  - `smtp_host: str | None = None`
  - `smtp_port: int = 587`
  - `smtp_user: str | None = None`
  - `smtp_password: SecretStr | None = None`
  - `smtp_from: str = "reno@example.com"`
  - `smtp_starttls: bool = True`
  - `cron_token: SecretStr | None = None`
  - `media_backend: Literal["local","gcs"] = "local"`
  - `gcs_bucket: str | None = None` (required when the backend is `gcs`)
  - `base_dir: Path = Path(".")` (TD-007)
  - `job_heartbeat_s: int = 60`
  - `outbox_max_attempts: int = 5`
- Produces `Settings.resolve(path: Path) -> Path`, which joins a relative path onto `base_dir`. All existing path fields are read through it.
- `timeutil.local_now(settings) -> datetime` and `local_today(settings) -> date`.
- Dependencies:
  - main: `fastapi>=0.115`, `uvicorn[standard]>=0.30`, `jinja2>=3.1`, `python-multipart>=0.0.18`, `itsdangerous>=2.2`, `reportlab>=4.2`
  - optional extra: `gcs = ["google-cloud-storage>=2.18"]`
  - dev group: `httpx>=0.27`
  - script: `reno-web = "reno_agents.web.app:main"`
  - script: `reno-admin = "reno_agents.web.cli:main"`
  - script: `reno = "reno_agents.cli.main:main"`. Task 7A builds it; wave 0 registers the entry point with a stub that prints "not built yet".
- Migration 0003, mirrored in `models.py`:
  - `users`: `failed_logins int default 0`, `locked_until datetime?`, `session_epoch int default 0`.
  - `jobs`: `heartbeat_at datetime?`.
  - `scope_lines`: `room str?` (TD-014). Back-fill it from the line's issue room.
  - `issues.room`: existing values mapped through `normalize_room` (TD-017).
  - New table `outbox`: `id`, `to` (JSON list, exactly one address), `subject`, `body`, `status` (`pending|sent|failed`), `attempts int`, `next_attempt_at`, `last_error?`, `created_at`, `sent_at?`, `dedupe_key?`. Unique `dedupe_key` where not null.
  - New table `activity`: `id`, `unit_id` FK, `actor_user_id` FK?, `action` str, `detail` JSON, `at`.
  - New table `reference_uploads`: `id`, `kind` (`inventory|labor`), `content` text, `sha256`, `row_count int`, `uploaded_by` FK?, `active bool`, `created_at`. Partial unique `(kind)` where `active`.
  - `qa_reports.decision` comment lists `pending|passed|failed|superseded`.
  - `media` unique `(unit_id, sha256)` becomes `(unit_id, sha256, phase)`, for Task 4's dedupe by phase.
- `config.py` also refuses epoch numbers and datetimes in `RENO_HOLIDAYS`, which only accepts `YYYY-MM-DD`. This is the settings part of TD-003.

- [ ] **Step 1: Write the failing tests:**
  - `test_prod_refuses_default_secret`
  - `test_timezone_must_exist` (`RENO_TIMEZONE=Mars/Olympus` → `ValidationError`)
  - `test_gcs_backend_needs_bucket`
  - `test_relative_paths_resolve_against_base_dir`
  - `test_local_today_crosses_midnight` (`local_today` for `America/Los_Angeles` at `2026-12-02T03:00Z` is 2026-12-01)
  - `test_migration_0003_up_down_up`
  - `test_issue_rooms_normalised_by_migration` (`living room` → `Living`)
  - `test_scope_line_room_backfilled`
  - `test_one_active_reference_upload_per_kind`
  - `test_same_media_hash_allowed_in_two_phases`
  - `test_holidays_refuse_epoch_and_datetime`
  - `test_commit_author_check_skipped_outside_upstream`
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py tests/db tests/test_timeutil.py -v` → FAIL.
- [ ] **Step 3: Implement**, then `uv sync --all-extras` and `uv run python scripts/gen_db_schema.py`. Add the new variables to `.env.example` as placeholders, with `RENO_SECRET_KEY=changeme` kept.
- [ ] **Step 4: Run** the full suite, `ruff` and `mypy src` → PASS.
- [ ] **Step 5: Commit** `feat: phase 3 settings, dependencies and migration 0003`.

---

### Task 2: App shell, auth, CSRF, design system

**Files:**
- Create:
  - `web/__init__.py`, `web/app.py`, `web/deps.py`, `web/security.py`, `web/errors.py`, `web/forms.py`, `web/cli.py`
  - `web/routes/__init__.py`, `web/routes/auth.py`
  - `web/templates/base.html`, `web/templates/auth/login.html`, `web/templates/errors/{403,404,409,500}.html`
  - `web/static/app.css`, `web/static/vendor/htmx.min.js`, `web/static/vendor/README.md`, `web/static/fonts/montserrat-{300,500,600}.woff2`, `web/static/fonts/OFL.txt`
  - `services/users.py`, `services/activity.py`
  - `services/reference_admin.py`, with `active_reference` only. Task 7 adds the upload functions.
- Modify:
  - `jobs/worker.py`: `WorkerContext` gains `reference(s) -> Reference`, backed by `active_reference`. The `plan_unit` and `qa_unit` handlers call `ctx.reference(s)`.
  - `docs/DESIGN.md`, `docs/FRONTEND.md`: tokens and conventions. These docs belong to this task, because the code defines them.
- Test: `tests/web/conftest.py`, `tests/web/test_auth.py`, `tests/web/test_security_headers.py`, `tests/web/test_access_matrix.py`, `tests/web/test_cli.py`, `tests/services/test_users.py`

**Interfaces:**
- `web/app.py`:
  - `create_app(settings: Settings, factory: sessionmaker[Session], store: MediaStore) -> FastAPI`
  - `include_routes(app, package="reno_agents.web.routes")` imports every module and calls its `router`. Like `load_handlers`, so later tasks never edit `app.py`.
  - `main()` runs uvicorn on `0.0.0.0:$PORT` (default 8000).
- `web/deps.py`:
  - `db(request) -> Iterator[Session]`: one session per request. Commits on success, rolls back on any exception.
  - `current_user(request, s) -> User`: redirects to `/login?next=` when there's no session; raises 401 for HTMX requests.
  - `require_roles(*roles: str) -> Depends`: 403 unless the user holds one of the roles. `admin` doesn't imply the others.
  - `unit_for(unit_id, s) -> Unit`: 404 if missing.
  - `owned(s, model, obj_id, unit_id)`: 404 unless `obj.unit_id == unit_id`, following `scope_line_id`/`po_id` joins where needed.
- `web/security.py`:
  - `hash_password(pw: str) -> str`
  - `verify_password(pw: str, stored: str | None) -> bool` (constant time; a `None` hash verifies against a dummy hash)
  - `csrf_token(request) -> str`
  - `check_csrf(request)`: a form field `csrf_token` or header `X-CSRF-Token`. 403 on a mismatch.
  - `SecurityHeadersMiddleware`: the headers in Global Constraints.
  - Password rule: at least 12 characters, at most 256.
- `web/errors.py` maps:
  - `PermissionError` → 403
  - `LookupError` → 404
  - `InvalidTransition` and `GuardFailed` → 409, with the reason
  - `ValueError` and `MissingEstimate` → 422, with the reason
  - anything else → 500, with an id in the page and the details in the log

  Reasons are shown escaped. HTMX requests get a fragment.
- `services/users.py`:
  - `create_user(s, *, email, display_name, roles, password=None) -> User` (roles validated against the six in §2; email lowercased and unique)
  - `set_password(s, user_id, password)` (bumps `session_epoch`)
  - `set_roles(s, user_id, roles, *, actor_id)`: an admin can't remove their own `admin` role if they are the last active admin.
  - `deactivate(s, user_id, *, actor_id)` (same last-admin rule; bumps `session_epoch`)
  - `authenticate(s, email, password, *, now, settings) -> User | None` (lockout per Decisions; resets `failed_logins` on success)
- `services/activity.py`: `log_activity(s, unit_id, *, actor_id, action: str, detail: Mapping[str, Any]) -> None`.
- `services/reference_admin.py`: `active_reference(s, settings) -> Reference`:
  - takes the active `reference_uploads` row of each kind, else the settings CSV;
  - caches by `(inventory_upload_id, labor_upload_id)`;
  - the web app and `WorkerContext.reference(s)` both use it.
- Routes: `GET /login`, `POST /login`, `POST /logout`, `GET /healthz` (no auth; returns `{"ok": true}` with no other details).
- `reno-admin`:
  - `create-admin --email E --name N`: reads the password with `getpass`, or from stdin with `--password-stdin`.
  - `set-password --email E`
- **Design system (`static/app.css`).** These Grassurn Tech tokens are `:root` variables:
  - teal: `--teal-dark #2D5C5A`, `--teal-mid #5B9490`, `--teal-light #7BB5B1`
  - black and white: `--black #0A0A0A`, `--pure-black #000000`, `--white #FFFFFF`, `--off-white #F5F7F7`
  - grays: `--gray-50 #F9FAFB` … `--gray-700 #374151`
  - fonts: Montserrat 300/500/600 for headings; the system UI stack for body text
  - headings use `-0.025em` tracking
  - `--radius 8px` (`4px` for tags, `9999px` for pills)
  - no shadow at rest; `shadow-md` on hover
  - motion: `0.2s cubic-bezier(0.4,0,0.2,1)`

  Components:
  - black header and footer
  - primary button: black → `#374151` on hover
  - teal button: `#2D5C5A` → `#5B9490` on hover
  - ghost button
  - card: gray-50, 24 px padding
  - input: 1 px `#E5E7EB`; focus ring `0 0 0 3px rgba(10,10,10,.08)`
  - `.data-table`
  - `.tag`, `.tag.teal`
  - stage badges

  The app uses the brand's **web-app scale**, not its marketing hero sizes: H1 32 px / 300, H2 24 px / 300, H3 18 px / 500, body 15 px.
  - Never use `#10B981`.
  - Teal text on white is only for 18 px+ text, because `#5B9490` on white is 3.5:1. Smaller text and links use `#2D5C5A`.
  - The layout is a container of at most 1280 px, padded 16/24/48 px. Navigation collapses to a menu below 768 px.

- [ ] **Step 1: Write the failing tests:**
  - `test_login_logout_roundtrip`
  - `test_wrong_password_and_unknown_user_take_similar_paths` (both call `verify_password` once)
  - `test_lockout_after_five_failures_then_expires`
  - `test_session_rebuilt_on_login` (the old cookie value is invalid afterwards)
  - `test_password_change_ends_other_sessions`
  - `test_post_without_csrf_is_403`
  - `test_next_param_rejects_offsite_redirect` (`next=https://evil.example.com` → `/`)
  - `test_security_headers_on_every_page`
  - `test_cookie_flags_secure_in_prod`
  - `test_htmx_vendored_hash_matches_readme`
  - `test_no_external_urls_in_templates_or_css` (no `http` in `templates/` or `static/app.css`)
  - `test_brand_tokens_present_and_no_old_emerald` (`#2D5C5A` and `#5B9490` are in `app.css`, `#10B981` isn't)
  - `test_last_admin_cannot_demote_self`
  - `test_create_admin_cli_reads_password_from_stdin`
  - `test_access_matrix`: a table of `(method, path, allowed roles)` that every later screen task appends to. For each row, every role gets 200/303 if allowed, else 403; anonymous users get a redirect to `/login`. A route that isn't in the table fails the test.
- [ ] **Step 2: Run** `uv run pytest tests/web tests/services/test_users.py -v` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the full suite → PASS. Also run `uv run reno-web` and check that `/healthz` answers and `/login` renders. Take a screenshot of `/login` at 360 px and at 1280 px.
- [ ] **Step 5: Commit** `feat: web app shell, auth, CSRF and Grassurn design system`.

---

### Task 3: Planning and coordination fixes (TD-013, TD-014, TD-017 scope, TD-019 actor)

**Files:**
- Modify: `services/planning.py`, `services/coordination.py`
- Test: `tests/services/test_planning.py`, `tests/services/test_coordination.py` (extend). Remove the strict-xfail marks for F-2, F-3 and ADV2-L4 in `tests/qa/`.

**Interfaces** (changes only):
- `submit_scope` raises `ValueError("scope is empty")` when no lines are included, and `ValueError("scope total must be greater than 0")` when the total is 0 (F-2, F-3).
- `set_installed_item(s, scope_line_id, sku, *, actor_id, today, ref)` and `set_task_status(s, task_id, status, *, actor_id, today, remaining_hours=None)`:
  - only the unit's PM may call them (`PermissionError`);
  - each writes an `activity` row (ADV2-L4).
- `record_cost` and `record_invoice` refuse unless the unit is `in_progress` or `complete` (TD-014).
- `_draft_pos` uses the approved line's `materials` / `purchase_qty` for the unit cost, not the current inventory price (TD-014).
- `ChangeLine` gains `room: str`, which is required when `issue_id is None` and normalised. `mark_work_complete` requires after media for those rooms too (TD-014).
- New `link_procurement_line(s, scope_line_id, sku, *, actor_id, today, ref, settings) -> ScopeLine` (TD-013):
  - the line must be `procurement_needed`, and the SKU must be active;
  - it sets `primary_sku`, recomputes materials with `line_cost`, and records the difference against the PM estimate as a flag `estimate_changed`;
  - if the unit is `approved` or `in_progress`, it drafts a PO for that line and sets `materials_ready`.
- An impossible schedule raises `ValueError` **before** the approval is written (TD-014).
- Remaining hours above 10,000 raise `ValueError`, instead of being clamped silently (TD-014).

- [ ] **Step 1: Failing tests:**
  - `test_empty_scope_refused`
  - `test_zero_total_scope_refused`
  - `test_installed_item_needs_unit_pm_and_is_logged`
  - `test_task_status_needs_unit_pm_and_is_logged`
  - `test_cost_refused_after_ready_to_lease`
  - `test_po_uses_approved_line_price_after_inventory_price_change`
  - `test_change_line_without_issue_needs_room_and_after_media`
  - `test_link_procurement_line_drafts_po_and_sets_materials_ready`
  - `test_impossible_schedule_refused_before_approval_written`
  - Also: the F-2/F-3/ADV2-L4 pins now pass with their marks removed.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement**, and update every caller of the changed signatures (the e2e test and the services tests). **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `fix: TD-013, TD-014, TD-017 scope rules and recorded-swap actor`.

---

### Task 4: Media hardening and GCS store (TD-009, TD-018, TD-019 media)

**Files:**
- Modify: `media/intake.py`, `media/video.py`, `media/adapter.py`
- Create: `media/gcs.py`, `media/factory.py`, `services/media_sweep.py` (orphan sweep handler; it lives in `services/` so `load_handlers` finds it)
- Test: `tests/media/test_intake.py`, `tests/media/test_video.py` (extend), `tests/media/test_gcs.py`, `tests/media/test_sweep.py`. Remove the ADV2-M3, L3, L5 and L6 xfail marks.

**Interfaces:**
- `strip_video_metadata`:
  - maps `0:V:0` and the first audio stream only;
  - drops H.264 SEI with `-bsf:v filter_units=remove_types=6` when the codec is h264;
  - refuses MJPEG video (`MediaRejected("unsupported video codec")`).

  Every ffmpeg/ffprobe call passes `-protocol_whitelist file` and an explicit `-f mov`/`-f mp4` from the detected mime (ADV2-M3, L5).
- `probe` reads the rotation side data and stores the rotated width and height (TD-009).
- Frame extraction has a whole-video budget: at most `min(600 s, job_stale_after_s / 3)` seconds in total, then it stops with the frames it has (ADV2-L6).
- `ingest_file`: a duplicate with a **different phase** is stored as a new row that shares the storage key, so the before row stays and the after row is new. The `(unit_id, sha256)` unique constraint becomes `(unit_id, sha256, phase)` in migration 0003 (F-4/ADV2-L3). Task 1 makes the constraint change.
- Photos keep their ICC profile (TD-009).
- A module-level semaphore allows one image decode at a time per process. Peak memory is documented (TD-009).
- `GcsMediaStore(bucket: str, client: Any | None = None)` implements `MediaStore`:
  - `local_path` downloads to a temp file, cached per key for the process;
  - keys are validated like `LocalMediaStore`.
- `make_store(settings) -> MediaStore`. `google-cloud-storage` is imported lazily, with a clear error if the extra is missing.
- `@register("sweep_media")` handler: deletes stored files with no `media`/`media_frames` row that are older than 1 hour (TD-009 orphans). Task 5's scheduler enqueues it daily.

- [ ] **Step 1: Failing tests:**
  - `test_strip_args_map_first_video_and_audio_only` (argument-list test; runs without ffmpeg)
  - `test_strip_removes_cover_art_gps` (`requires_ffmpeg`; fixture made at test time: an MP4 with an attached JPEG carrying GPS EXIF)
  - `test_mjpeg_video_refused` (`requires_ffmpeg`)
  - `test_ffmpeg_inputs_pin_format_and_protocol`
  - `test_portrait_video_dimensions_rotated` (`requires_ffmpeg`)
  - `test_frame_budget_stops_extraction` (uses a fake `_grab_frame` that sleeps)
  - `test_same_bytes_as_before_and_after_gives_two_rows`
  - `test_icc_profile_kept`
  - `test_gcs_store_put_get_delete_with_fake_client`
  - `test_gcs_key_traversal_rejected`
  - `test_make_store_without_extra_raises_clear_error`
  - `test_sweep_deletes_only_old_orphans`
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS (the ffmpeg tests run in CI).
- [ ] **Step 5: Commit** `fix: media stream mapping, rotation, dedupe by phase; add GCS store and orphan sweep`.

---

### Task 5: Delivery — outbox, SMTP, scheduler, heartbeat (TD-006, TD-015, TD-016 delivery)

**Files:**
- Create: `notify/smtp.py`, `notify/outbox.py`, `jobs/schedule.py`, `jobs/heartbeat.py`
- Modify: `jobs/worker.py`, `services/daily.py`
- Test: `tests/notify/test_smtp.py`, `tests/notify/test_outbox.py`, `tests/jobs/test_schedule.py`, `tests/jobs/test_heartbeat.py`, `tests/services/test_daily.py` (extend)

**Interfaces:**
- `notify/outbox.py`:
  - `queue_message(s, to: Sequence[str], subject: str, body: str, *, dedupe_key: str | None = None) -> list[Outbox]` writes one row per recipient. A repeated `dedupe_key + recipient` is a no-op. The subject is put on one line, with CR/LF and other control characters removed.
  - `send_outbox(factory, notifier, *, now, settings, limit=50) -> int`:
    - claims pending rows with `next_attempt_at <= now`;
    - sends each one in its own transaction;
    - backs off `60·2^(n-1)` s;
    - marks a row `failed` after `outbox_max_attempts`;
    - logs ids only.
- `notify/smtp.py`: `SmtpNotifier(settings)` implements `Notifier`:
  - one recipient per `send`;
  - STARTTLS when set;
  - a 30 s timeout;
  - builds the message with `email.message.EmailMessage`.
- `worker.default_context()` uses `SmtpNotifier` when `smtp_host` is set, else `LogNotifier`.
- Each `run_once` tick also runs these steps, in this order:
  1. `maybe_enqueue_daily`
  2. `send_outbox`
  3. the existing claim
- `jobs/schedule.py`: `maybe_enqueue_daily(s, *, now: datetime, settings) -> Job | None`:
  - uses the local time in `settings.timezone`;
  - enqueues `daily_run` with `payload={"run_date": iso}` when local hour ≥ `daily_run_hour`, there's no summary row for that date and no unfinished `daily_run` job;
  - also enqueues `sweep_media` once per local day.
- `services/daily.py`:
  - `daily_run` reads `run_date` from the payload (default `local_today`);
  - it **queues** the summary and escalations through `queue_message`, with dedupe keys `summary:<date>` and `esc:<unit>:<kind>:<key>:<magnitude>`, instead of calling `notifier.send`;
  - escalations for a unit with no active PM go to every active asset manager (TD-015);
  - the `before_send` hook stays: it now runs before queueing;
  - a test covers the model timeout (TD-016).
- `jobs/heartbeat.py`: `with heartbeat(factory, job_id, every_s):` is a context manager. A daemon thread updates `jobs.heartbeat_at` every `every_s` in its own session. `requeue_stale` treats a job as stale only when `max(locked_at, heartbeat_at)` is older than the limit (TD-006). `run_once` wraps each handler in it.

- [ ] **Step 1: Failing tests:**
  - `test_summary_queued_once_per_recipient_and_sent_after_commit`
  - `test_smtp_down_retries_with_backoff_then_failed` (fake SMTP class raises `SMTPConnectError`)
  - `test_no_duplicate_after_smtp_recovers`
  - `test_subject_header_injection_neutralised`
  - `test_escalation_without_pm_goes_to_asset_managers`
  - `test_schedule_enqueues_after_local_hour_once` (with `America/New_York`)
  - `test_schedule_reenqueues_when_refused_run_left_no_summary`
  - `test_live_slow_handler_not_requeued_while_heartbeating`
  - `test_dead_worker_requeued_after_heartbeat_stops`
  - `test_daily_model_timeout_falls_back` (`TD-016`)
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: email outbox, SMTP, worker scheduler and job heartbeat`.

---

### Task 6: Agent services — QA batching, QA fixes, re-assess (TD-003, TD-011, TD-015 QA, TD-016 QA, TD-019 QA)

**Files:**
- Modify: `services/qa_review.py`, `agents/qa.py`, `services/assessment.py`, `calc/qa_metrics.py`
- Test: `tests/services/test_qa_review.py`, `tests/services/test_assessment.py`, `tests/calc/test_qa_metrics.py` (extend). Remove the TD-003 and QA-Low xfail marks that this task fixes.

**Interfaces:**
- **QA batching (TD-015).**
  - `run_qa` splits the media **per room** into batches within `batch_max_items` / `batch_max_mb`. Each batch sees only the LINE/ISSUE rows of its room, plus the `unassigned` rows in the first batch.
  - Code merges the verdicts across batches. The batches cover disjoint line ids; if the model answers about a line outside its batch, that answer is ignored.
  - With one batch, behaviour is unchanged.
  - The model is called once per batch, sequentially.
- `QaAgentOutput` notes and summary are **clipped** by a `BeforeValidator`, not rejected (F-5).
- `decide_qa(..., report_id: str, ...)`:
  - it must be the pending report, else `InvalidTransition("the QA report changed; reload")`;
  - the unit row is locked before the reports are read (F-6/ADV2-L7);
  - a note counts as written only if it has at least 3 visible characters after removing invisible characters (ADV2-L1).
- QA row text: field labels inside descriptions are neutralised (`installed:` → `installed -`), and money-like amounts are replaced with `[amount]` (ADV2-M1 residual, TD-016).
- Rework tasks get scheduled dates from `build_schedule` starting at `today`, and `materials_ready` from the line's item lead time (TD-016).
- New `request_qa_rerun(s, unit_id, *, actor_id) -> Job`: PM or QA reviewer; the unit must be in `qa_review` (TD-016).
- `run_assessment`: kept issues (manual, edited or removed) are listed in the consolidation call, and new findings that match one are dropped (TD-011). Issue rooms go through `normalize_room` (TD-017).
- `calc/qa_metrics.py`: resolves the rest of TD-003:
  - `recorded_swaps=None` → `TypeError` with a clear message;
  - generators are refused;
  - a zero-cost deviating line counts in the per-line list;
  - the `date.min` timeline raises `ValueError`;
  - epoch/datetime `RENO_HOLIDAYS` are refused in `config` (Task 1 owns `config.py`: **wave 0 adds this validator**);
  - a falsy `rooms_missing_after_media` keeps failing closed.

  Fix the pin `test_overspend_alert_huge_budget_digits` by building its input in `localcontext(prec=60)`.

- [ ] **Step 1: Failing tests:**
  - `test_qa_batches_by_room_and_merges`
  - `test_qa_batch_verdict_for_other_room_ignored`
  - `test_qa_100_photos_stay_under_inline_cap` (reuse the measuring helper from `tests/live`)
  - `test_long_note_clipped_not_rejected`
  - `test_decide_qa_bound_to_report_id`
  - `test_invisible_note_not_a_note`
  - `test_field_label_and_amount_neutralised_in_qa_rows`
  - `test_rework_tasks_scheduled_with_lead_time`
  - `test_request_qa_rerun_roles_and_stage`
  - `test_reassess_does_not_resurrect_edited_or_removed_issue`
  - `test_issue_room_normalised`
  - Also: the TD-003 pins now pass.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `fix: QA batching and decision binding, re-assess keeps human edits, TD-003 edge cases`.

---

### Task 7: Reference uploads and CSV guard (TD-001)

**Files:**
- Create: `web/bundle.py` (`safe_csv_cell` only; Task 13 adds the zip)
- Modify: `services/reference_admin.py` (add the upload side)
- Modify: `inventory/schema.py`, `reference.py`
- Test: `tests/services/test_reference_admin.py`, `tests/inventory/test_loader.py` (extend). Remove the TD-001 xfail marks.

**Interfaces:**
- `upload_reference(s, kind: Literal["inventory","labor"], text: str, *, actor_id, settings) -> LoadResult`:
  - validates with the loaders;
  - on success, stores the upload as the active one and deactivates the previous one;
  - on failure, stores nothing and returns the row errors (at most 500).
- `active_reference` already exists (Task 2); this task adds the write side:
- `reference_history(s, kind) -> list[ReferenceUpload]`
- `activate_upload(s, upload_id, *, actor_id)` rolls back to an earlier upload.
- TD-001 guard:
  - strip zero-width characters, BOM and bidi marks before the formula check; refuse U+2028/2029;
  - **accept** a leading `-` or `+` followed by a digit, or by a space and text (e.g. `-20F rated`);
  - refuse `=`, `@`, and `+`/`-` followed by a letter or `(`.
- `safe_csv_cell(value: str) -> str`: prefixes `'` to any cell starting with `= + - @ \t \r`. Every CSV export uses it.
- The other TD-001 refusals (dates with a time, `$`, `1,000`, line breaks) **stay refused**. They're documented in the admin upload help text as "fix the file", per core belief 3. The tracker row is closed with that note.

- [ ] **Step 1: Failing tests:**
  - `test_upload_replaces_active_and_worker_sees_it` (`active_reference` returns the new catalog without a restart)
  - `test_bad_upload_changes_nothing_and_lists_rows`
  - `test_rollback_to_previous_upload`
  - `test_zero_width_prefixed_formula_refused`
  - `test_minus_twenty_f_rated_accepted`
  - `test_safe_csv_cell_neutralises_formula`
  - Also: the TD-001 pins now pass.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: inventory and labor uploads with rollback; TD-001 CSV guard`.

---

### Task 7A: Agent-first CLI, `adk web` playground and adopter guide

The goal is that someone who forks the repo can run the agents on their own photos in a few
minutes, with no web app and no Python code.

**Files:**
- Create:
  - `src/reno_agents/cli/__init__.py`, `src/reno_agents/cli/main.py` (argparse, no new dependency)
  - `src/reno_agents/cli/demo.py`
  - `adk_apps/assessor/agent.py`, `adk_apps/planner/agent.py`, `adk_apps/README.md`
  - `docs/guides/adopting.md`
- Modify:
  - `README.md`: a new first section, "Try the agents in 5 minutes"
  - `CONTRIBUTING.md`: a note that forks don't need the upstream commit-email check
- Test: `tests/cli/test_cli.py`, `tests/cli/test_demo.py`, `tests/test_adk_apps.py`

**Interfaces:**
- `reno` commands. Each one opens a session, calls the Phase 2 service **directly** (a CLI process is not a web request, so `asyncio.run` is fine), commits, and prints a table, or JSON with `--json`:
  - `reno init`: runs `alembic upgrade head`, creates `media_root`, checks that the reference data loads, and prints next steps.
  - `reno unit create CODE --label L [--bedrooms N --bathrooms N --sq-ft N]`
  - `reno media add CODE FILE... --phase before|progress|after [--room ROOM]` calls `ingest_many` and prints stored, duplicate and rejected files with reasons.
  - `reno assess CODE` calls `run_assessment` and prints the issues: room, category, severity, quantity, confidence, and evidence ids.
  - `reno plan CODE` calls `run_planning` and prints the scope lines by tier, with code-computed costs, flags and tier totals.
  - `reno show CODE [--json]` prints the unit, stage, issues and lines. `--json` is stable output for scripting: Decimals as strings, ids as given.
  - `reno demo [--photos DIR] [--fake]`:
    - uses a throwaway SQLite database under `data/local/demo/`;
    - runs create → media add → assess → plan;
    - prints the result and the path to the database.

    `--fake` runs offline with canned answers built from the photo ids. They come from `DemoLlm(BaseLlm)` in `cli/demo.py`, because `tests/fakes.py` isn't shipped in the package. That shows the whole flow with no key and no cost, and the output is labelled "FAKE MODEL". Without `--fake`, it uses the configured models and needs the provider key. If the key is missing, it says which variable to set and exits with code 2.
  - Errors are one line on stderr with exit code 1, the same messages the services raise. No traceback unless `--debug`.
- `adk_apps/<agent>/agent.py` exposes `root_agent` built by the existing `build_*_agent(settings.<agent>_model)`, so `uv run adk web adk_apps` opens ADK's dev UI for each agent. `adk_apps/README.md` explains:
  - this is a playground: output there is **not reconciled or stored**;
  - media ids in the dev UI are whatever the user types;
  - the CLI or the app is the real path.
- `docs/guides/adopting.md`, "Use this for your own company", covers:
  1. Fork or clone, then the one key to set.
  2. Replace `data/sample/*.csv` with your inventory and labor rates: the column reference and common row errors. **Keep real prices out of a public fork**; use the admin upload (Task 7), which stores them in your database, not git.
  3. Tune `config/tier_rules.toml` and the thresholds.
  4. Choose models per agent, including local models through LiteLLM.
  5. Run the CLI, then the web app, then deploy.
  6. How to stay up to date with upstream (merge from `main`; migrations run with `reno init`).

- [ ] **Step 1: Failing tests:**
  - `test_init_then_create_add_assess_plan_show_with_fake_model` (CliRunner-style, through `main(argv)`, with `build_model` patched to a `FakeLlm`)
  - `test_show_json_is_stable_and_has_decimal_strings`
  - `test_demo_fake_runs_offline_and_labels_output` (`build_model` patched to raise if called)
  - `test_demo_without_key_exits_2_with_variable_name`
  - `test_media_add_reports_rejections_and_continues`
  - `test_cli_error_is_one_line_exit_1`
  - `test_adk_apps_expose_root_agent_with_preamble` (imports each `agent.py`; `assert_has_preamble(root_agent)`)
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS. Then from a clean clone, run `uv sync && uv run reno demo --fake` and paste its output into the README quick start.
- [ ] **Step 5: Commit** `feat: agent-first reno CLI, adk web playground and adopter guide`.

---

### Task 8: Portfolio dashboard, unit page, media serving, leasing view

**Files:**
- Create: `web/routes/{dashboard,units,media,leasing}.py`, `web/templates/{dashboard,units,leasing}/…`, `web/static/units.css`
- Test: `tests/web/test_dashboard.py`, `tests/web/test_unit_page.py`, `tests/web/test_media_routes.py`, `tests/web/test_leasing.py`

**Interfaces:**
- `GET /`, the dashboard (any signed-in role except leasing-only users, who are sent to `/leasing`):
  - filters: `stage`, `pm`, `at_risk=1`;
  - key numbers: counts by stage, plus approved, spent and projected budget for in-progress units (reuse `daily._facts` through a public `portfolio_facts(s, today, settings)`);
  - the latest daily summary (`DailySummary.body`, shown as preformatted escaped text), as spec §5.3 asks;
  - paginated 50 at a time;
  - **sorted in Python by code** (TD-008 note).
- `GET /units/{id}`, the unit page. Its sections are:
  - header: code, label, stage badge, PM;
  - media gallery by phase and room;
  - issues;
  - plan tiers (link to Task 10);
  - approvals;
  - roadmap (tasks by trade, with planned and projected dates);
  - POs;
  - budget vs actual per line;
  - timeline;
  - audit log (`stage_events` and `activity` merged by time);
  - jobs for this unit, with status.

  Each section is an HTMX partial at `GET /units/{id}/_{section}`.
- `GET /units/{id}/media/{media_id}` (and `/thumb`): streams with `Range` support, `Content-Type` from the stored mime, and `Content-Disposition: inline; filename="<media_id>.<ext>"`. The original filename is never used.
- `GET /units/{id}/media/{media_id}/frames/{frame_id}`
- Evidence links render as `…/media/<id>#t=<ts>`.
- `GET /leasing`: `ready_to_lease` units, read-only (leasing and admin roles, plus PM and asset manager).

- [ ] **Step 1: Failing tests:**
  - `test_dashboard_filters_and_counts`
  - `test_dashboard_shows_latest_daily_summary`
  - `test_dashboard_100_units_renders_under_300ms` (SQLite, sample data generated in the test)
  - `test_unit_page_sections_render_for_each_stage` (parametrised over every `Stage`)
  - `test_media_from_other_unit_is_404`
  - `test_video_range_request_206`
  - `test_evidence_link_has_timestamp_fragment`
  - `test_hostile_issue_text_escaped_on_unit_page` (`<script>` stays as text)
  - `test_leasing_sees_only_ready_units`
  - Also: append these routes to the access matrix.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS. Screenshot the dashboard and unit page at 360 px and 1280 px.
- [ ] **Step 5: Commit** `feat: portfolio dashboard, unit page, media serving and leasing view`.

---

### Task 9: Upload, issue review and job status

**Files:**
- Create: `web/routes/{uploads,issues,jobs}.py`, `web/templates/{uploads,issues,jobs}/…`, `web/static/upload.js`, `web/static/uploads.css`
- Test: `tests/web/test_uploads.py`, `tests/web/test_issues.py`, `tests/web/test_jobs_routes.py`

**Interfaces:**
- `GET /units/new` and `POST /units` (PM or admin) create a unit with `create_unit`.
- `GET /upload` is the mobile-first upload page: pick the unit, the phase and the room per file. Field inspector and PM.
- `POST /units/{id}/media` takes one file per request (`upload.js`) or a multipart batch (no-JS fallback):
  - each file is streamed in 1 MB chunks to a temp file;
  - a file goes over its limit → 413 for that file, with the reason; the rest of the batch continues;
  - each file is passed to `ingest_file`;
  - the response is an HTMX row for each file: stored, duplicate, or rejected with the reason;
  - more than `max_items_per_upload` files in one batch → 422 before any file is read.
- `POST /units/{id}/assess` (field inspector or PM) enqueues `assess_unit` with `actor_id`. It's allowed in `draft` and `assessed`. "Re-run assessor" is the same route.
- Issue routes: `POST /units/{id}/issues/{issue_id}/edit`, `/remove` and `/units/{id}/issues/add` call `edit_issue`, `remove_issue` and `add_issue`. Field inspector or PM. Low-confidence issues show a "needs a human look" tag.
- `POST /units/{id}/plan` (PM) enqueues `plan_unit`.
- Jobs:
  - `GET /units/{id}/_jobs` polls every 3 s via `hx-trigger="every 3s"` while a job is queued or running, then stops.
  - `GET /jobs?status=failed` (admin) lists failed jobs.
  - `POST /jobs/{id}/retry` (admin, or the unit's PM) re-enqueues the same kind and unit.
  - `jobs.error` is shown to admins only.

- [ ] **Step 1: Failing tests:**
  - `test_upload_streams_and_refuses_oversize_before_full_read` (an upload over the cap; the endpoint stops at cap + 1 MB, checked with a counting stream)
  - `test_upload_batch_one_bad_file_others_stored`
  - `test_retry_same_file_is_duplicate_not_new`
  - `test_filename_with_path_and_control_chars_never_used`
  - `test_over_item_limit_refused_before_reading`
  - `test_assess_enqueues_only_never_calls_model` (`build_model` patched to raise)
  - `test_issue_edit_after_approval_refused_409`
  - `test_job_status_polling_stops_when_done`
  - `test_failed_job_retry_requires_role`
  - Also: append to the access matrix.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS. Check the upload page by hand at 360 px with the browser's network throttling, and screenshot it.
- [ ] **Step 5: Commit** `feat: mobile upload with per-file retry, issue review and job status`.

---

### Task 10: Plan selection, approvals inbox, POs and PO PDF

**Files:**
- Create: `web/routes/{plan,approvals,pos}.py`, `web/templates/{plan,approvals,pos}/…`, `web/pdf.py` (`po_pdf`), `web/static/plan.css`
- Test: `tests/web/test_plan.py`, `tests/web/test_approvals.py`, `tests/web/test_pos.py`, `tests/web/test_pdf.py`

**Interfaces:**
- `GET /units/{id}/plan` shows the tiers side by side (High / Medium / Low). Each line has:
  - an include checkbox;
  - a fallback swap select (primary plus fallbacks, with grade and lead time);
  - an estimate input for procurement lines;
  - a live total, recomputed by `POST /units/{id}/plan/_total` with code prices (HTMX).
- `POST /units/{id}/plan/submit` calls `submit_scope`. The form carries `stage_seen`; if the unit's stage changed, the response is 409 "this unit changed, reload".
- `GET /approvals` is the inbox. It shows each signed-in user only the sections they can act on:
  - asset managers see pending scope approvals and change requests;
  - PMs see draft POs for their own units.
  - `POST /approvals/{approval_id}/decide` calls `decide_am_approval` or `decide_change_request`, with a note.
- `GET /units/{id}/pos/{po_id}` shows the PO.
  - `POST …/sign` calls `sign_po` with `expected_delivery`.
  - `POST …/delivery` calls `set_expected_delivery`.
  - `GET …/pdf` returns `po_pdf`.
- `po_pdf(po, lines, unit, settings) -> bytes`:
  - A4;
  - Grassurn tokens: a black header band with "GRASSURN TECH" text, and Montserrat registered from the vendored fonts;
  - supplier, lines, totals and status;
  - "Draft — not issued" watermark until signed;
  - all text drawn as text, and long text wrapped.

- [ ] **Step 1: Failing tests:**
  - `test_plan_total_matches_code_price`
  - `test_submit_over_threshold_goes_to_inbox`
  - `test_stale_submit_is_409`
  - `test_am_cannot_approve_own_request_403`
  - `test_only_unit_pm_signs_po_403`
  - `test_inbox_shows_each_role_only_its_items`
  - `test_po_pdf_contains_lines_and_draft_watermark` (text extracted from the PDF bytes)
  - `test_po_pdf_hostile_description_is_text`
  - Also: append to the access matrix.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS. Screenshot the plan page at both widths.
- [ ] **Step 5: Commit** `feat: plan selection, approvals inbox, PO sign-off and PO PDF`.

---

### Task 11: Admin — users, settings view, inventory and labor upload

**Files:**
- Create: `web/routes/admin.py`, `web/templates/admin/…`
- Test: `tests/web/test_admin.py`

**Interfaces:**
- `GET /admin/users`, `POST /admin/users`, `POST /admin/users/{id}/roles`, `/deactivate` and `/password`. These are admin only and use `services/users.py`. The page never shows a password hash.
- `GET /admin/settings` shows the effective settings:
  - `SecretStr` fields and `smtp_user` are masked;
  - model names, paths and thresholds are shown;
  - the page says "set in the environment; restart to change".
- `GET /admin/reference`:
  - upload forms for inventory and labor CSV (max 5 MB);
  - the row-error table from `LoadResult.errors`;
  - upload history with "activate".
- `GET /admin/outbox?status=failed` lists failed emails, with a retry button.

- [ ] **Step 1: Failing tests:**
  - `test_admin_only_403_for_others`
  - `test_settings_page_masks_secrets` (`RENO_SMTP_PASSWORD`, `RENO_CRON_TOKEN`, `RENO_SECRET_KEY` values absent from the HTML)
  - `test_bad_csv_shows_row_errors_and_keeps_active`
  - `test_csv_cell_with_script_escaped_in_error_table`
  - `test_outbox_retry_resets_attempts`
  - Also: append to the access matrix.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: admin users, settings view, reference uploads and outbox`.

---

### Task 12: In-progress tracking — tasks, costs, installed items, change requests, completion

**Files:**
- Create: `web/routes/{tracking,changes}.py`, `web/templates/{tracking,changes}/…`, `web/static/tracking.css`
- Test: `tests/web/test_tracking.py`, `tests/web/test_changes.py`

**Interfaces:**
- `POST /units/{id}/tasks/{task_id}/status` (unit PM) calls `set_task_status` with `actor_id`. The status values are `not_started|in_progress|done|blocked`, and the form also takes remaining hours.
- `POST /units/{id}/lines/{line_id}/cost` calls `record_cost`. `POST /units/{id}/invoices` calls `record_invoice`, with a split table whose sum is checked by code. Amounts are parsed with `web/forms.parse_money`; empty, negative or non-numeric input → 422.
- `POST /units/{id}/lines/{line_id}/installed` calls `set_installed_item`. The select shows only active items in the same substitution group.
- `POST /units/{id}/lines/{line_id}/link` (PM) calls `link_procurement_line`.
- Change requests:
  - `GET /units/{id}/changes/new` and `POST /units/{id}/changes` call `submit_change_request`. The form has the same group/task pickers as the plan page, and room is required when there's no issue.
  - The decision is made in Task 10's inbox.
- `POST /units/{id}/start` calls `start_work` (no-PO units). `POST /units/{id}/complete` calls `mark_work_complete`. A missing after-room → 409 naming the rooms, with a link to upload.

- [ ] **Step 1: Failing tests:**
  - `test_task_status_by_non_pm_403`
  - `test_invoice_split_must_sum_422`
  - `test_installed_item_outside_group_shows_change_request_hint`
  - `test_change_request_without_room_refused`
  - `test_complete_names_missing_rooms`
  - `test_complete_enqueues_qa`
  - `test_double_submit_complete_is_409_not_double_job`
  - Also: append to the access matrix.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: progress tracking, costs, installed items, change requests and completion`.

---

### Task 13: QA review screen, QA PDF and bundle

**Files:**
- Create: `web/routes/qa.py`, `web/templates/qa/…`
- Modify: `web/pdf.py` (add `qa_report_pdf`), `web/bundle.py` (add `qa_bundle_zip`)
- Test: `tests/web/test_qa_screen.py`, `tests/web/test_qa_pdf_bundle.py`

**Interfaces:**
- `GET /units/{id}/qa` (QA reviewer, PM, asset manager) shows:
  - the latest report: result badge, the four deviation figures, and flags over 10%;
  - per-line verdicts with side-by-side before/after evidence links;
  - the not-verifiable list;
  - recommended rework (lines judged partial, missing or installed mismatch);
  - earlier reports, collapsed, including `superseded` ones.
- `POST /units/{id}/qa/decide` (QA reviewer) calls `decide_qa` with `report_id` from a hidden field. If a re-run superseded the report → 409.
- `POST /units/{id}/qa/rerun` (PM or QA reviewer) calls `request_qa_rerun`.
- `GET /units/{id}/qa/{report_id}/pdf` returns `qa_report_pdf`.
- `GET …/bundle.zip` returns `qa_bundle_zip`, which holds:
  - `qa-report.pdf`
  - `approved-scope.csv`
  - `purchase-orders.csv`
  - `media-index.csv` (id, phase, room, kind, created_at)

  All CSV cells go through `safe_csv_cell`.

- [ ] **Step 1: Failing tests:**
  - `test_pm_of_unit_sees_but_cannot_decide_403`
  - `test_decide_on_superseded_report_409`
  - `test_pass_flagged_needs_note_422`
  - `test_rerun_from_qa_review_enqueues`
  - `test_bundle_csv_cells_neutralised`
  - `test_qa_pdf_shows_four_figures_and_result`
  - Also: append to the access matrix.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS. Screenshot the QA page at both widths.
- [ ] **Step 5: Commit** `feat: QA review screen, QA PDF and evidence bundle`.

---

### Task 14: Deploy — Nixpacks, Docker, Compose, Cloud Run guide; cron endpoint

**Files:**
- Create:
  - `nixpacks.toml`, `Dockerfile`, `.dockerignore`, `docker-compose.yml`
  - `web/routes/internal.py`
  - `docs/deploy/docker.md`, `docs/deploy/cloud-run.md`
  - `scripts/seed_demo.py` (demo users with `example.com` emails and random passwords printed once; sample units with generated media)
- Modify:
  - `README.md`: quick start with Docker, screenshots from Tasks 8–13, roles, the upload flow
  - `.github/workflows/ci.yml`: a `docker build` job (no push), pinned by SHA like the existing actions
- Test: `tests/web/test_internal.py`, `tests/test_deploy_files.py`

**Interfaces:**
- `POST /internal/daily-run`:
  - returns 404 when `cron_token` is unset;
  - the `Authorization: Bearer <token>` header is compared with `hmac.compare_digest`;
  - on success, it calls `maybe_enqueue_daily` with `now` and returns `{"enqueued": bool}`;
  - it's exempt from CSRF and sessions, and does nothing else.
- `Dockerfile`:
  - built on `python:3.12-slim`, pinned by digest;
  - installs ffmpeg with apt and does `uv sync --frozen --no-dev --extra providers --extra gcs`;
  - runs as a non-root user;
  - `CMD ["reno-web"]`, with an entrypoint that runs `alembic upgrade head` first when `RENO_MIGRATE_ON_START=1`.
- `docker-compose.yml` has these services:
  - `web`, on port 8000;
  - `worker` (`reno-worker`);
  - a named volume for `data/local`;
  - `.env` loaded with `env_file`.
- `nixpacks.toml`:
  - `nixPkgs = ["ffmpeg"]`, with a uv install phase;
  - start command `reno-web`;
  - the worker as a second process, documented.
- `docs/deploy/cloud-run.md` covers:
  - PostgreSQL (Cloud SQL), with `RENO_DATABASE_URL`;
  - `RENO_MEDIA_BACKEND=gcs` + bucket;
  - two services: web, and a worker with minimum instances 1;
  - Cloud Scheduler → `/internal/daily-run` with the token;
  - Secret Manager for keys.

  Documented only; not a CI target, per spec §7.

**From the Rule 2 fixes:** `reno-web` listens on loopback unless `RENO_APP_ENV=prod` or `RENO_WEB_HOST` is set, so the image must set one of them.

- [ ] **Step 1: Failing tests:**
  - `test_cron_endpoint_404_without_token_setting`
  - `test_cron_endpoint_401_wrong_token`
  - `test_cron_endpoint_enqueues_once`
  - `test_dockerfile_runs_non_root_and_pins_base_digest` (parses the file)
  - `test_compose_has_web_and_worker_and_no_inline_secrets`
  - `test_seed_demo_uses_example_com_only`
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** the suite, then locally run `docker compose up` (if Docker is available) and log in with a seeded user. If Docker isn't available, say so in the report.
- [ ] **Step 5: Commit** `feat: Docker, Compose, Nixpacks and Cloud Run guide; cron trigger endpoint`.

---

### Task 15: End-to-end over HTTP

**Files:**
- Create: `tests/e2e/test_web_lifecycle.py`
- Test: itself

- [ ] **Step 1: Write the test.** It mirrors `tests/e2e/test_unit_lifecycle.py`, but every human step goes through `TestClient` (with CSRF tokens) as the right role:
  1. The admin creates the users.
  2. The field inspector uploads before media and triggers the Assessor. Run `run_once`.
  3. The PM edits one issue and triggers the Planner. Run `run_once`.
  4. The PM submits a scope over 15,000. The asset manager approves it from the inbox.
  5. The PM signs the PO and downloads the PO PDF.
  6. The PM sets tasks done, records an invoice split, and uploads after media.
  7. The scheduler enqueues the daily run at local 07:00. The worker runs it and sends the outbox.
  8. The PM marks the work complete. The worker runs QA.
  9. The QA reviewer passes the unit with `report_id`.
  10. Leasing sees the unit on `/leasing`.

  It asserts:
  - the stage sequence;
  - one summary email per recipient;
  - no request made a model call (`build_model` patched to raise outside `run_once`);
  - every response has the security headers.
- [ ] **Step 2: Run** `uv run pytest tests/e2e -v` → PASS (fix wiring if not, and say so).
- [ ] **Step 3: Run** `uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy src` → PASS.
- [ ] **Step 4: Commit** `test: end-to-end lifecycle over HTTP`.

---

### Task 16: Rule 2, docs sync and close-out

- [ ] **Step 1: Rule 2.** Spawn `qa-functional` and `qa-adversarial` in parallel (`isolation: "worktree"`). Give them the branch, the diff range `main..HEAD` and this plan's path. Don't claim it works. Adversarial focus:
  - auth: session fixation and replay after logout, lockout bypass, password reset paths;
  - CSRF on every POST, and HTMX header spoofing;
  - IDOR across units and lines;
  - role escalation and role-combination edge cases;
  - XSS through every text field, filename, room, CSV cell and model output;
  - PDF and CSV injection, and email header injection;
  - upload abuse: slowloris-style partial uploads, oversized and zip-bomb-like files, polyglots;
  - Range header abuse;
  - the cron endpoint;
  - CLI argument abuse: paths, globs, symlinks to files outside the working directory, and `--json` output fed to other tools;
  - SSRF through any URL setting;
  - outbox races;
  - container hardening (root, secrets in layers).
- [ ] **Step 2:** Fix every Critical/High finding, keep QA's regression tests, and re-run the affected agent. Report findings by severity.
- [ ] **Step 3:** Push and open a PR **after the owner's go-ahead**.
- [ ] **Step 4: Rule 1** once the PR exists. Expected A-grade details:
  - `ARCHITECTURE.md`: web layer, outbox, scheduler, storage backends, request-never-calls-a-model invariant;
  - `docs/generated/db-schema.md`;
  - `docs/SECURITY.md`: auth, sessions, CSRF, headers, CSP, cron token, container;
  - `docs/RELIABILITY.md`: outbox, heartbeat, scheduler, SMTP failure, runbooks;
  - `docs/DESIGN.md` and `docs/FRONTEND.md`: confirm they match what was built;
  - `docs/product-specs/`: one spec per screen group, and fill in `new-user-onboarding.md` (the CLI demo, then the first admin, then the seed demo);
  - `docs/QUALITY_SCORE.md`;
  - the tech-debt tracker: delete the resolved rows.

  List the C-graded skips in the PR.
- [ ] **Step 5:** After the merge, move this plan to `completed/` with an outcome line and update `docs/PLANS.md`.
