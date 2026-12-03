# Quality Score

Current quality grade per area. Re-grade when a PR materially changes an area.

| Area | Grade (A–F) | Last graded | Gaps |
|------|-------------|-------------|------|
| Domain (lifecycle, tiers) | A | 2026-12-03 | — |
| Inventory and reference uploads | B | 2026-12-03 | Strict parsing refuses some legitimate spreadsheet output; look-alike formulas and SKUs (TD-027) |
| Calc (costing, schedule, alerts, QA metrics) | B | 2026-12-03 | — |
| DB and migrations | A | 2026-12-03 | Decimal ordering on SQLite (TD-008); PostgreSQL locking never run |
| Media (intake, video, stores) | B | 2026-12-03 | Video paths untested off CI (TD-010); per-phase cap shared by all rooms (TD-021); GCS cache and swept frames (TD-027) |
| Jobs, worker and delivery | B | 2026-12-03 | Duplicate email possible, config checks (TD-025); a hostile or mistyped mail server (TD-029) |
| Agents and services | B | 2026-12-03 | QA report summary and evidence edges (TD-020); cost at the ceiling (TD-022); highlights (TD-023); stale planning inputs (TD-026) |
| Web app and auth | B | 2026-12-03 | Not tried in a real browser; hardening gaps (TD-024); screen Lows (TD-028) |
| Repo hygiene and CI | A | 2026-12-03 | — |

All areas: 5997 tests pass locally (17 ffmpeg and live tests skipped), including real-thread concurrency tests on SQLite. Rule 2 run on phase 3 up to its screens: no open Critical or High; known gaps pinned as strict xfail in `tests/qa/`. PostgreSQL, a real browser, real SMTP, storage and models, and Docker are untested.

Grading: **A** solid, tested, documented · **B** works, minor gaps · **C** works, notable gaps · **D** fragile · **F** broken/missing.
