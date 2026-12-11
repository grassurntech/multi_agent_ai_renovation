# Architecture

Top-level map of the system. Keep this file short; deep dives belong in `docs/design-docs/`.

## System overview
Four AI agents (Reno Assessor, Planner, Coordinator, QA) run the apartment renovation loop — inspect → scope → coordinate → verify — inside a simple web app. People use the app or the CLI; a separate worker runs everything that calls a model. Agents do judgment; a plain, tested domain core does every calculation. Full design: [reno-agents-system.md](docs/design-docs/reno-agents-system.md).

Built so far: phase 1 (domain core), phase 2 (database, media, job worker, agents and services) and phase 3 up to its screens (web app, email delivery, scheduler, PDFs, reference uploads, CLI, GCS storage). Deploy packaging, the cron endpoint and an end-to-end test over HTTP are still open ([plan](docs/exec-plans/active/2026-12-01-phase-3-web-app.md)).

## Components
| Component | Responsibility | Location | Owner doc |
|-----------|----------------|----------|-----------|
| Settings | `RENO_*` environment settings with design defaults and range checks | `src/reno_agents/config.py` | [design §5](docs/design-docs/reno-agents-system.md) |
| Domain | Enums, unit lifecycle state machine, tier rules + severity floor | `src/reno_agents/domain/`, `config/tier_rules.toml` | design §3, §5.2 |
| Inventory | CSV loaders for inventory and labor rates; catalog picks (primary + 2 fallbacks) | `src/reno_agents/inventory/` | design §5.2, §6 |
| Calc | Money, costing and approval rules, working-day schedule (a graph: trade order plus PM "must finish before" links), escalations, the unit page's three statuses, QA metrics | `src/reno_agents/calc/` | design §3, §5.2–5.4 |
| Reference | Loads inventory, labor rates and tier rules once per process | `src/reno_agents/reference.py` | design §6 |
| DB | SQLAlchemy models, exact `DecimalType`, Alembic migrations, generated schema doc | `src/reno_agents/db/` | [db-schema.md](docs/generated/db-schema.md) |
| Media | Store (path-safe keys; local disk or GCS), intake (magic-byte typing, limits, metadata stripping, dedupe), video probe/frames, model-ready labelled parts, issue boxes (per model family in, fractions stored), orphan sweep | `src/reno_agents/media/`, `services/media_sweep.py` | design §4 |
| Jobs | DB-backed queue (atomic claim, backoff, heartbeat, stale requeue), named locks, daily schedule, `reno-worker` with `@register` handlers | `src/reno_agents/jobs/` | [RELIABILITY.md](docs/RELIABILITY.md) |
| Agents | Tool-free ADK `LlmAgent` builders and output schemas; runtime (`run_structured`, one retry, model routing) | `src/reno_agents/agents/` | [tool-free-agents.md](docs/design-docs/tool-free-agents.md) |
| Services | Per-agent use cases: units/stage audit, assessment, planning, scope line editing + approval, coordination (POs, costs, change requests, hand-off), daily run, unit overview and milestones, ready-to-lease / move-in / leased dates, vendors and commissions (quotes, approvals over plan, vendor invoices), task order links, the admin vendor summary, QA review | `src/reno_agents/services/` | design §5 |
| Access | The one rule for who sees and acts on a unit, and the assigning of its PM, inspector and QA reviewer | `services/access.py`, `services/assignment.py` | [unit-assignment.md](docs/design-docs/unit-assignment.md) |
| Notify | Email outbox written with the change it reports; `Notifier` with SMTP, log and memory implementations | `src/reno_agents/notify/`, `emailaddr.py` | [RELIABILITY.md](docs/RELIABILITY.md) |
| Web app | FastAPI + Jinja2 + HTMX screens for every role; route modules are discovered, not registered; PO and QA PDFs, QA evidence zip; `reno-web`, `reno-admin` | `src/reno_agents/web/` | [web-app.md](docs/product-specs/web-app.md), [FRONTEND.md](docs/FRONTEND.md) |
| Accounts and reference data | Users, roles, scrypt passwords, lockout; versioned inventory and labor uploads that replace the CSVs without a restart | `services/users.py`, `passwords.py`, `services/reference_admin.py` | [SECURITY.md](docs/SECURITY.md) |
| CLI | `reno`: run the agents on your own photos without the web app | `src/reno_agents/cli/` | [adopting.md](docs/guides/adopting.md) |
| Sample data | Fictional inventory and labor rates | `data/sample/` | `data/sample/README.md` |

