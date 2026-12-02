# ADK dev UI playground

Each folder here exposes one Reno agent as `root_agent`, so ADK's own dev UI can load it:

```bash
set -a; source .env; set +a      # the model key and any RENO_* settings
uv run adk web adk_apps
```

Then open the address it prints and pick `assessor` or `planner`. Each agent is built from the
same code and settings as the real one (`RENO_ASSESSOR_MODEL`, `RENO_PLANNER_MODEL`), so the
instructions, the safety preamble and the output schema are exactly what production uses.

## This is a playground, not the real path

- **Output here is not reconciled or stored.** In the app and the CLI, code checks every answer
  against the database before anything is saved: evidence must cite real media, rooms come from
  the media's tag, items and prices are picked by code from the approved catalog. None of that
  runs in the dev UI. What you see is the raw model answer.
- **Media ids are whatever you type.** The Assessor expects each photo to follow a label line
  such as `MEDIA id=photo-1 room=Kitchen kind=photo`. Nothing checks those ids here.
- **The Planner needs its context written out.** In the real path, code builds its message from
  the tier rules, the substitution groups, the labor tasks and the unit's issues. Here you paste
  those lines yourself, in the same `GROUP`, `TASK` and `ISSUE` formats.
- **Calls cost money.** The dev UI uses your provider key, like the real agents.

Use it to read the prompts, try a model, or see how an agent reacts to a tricky photo. To assess
and plan a real unit, use the CLI (`uv run reno demo`, then `reno assess` / `reno plan`) or the
web app, which store reconciled results. See
[docs/guides/adopting.md](../docs/guides/adopting.md).
