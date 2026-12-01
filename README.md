# Multi-Agent AI Renovation

Open-source AI agents that run the apartment renovation loop — **inspect → scope → coordinate → verify** — for real estate teams that renovate units before leasing them.

> **Status: Phase 2 — agents, media and persistence.** On top of the Phase 1 domain core (unit
> lifecycle, costing, approvals, schedule, escalations, QA metrics), the four agents now run as
> background jobs over a database, with safe photo and video intake. There is no web app yet
> (phase 3): services are called from Python, and agent runs go through the job worker.

## Try the agents in 5 minutes

Requires [uv](https://docs.astral.sh/uv/). No key and no web app needed:

```bash
git clone https://github.com/grassurntech/multi_agent_ai_renovation.git
cd multi_agent_ai_renovation
uv sync
uv run reno demo --fake
```

`reno demo` creates a unit, adds five before photos, runs the Assessor and the Planner, and
prints what they found and what code priced, on a throwaway database under `data/local/demo/`.
`--fake` swaps in a canned offline model, so the run is free and clearly labelled (media ids
differ on each run):

```text
$ uv run reno demo --fake
reno demo: FAKE MODEL. Canned answers built from the photo ids: no model was called, nothing was billed, and the issues are not a real inspection.
Throwaway database: data/local/demo/demo.sqlite3

1. Created Unit DEMO-101 (Demo unit 101, 2 bed, 1 bath, 850 sq ft): stage draft
2. Added before photos (synthetic samples):
  Stored 5:
    FILE                                     MEDIA     KIND   ROOM
    data/local/demo/photos/01-kitchen.jpg    52a482fb  photo  Kitchen
    data/local/demo/photos/02-bath-1.jpg     691760a6  photo  Bath 1
    data/local/demo/photos/03-living.jpg     30176dde  photo  Living
    data/local/demo/photos/04-entry.jpg      1e289234  photo  Entry
    data/local/demo/photos/05-bedroom-1.jpg  7a0c0cf7  photo  Bedroom 1
3. Assessor (FAKE MODEL): 5 issue(s)
  #  ROOM       CATEGORY   SEVERITY  QTY        CONF          EVIDENCE  DESCRIPTION
  1  Kitchen    appliance  major     1 each     0.88          52a482fb  Dishwasher door seal is torn and the lower rack is rusted...
  2  Bath 1     fixture    moderate  1 each     0.81          691760a6  Vanity top is chipped and the vanity is water-stained.
  3  Living     paint      moderate  320 sq_ft  0.90          30176dde  Interior walls are scuffed and marked and need a full rep...
  4  Entry      hardware   safety    1 each     0.93          1e289234  Entry lock is loose and the deadbolt does not latch.
  5  Bedroom 1  flooring   moderate  140 sq_ft  0.46 (check)  7a0c0cf7  Vinyl plank flooring is worn through, with lifted seams n...
  (check): confidence is low, so a person should confirm the issue.
4. Planner (FAKE MODEL): 5 line(s)
  HIGH tier
    - Dishwasher door seal is torn and the lower rack is rusted through.
      APPL-DISHWASHER -> APL-002 x1 | L-APPL-INSTALL | 1 each
      materials 529.00 + labor 150.00 = 679.00 USD
    - Entry lock is loose and the deadbolt does not latch.
      HW-ENTRY-LOCK -> HW-002 x1 | L-HW-LOCK | 1 each
      materials 69.00 + labor 85.00 = 154.00 USD
    Tier total: 833.00 USD
  MEDIUM tier
    - Vanity top is chipped and the vanity is water-stained.
      FIX-VANITY -> FIX-002 x1 | L-FIX-VANITY | 1 each
      materials 389.00 + labor 320.00 = 709.00 USD
    - Interior walls are scuffed and marked and need a full repaint.
      PAINT-INT-WALL -> PNT-002 x2 | L-PNT-WALL | 320 sq_ft
      materials 76.00 + labor 400.00 = 476.00 USD
    - Vinyl plank flooring is worn through, with lifted seams near the door.
      FLR-LVP -> FLR-002 x8 | L-FLR-LVP | 140 sq_ft
      materials 464.00 + labor 385.00 = 849.00 USD
    Tier total: 2034.00 USD
  Scope total: 2867.00 USD

Unit DEMO-101 is now planned: a PM would pick lines and submit
the scope for approval in the web app.
Look again: RENO_DATABASE_URL=sqlite:///data/local/demo/demo.sqlite3 uv run reno show DEMO-101
Run the real agents: set GOOGLE_API_KEY, then `uv run reno demo` (add `--photos DIR` for your own photos).
```

The issues are canned, but everything after them is real: the evidence checked against the stored
photos, the rooms taken from the photo tags, the items picked from the sample catalog and every
cost come from the same code the app uses.

**With a real model:** set `GOOGLE_API_KEY` (or [another provider](docs/guides/adopting.md#4-choose-models)),
then `uv run reno demo`, or `uv run reno demo --photos path/to/your/photos`. To work on your own
units, use `reno init`, `reno unit create`, `reno media add`, `reno assess`, `reno plan` and
`reno show` (each takes `--json`). [Use this for your own company](docs/guides/adopting.md)
covers your inventory, labor rates, rules, models and deploy. `uv run adk web adk_apps` opens
ADK's dev UI on the agents' prompts ([a playground](adk_apps/README.md)).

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
