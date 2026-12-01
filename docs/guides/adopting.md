# Use this for your own company

This guide takes you from a fork to the agents running on your own units: your inventory, your
labor rates, your rules and your choice of models. You don't need to write Python.

The order is the same for everyone: try it offline, add your data, run the CLI on a real unit,
then move to the web app and deploy.

## 1. Fork or clone, and set one key

```bash
git clone https://github.com/<you>/multi_agent_ai_renovation.git   # your fork
cd multi_agent_ai_renovation
uv sync
uv run reno demo --fake        # offline: no key, no cost
```

`reno demo --fake` runs the whole flow (create a unit, add photos, assess, plan) on a throwaway
database under `data/local/demo/`, with a canned model labelled **FAKE MODEL**. It shows what the
agents produce and how code prices it, before you spend anything.

The real agents need **one key**. With the default Gemini models that is `GOOGLE_API_KEY`:

```bash
cp .env.example .env           # then put your key in .env; .env is git-ignored
set -a; source .env; set +a    # nothing loads .env for you
uv run reno demo                               # the real models on sample photos
uv run reno demo --photos path/to/your/photos  # ...or on your own
```

If the key is missing, `reno` says which variable to set and exits with code 2. Settings are all
`RENO_*` environment variables; [`.env.example`](../../.env.example) lists the common ones, and
[`config.py`](../../src/reno_agents/config.py) holds every setting with its default.

In `--photos`, a file's room comes from its folder or file name (`Kitchen/IMG_1.jpg`,
`bath-2.jpg`, `living room.jpg`); anything else is untagged.

## 2. Your inventory and labor rates

The Planner only ever picks from your **approved inventory**, and code prices every line from it.
Out of the box that is the fictional sample in [`data/sample/`](../../data/sample/).

> **Keep real prices out of a public fork.** Your supplier names and unit costs are commercial
> data. Never commit them. Once the web app is running, use its admin upload: it validates the
> file, shows row errors, and stores the active inventory in **your database**, not in git. Until
> then, keep your files outside the repo (or in the git-ignored `data/local/`) and point the
> settings at them:
>
> ```bash
> RENO_INVENTORY_CSV=data/local/inventory.csv
> RENO_LABOR_CSV=data/local/labor_rates.csv
> ```

Check a file with `uv run reno init`: it loads both CSVs and lists every row error, and nothing is
loaded until all of them are fixed. (Once an admin upload is active in the web app, `reno init`
checks that upload, which replaces the CSV named in settings.)

### `inventory.csv`

| Column | What it holds | Example |
|---|---|---|
| `sku` | Your item code, unique in the file | `PNT-002` |
| `category`, `subcategory` | Grouping you choose | `Paint`, `Interior wall` |
| `item_name`, `brand`, `model`, `spec` | Description (shown to people, never to the Planner) | |
| `unit` | How you buy it | `gallon`, `box`, `each` |
| `unit_cost` | Price per `unit`; a symbol must match `currency` | `38.00`, `$1,234.50` |
| `currency` | Three letters, the same as `RENO_CURRENCY` | `USD` |
| `supplier` | Who you buy from | |
| `lead_time_days` | Whole days | `2` |
| `grade` | `good`, `better` or `best` (`RENO_PREFERRED_GRADE` picks among them) | `better` |
| `substitution_group` | Items that can replace each other; the Planner chooses a group, code picks the item | `PAINT-INT-WALL` |
| `coverage_per_unit`, `coverage_unit` | What one `unit` covers | `350`, `sq_ft` |
| `waste_pct` | Extra to buy, in percent | `10` |
| `approved` | `Y` or `N` | `Y` |
| `approved_until` | Last approved day, `YYYY-MM-DD` | `2027-12-31` |

Give every substitution group two or more approved items, so a PM can swap when one runs out.

### `labor_rates.csv`

| Column | What it holds | Example |
|---|---|---|
| `task_code` | Your code, unique in the file | `L-PNT-WALL` |
| `category`, `task_name` | Description; the Planner sees the task name | `Paint`, `Paint interior walls` |
| `unit` | Unit of work; match the item's `coverage_unit` | `sq_ft` |
| `rate` | Price per `unit` of work | `1.25` |
| `currency` | As above | `USD` |
| `typical_hours_per_unit` | Used for durations only | `0.02` |
| `trade` | One of `demo`, `rough_in`, `repairs`, `paint`, `flooring`, `fixtures_appliances`, `hardware`, `clean` (this sets the work order) | `paint` |

### Common row errors

- **A text cell starting with `=`, `+`, `-` or `@`** is refused: spreadsheets run it as a formula.
- **Numbers with commas or units** (`1,000`, `350 sqft`) are refused in number columns. Only
  `unit_cost` and `rate` accept a currency symbol and thousands commas.
- **Dates** must be `YYYY-MM-DD`, with no time.
- **`approved`** must be `Y` or `N`; **`grade`** must be `good`, `better` or `best`.
- **A currency** that differs from `RENO_CURRENCY`, or a symbol that doesn't fit it (`€` in a
  `USD` file).
