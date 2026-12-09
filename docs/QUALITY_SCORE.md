# Quality Score

Current quality grade per area. Re-grade when a PR materially changes an area.

| Area | Grade (A–F) | Last graded | Gaps |
|------|-------------|-------------|------|
| Domain (lifecycle, tiers) | A | 2026-12-03 | — |
| Inventory and reference uploads | B | 2026-12-03 | Strict parsing refuses some legitimate spreadsheet output; look-alike formulas and SKUs (TD-027) |
| Calc (costing, schedule, alerts, QA metrics) | B | 2026-12-03 | — |
| DB and migrations | A | 2026-12-03 | Decimal ordering on SQLite (TD-008); PostgreSQL locking never run |
| Media (intake, video, stores) | B | 2026-12-08 | Video paths untested off CI (TD-010); per-phase cap shared by all rooms (TD-021); GCS cache and swept frames (TD-027); room re-send races (TD-031); simultaneous no-JS uploads (TD-035) |
| Jobs, worker and delivery | B | 2026-12-03 | Duplicate email possible, config checks (TD-025); a hostile or mistyped mail server (TD-029) |
| Agents and services | B | 2026-12-08 | QA report summary and evidence edges (TD-020); cost at the ceiling (TD-022); highlights (TD-023); stale planning inputs (TD-026); issue boxes and the ignore note never run through the real Assessor (TD-036) |
| Web app and auth | B | 2026-12-08 | Plan choices can be lost silently (TD-030); page scripts mostly untested automatically (TD-032); hardening gaps (TD-024); screen Lows (TD-028, TD-031, TD-033, TD-034, TD-036) |
| Repo hygiene and CI | A | 2026-12-03 | — |

All areas: 6937 tests pass locally (16 skipped, 38 xfail pins) as of 2026-12-08, with the re-check tests added afterwards run with the web tests; two more config tests fail only where a local `.env` exists. Rule 2 has run on phase 3 up to its screens, user-testing batches 1 and 2 with follow-ups, and unit assignment: no known open Critical or High; the last adversarial pass on batch 1 did not finish (TD-032). Screens were walked in one Chromium browser at 360 px and desktop. PostgreSQL, Firefox, Safari, real phones, real SMTP, storage and models, and Docker are untested.

Grading: **A** solid, tested, documented · **B** works, minor gaps · **C** works, notable gaps · **D** fragile · **F** broken/missing.
