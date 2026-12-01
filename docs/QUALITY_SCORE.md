# Quality Score

Current quality grade per area. Re-grade when a PR materially changes an area.

| Area | Grade (A–F) | Last graded | Gaps |
|------|-------------|-------------|------|
| Domain (lifecycle, tiers) | A | 2026-12-01 | — |
| Inventory (CSV loaders, catalog) | B | 2026-11-27 | Strict parsing refuses some legitimate spreadsheet output; invisible-prefix formulas (TD-001) |
| Calc (costing, schedule, alerts, QA metrics) | B | 2026-12-01 | QA-metrics edge cases (TD-003) |
| DB and migrations | A | 2026-12-01 | Decimal ordering on SQLite (TD-008) |
| Media (intake, video, adapter) | B | 2026-12-01 | Video paths untested off CI (TD-010); video stream copy can keep cover-art GPS (TD-018); memory peak, orphans (TD-009) |
| Jobs and worker | B | 2026-12-01 | No heartbeat: slow jobs can run twice (TD-006) |
| Agents and services | B | 2026-12-01 | Units that can't leave `complete` (TD-017); QA single call (TD-015); QA/coordination Lows (TD-014, TD-016, TD-019) |
| Repo hygiene and CI | A | 2026-12-01 | — |

All areas: 1029 tests incl. an end-to-end lifecycle test and QA-agent regression tests (Rule 2 run once for all of phase 2: no Critical/High); known gaps pinned as strict xfail in `tests/qa/`. Live smoke tests exist but haven't been run.

Grading: **A** solid, tested, documented · **B** works, minor gaps · **C** works, notable gaps · **D** fragile · **F** broken/missing.