- **A duplicate `sku` or `task_code`.**
- **An unquoted comma** inside a cell: the row has more values than the header. Quote the cell.
- **A line break** inside a cell.

## 3. Tier rules and thresholds

The Planner puts every line in one of three impact tiers, using
[`config/tier_rules.toml`](../../config/tier_rules.toml). Edit the descriptions and examples to
match your priorities. `[severity_floor]` keeps safety and system-level issues from ever landing
below a tier you name. Point `RENO_TIER_RULES_PATH` at your own copy if you'd rather not edit the
tracked file.

Thresholds are settings:

| Setting | Default | Meaning |
|---|---|---|
| `RENO_APPROVAL_THRESHOLD` | `15000` | A scope total above this waits for an asset manager |
| `RENO_PREFERRED_GRADE` | `better` | Which grade code picks first in a group |
| `RENO_LOW_CONFIDENCE_THRESHOLD` | `0.5` | Issues below this are flagged for a person to check |
| `RENO_CHANGE_REQUEST_PCT` | `10` | Change requests adding more than this share of the approved total go to an asset manager |
| `RENO_OVERSPEND_ALERT_PCT` | `10` | Spending this far over budget raises an alert |
| `RENO_QA_DEVIATION_PCT` | `10` | QA flags a unit when a deviation figure (scope, photos, budget, timeline) is above this |
| `RENO_CURRENCY`, `RENO_TIMEZONE` | `USD`, `UTC` | Your currency and company time zone |
| `RENO_WORKDAYS`, `RENO_HOLIDAYS` | Mon-Fri, none | The working calendar for schedules |

## 4. Choose models

Each agent has its own model: `RENO_ASSESSOR_MODEL`, `RENO_PLANNER_MODEL`,
`RENO_COORDINATOR_MODEL`, `RENO_QA_MODEL`. A plain name is a Gemini model through ADK. A name with
a `/` runs through LiteLLM:

```bash
uv sync --extra providers
RENO_QA_MODEL=openai/<model>            # needs OPENAI_API_KEY
RENO_PLANNER_MODEL=anthropic/<model>    # needs ANTHROPIC_API_KEY
```

**Local models** work the same way, for example with Ollama:

```bash
RENO_PLANNER_MODEL=ollama_chat/<model>
OLLAMA_API_BASE=http://localhost:11434
```

The Assessor and QA read photos, so they need a model that accepts images. Videos reach
non-Gemini models as extracted frames, which needs `ffmpeg` (see `RENO_VIDEO_MODE`). A different
provider for QA than for the other agents keeps its check independent.

To read an agent's exact prompt or try a model by hand, `uv run adk web adk_apps` opens ADK's dev
UI on the Assessor and Planner. It's a playground: answers there are not checked or stored. See
[`adk_apps/README.md`](../../adk_apps/README.md).

## 5. Run the CLI, then the web app, then deploy

**The CLI** runs on your configured database (`data/local/reno.sqlite3` by default):

```bash
uv run reno init                                    # create or migrate the database, check data
uv run reno unit create UNIT-101 --label "Unit 101" --bedrooms 2 --bathrooms 1 --sq-ft 850
uv run reno media add UNIT-101 photos/kitchen/*.jpg --phase before --room Kitchen
uv run reno assess UNIT-101                         # issues, with the photo each one cites
uv run reno plan UNIT-101                           # scope lines by tier, priced by code
uv run reno show UNIT-101 --json                    # stable JSON for scripts
```

Every command takes `--json` and `--debug` after its name. Errors are one line of plain text on
stderr with exit code 1, also with `--json`; `--debug` adds the traceback. A missing model key or
bad usage exits with code 2. `media add` stores a room outside the fixed list as `Other` and says
so.

**The web app** adds people and the rest of the loop: approvals, purchase orders, tracking, QA
and leasing. Create the first admin, then start the app and the worker:

```bash
uv run reno-admin create-admin --email admin@example.com --name "Admin"
uv run reno-web        # http://localhost:8000
uv run reno-worker     # runs agent jobs, emails and the daily summary
```

In production set `RENO_APP_ENV=prod` and a long random `RENO_SECRET_KEY`. Deploy guides for
Docker Compose and Google Cloud Run live in [`docs/deploy/`](../deploy/).

## 6. Stay up to date with upstream

Keep your company's data out of tracked files (sections 2 and 3), and merging upstream stays
painless:

```bash
git remote add upstream https://github.com/grassurntech/multi_agent_ai_renovation.git
git fetch upstream
git merge upstream/main
uv sync
uv run reno init        # applies any new database migrations
```

`reno init` is safe to run any time: it only moves the database forward. Back up a production
database before you merge a release that adds migrations.

Your fork's CI doesn't run upstream's commit-email check, so your contributors can commit with
their own addresses. See [CONTRIBUTING.md](../../CONTRIBUTING.md).
