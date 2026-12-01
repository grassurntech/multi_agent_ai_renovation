# Architecture

Top-level map of the system. Keep this file short; deep dives belong in `docs/design-docs/`.

## System overview
Four AI agents (Reno Assessor, Planner, Coordinator, QA) run the apartment renovation loop — inspect → scope → coordinate → verify — inside a simple web app that owns each unit's stage. Agents do judgment; a plain, tested domain core does every calculation. Full design: [reno-agents-system.md](docs/design-docs/reno-agents-system.md).

Built so far: **phase 1, the domain core**, and **phase 2, agents, media and persistence** (database, media intake, job worker, the four agents and their services). Phase 3 adds the web app; until then services are called from Python and agent runs go through the worker.

## Components
| Component | Responsibility | Location | Owner doc |
|-----------|----------------|----------|-----------|
| Settings | `RENO_*` environment settings with design defaults and range checks | `src/reno_agents/config.py` | [design §5](docs/design-docs/reno-agents-system.md) |
| Domain | Enums, unit lifecycle state machine, tier rules + severity floor | `src/reno_agents/domain/`, `config/tier_rules.toml` | design §3, §5.2 |
| Inventory | CSV loaders for inventory and labor rates; catalog picks (primary + 2 fallbacks) | `src/reno_agents/inventory/` | design §5.2, §6 |
| Calc | Money, costing and approval rules, working-day schedule, escalations, QA metrics | `src/reno_agents/calc/` | design §3, §5.2–5.4 |
| Reference | Loads inventory, labor rates and tier rules once per process | `src/reno_agents/reference.py` | design §6 |
| DB | SQLAlchemy models, exact `DecimalType`, Alembic migrations, generated schema doc | `src/reno_agents/db/` | [db-schema.md](docs/generated/db-schema.md) |
| Media | Store (path-safe keys), intake (magic-byte typing, limits, metadata stripping, dedupe), video probe/frames, model-ready labelled parts | `src/reno_agents/media/` | design §4 |
| Jobs | DB-backed queue (atomic claim, backoff, stale requeue), named locks, `reno-worker` with `@register` handlers | `src/reno_agents/jobs/` | [RELIABILITY.md](docs/RELIABILITY.md) |
| Agents | Tool-free ADK `LlmAgent` builders and output schemas; runtime (`run_structured`, one retry, model routing) | `src/reno_agents/agents/` | [tool-free-agents.md](docs/design-docs/tool-free-agents.md) |
| Services | Per-agent use cases: units/stage audit, assessment, planning + scope approval, coordination (POs, costs, change requests, hand-off), daily run, QA review | `src/reno_agents/services/` | design §5 |
| Notify | `Notifier` interface; memory and log implementations (SMTP in phase 3) | `src/reno_agents/notify/` | design §5.3 |
| Sample data | Fictional inventory and labor rates | `data/sample/` | `data/sample/README.md` |

## Data flow
Media upload → `ingest_many` (validate, strip metadata, store) → `assess_unit` job → Assessor (room batches + consolidation) → reconciled issues → `plan_unit` job → Planner → code-priced scope lines → `submit_scope` (auto-approve ≤ threshold, else asset manager) → `on_scope_approved` (tasks, schedule, baseline, draft POs) → `sign_po` / `start_work` → tasks, costs, change requests → `daily_run` job (escalations + summary) → `mark_work_complete` → `qa_unit` job → QA report → `decide_qa` (pass → ready to lease, fail → rework).

Every agent step follows one shape: the service gathers records → builds a text/media message → one model call → validates the answer with Pydantic → reconciles it against the DB → writes through the stage service. Handlers do model calls and media IO before their first write; the worker commits.

## Key boundaries & invariants
- **Agents are tool-free; code reconciles.** Each agent makes one structured-output call with no tools. Unknown ids are dropped, quantities and money are recomputed by code, and nothing is stored as the model gave it. See [tool-free-agents.md](docs/design-docs/tool-free-agents.md).
- **Agents do judgment, code does arithmetic** — no model-produced number is used for money or schedule maths.
- **Only services change a unit's stage**, through `services/units.apply_event` (row lock + audit row); agents never do.
- **Records beat model output**: QA costs, issue lists and recorded swaps come from records; the QA agent supplies only verdicts and photo judgements, reconciled by id.
- **Only approved, unexpired inventory** is ever picked (`inventory/catalog.py`).
- **Stored media has no location metadata**; the default test run never calls a real model.

## External dependencies
| Service | Purpose | Reference |
|---------|---------|-----------|
| Google Gemini (via `google-adk`) | Default model for all four agents | `pyproject.toml`, [README](README.md#choosing-models) |
| LiteLLM providers (optional `providers` extra) | Any `provider/model` name; pinned `!=1.82.7,!=1.82.8` | [SECURITY.md](docs/SECURITY.md) |
| SQLite / PostgreSQL | Unit records and job queue (SQLite default) | `src/reno_agents/db/` |
| ffmpeg / ffprobe (system binaries) | Video probe, metadata strip, frame extraction | `src/reno_agents/media/video.py` |
| GitHub Actions + gitleaks | CI: lint, types, tests (with ffmpeg), secret scan | `.github/workflows/ci.yml` |
