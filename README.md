# Multi-Agent AI Renovation

Open-source AI agents that run the apartment renovation loop — **inspect → scope → coordinate → verify** — for real estate teams that renovate units before leasing them.

> **Status: Phase 2 — agents, media and persistence.** On top of the Phase 1 domain core (unit
> lifecycle, costing, approvals, schedule, escalations, QA metrics), the four agents now run as
> background jobs over a database, with safe photo and video intake. There is no web app yet
> (phase 3): services are called from Python, and agent runs go through the job worker.

## What it does

Four agents, built on [Google Agent Development Kit (ADK)](https://google.github.io/adk-docs/) and wrapped in a simple web app:

| Agent | Job |
|-------|-----|
| **Reno Assessor** | Finds problems from photos and videos of a unit, citing the photo or video timestamp for each one |
| **Reno Planner** | Turns those problems into tiered scopes using only approved inventory and labor rates |
| **Reno Coordinator** | Runs the approved renovation: roadmap, budget, timeline, purchase orders, daily summary, escalations |
| **Reno QA** | Independently judges finished work against the plan and the "before" media |

Agents do the judgment; plain, tested code does the arithmetic (costs, totals, schedules). People stay in charge of every approval and stage change. It's built for a portfolio of 100+ units in progress at once, not one unit at a time.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11+.

```bash
git clone https://github.com/grassurntech/multi_agent_ai_renovation.git
cd multi_agent_ai_renovation
uv sync
uv run pytest
```

Fictional sample inventory and labor rates live in [`data/sample/`](data/sample/); tier rules are
in [`config/tier_rules.toml`](config/tier_rules.toml). Settings are read from `RENO_*` environment
variables — see [`.env.example`](.env.example).

## Running the agents

Agents are tool-free: each makes one structured-output model call, and code checks every answer
against the database before anything is stored (unknown ids dropped, money and quantities
recomputed). Agent runs are database-backed jobs processed by a worker:

```bash
set -a; source .env; set +a      # settings and keys come from the environment
uv run alembic upgrade head      # create or migrate the database (SQLite by default)
uv run reno-worker               # process queued jobs; SIGTERM/Ctrl-C stops after the current job
```

Start the worker from the repo root (the default data paths are relative). Job kinds are
`assess_unit`, `plan_unit`, `qa_unit` and `daily_run`. A failed job retries with backoff, and a
job whose worker died is requeued after `RENO_JOB_STALE_AFTER_S`.

### Choosing models

Each agent has its own setting: `RENO_ASSESSOR_MODEL`, `RENO_PLANNER_MODEL`,
`RENO_COORDINATOR_MODEL` and `RENO_QA_MODEL`. Defaults are `gemini-pro-latest` for the Assessor
and QA, and `gemini-flash-latest` for the Planner and Coordinator (they need `GOOGLE_API_KEY`).

A name containing `/` (for example `openai/<model>` or `anthropic/<model>`) runs through LiteLLM.
Install the optional extra and set that provider's key:

```bash
uv sync --extra providers
```

We recommend a **different provider for QA** than for the other agents, so its check of the
finished work is independent.

> **LiteLLM advisory.** `litellm` 1.82.7 and 1.82.8 contained unauthorized code (Google ADK
> advisory, March 2026). The `providers` extra excludes both versions; don't override that pin.

### Video modes

`RENO_VIDEO_MODE` controls how videos reach a model:

| Mode | What the model gets | Cost |
|------|---------------------|------|
| `auto` (default) | Gemini models get a video up to `RENO_NATIVE_VIDEO_MAX_MB` (20 MB) inline; larger videos and other providers get frames | Balanced |
| `native` | The whole video inline, for any model | Most tokens; the provider must accept video |
| `frames` | JPEG frames: one every `RENO_FRAME_INTERVAL_S` seconds plus scene changes, at most `RENO_MAX_FRAMES_PER_VIDEO` | Fewer tokens; motion and audio are lost |

Frame extraction and video intake need `ffmpeg` and `ffprobe` on your `PATH`. Stored photos and
videos have their location and other metadata stripped.

### Tests

`uv run pytest` never calls a real model. The live smoke tests in `tests/live/` call real
providers and cost money; they run only with `RENO_LIVE_TESTS=1` and the matching key:

```bash
RENO_LIVE_TESTS=1 uv run pytest tests/live -v
```

## Planned stack

Python 3.11+ · Google ADK · SQLAlchemy + Alembic (SQLite by default, PostgreSQL optional) · ffmpeg · uv.
Phase 3 adds FastAPI · Jinja2 + HTMX · Nixpacks / Docker.

## Documentation

- [CLAUDE.md](CLAUDE.md) — table of contents for all project docs, plus the contribution rules (QA agents and docs sync)
- [ARCHITECTURE.md](ARCHITECTURE.md) — system map
- [Full system design](docs/design-docs/reno-agents-system.md) — roles, unit lifecycle, the four agents, media, inventory, web app

## License

[Apache-2.0](LICENSE)