## Data flow
Browser or CLI → upload intake (validate, strip metadata, store) → `assess_unit` job → Assessor (room batches + consolidation) → reconciled issues → `plan_unit` job → Planner → code-priced scope lines → the PM's ticks and line edits (`save_scope_draft`, `services/scope_edit.py`) → `submit_scope` (auto-approve at or under the lower of the company limit and the unit's budget, else an asset manager, who may edit it first) → `on_scope_approved` (tasks, schedule, baseline, draft POs) → `sign_po` / `start_work` → tasks, costs, change requests, vendor commissions → `daily_run` job (escalations + summary) → `mark_work_complete` (needs the ready-to-lease date) → `qa_unit` job → QA report → `decide_qa` (pass → ready to lease, fail → rework) → leasing marks it leased (a date, not a stage). Emails go to the outbox in the same transaction; the worker sends them after commit and enqueues the daily run.

Every agent step follows one shape: the service gathers records → builds a text/media message → one model call → validates the answer with Pydantic → reconciles it against the DB → writes through the stage service. Handlers do model calls and media IO before their first write; the worker commits.

## Key boundaries & invariants
- **Agents are tool-free; code reconciles.** Each agent makes one structured-output call with no tools. Unknown ids are dropped, quantities and money are recomputed by code, and nothing is stored as the model gave it. See [tool-free-agents.md](docs/design-docs/tool-free-agents.md).
- **Agents do judgment, code does arithmetic** — no model-produced number is used for money or schedule maths.
- **Only services change a unit's stage**, through `services/units.apply_event` (row lock + audit row); agents and routes never do.
- **Vendor money never rises above plan without the asset manager**: a quote over what the plan has left waits for one who didn't ask for it. The approved budget follows what is committed (`services/commissions.py`).
- **Screen and email agree**: the unit overview takes Late and Over from the daily run's escalation rules; `calc/status.py` has no thresholds of its own.
- **A web request never calls a model**: routes call services for quick database work and enqueue a job for anything else.
- **One visibility rule** (`services/access.py`): every page, list, file and download asks it; a unit the user may not see answers 404.
- **SQLite writes serialise** (`db/base.py`): a transaction takes the write lock when it opens, so a read-check-write guard can't be overtaken. Long-lived sessions (worker, CLI, page reads, login, upload store, migrations) are *lazy*: they take it at the first write or `SELECT … FOR UPDATE`, never across a model call.
- **Cost is bounded per unit**: media per phase, batches per run, live issues and request sizes are capped (design §4–§5).
- **Records beat model output**: QA costs, issue lists and recorded swaps come from records; the QA agent supplies only verdicts and photo judgements, reconciled by id.
- **Only approved, unexpired inventory** is ever picked (`inventory/catalog.py`).
- **Stored media has no location metadata**; the default test run never calls a real model.

## External dependencies
| Service | Purpose | Reference |
|---------|---------|-----------|
| Google Gemini (via `google-adk`) | Default model for all four agents | `pyproject.toml`, [README](README.md#choosing-models) |
| LiteLLM providers (optional `providers` extra) | Any `provider/model` name; pinned `!=1.82.7,!=1.82.8` | [SECURITY.md](docs/SECURITY.md) |
| SQLite / PostgreSQL | Unit records and job queue (SQLite default) | `src/reno_agents/db/` |
| SMTP server (optional) | Email delivery; without one, messages are only logged | `.env.example` |
| Google Cloud Storage (optional `gcs` extra) | Media backend instead of local disk | `src/reno_agents/media/gcs.py` |
| ffmpeg / ffprobe (system binaries) | Video probe, metadata strip, frame extraction | `src/reno_agents/media/video.py` |
| GitHub Actions + gitleaks | CI: lint, types, tests (with ffmpeg), secret scan | `.github/workflows/ci.yml` |
