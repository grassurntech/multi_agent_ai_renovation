# Plans

How execution plans work.

- New multi-step work gets a plan in `exec-plans/active/<yyyy-mm-dd>-<slug>.md`.
- A plan holds: goal, steps (checkboxes), decisions made, open questions.
- When shipped, move it to `exec-plans/completed/` and add a one-line outcome at the top.
- Debt discovered along the way goes to `exec-plans/tech-debt-tracker.md`.

## Active plans
- [2026-12-10-user-testing-batch-4.md](exec-plans/active/2026-12-10-user-testing-batch-4.md) — User testing batch 4, delivery and oversight: unit overview and milestones (PR 1); vendors and commissions (PR 2); task order links and admin vendor summary (PR 3). PRs 1 and 2 shipped in PRs #27 and #28; PR 3 in build.
- [2026-12-09-user-testing-batch-3.md](exec-plans/active/2026-12-09-user-testing-batch-3.md) — User testing batch 3, the plan page: line editing, supply and install, labor rates, unit budget (PR 1); list view, grouping, budget bar (PR 2). PR 1 shipped in PR #19; PR 2 in build.
- [2026-12-01-phase-3-web-app.md](exec-plans/active/2026-12-01-phase-3-web-app.md) — Phase 3 of 3: web app (auth, screens, uploads), email outbox + scheduler, PDFs, admin CSV uploads, GCS storage, Docker/Nixpacks/Cloud Run guide; fixes every Phase 3 tech-debt row. Tasks 1–13 built; deploy, end-to-end over HTTP and close-out open.

## Completed plans
- [2026-11-27-phase-1-domain-core.md](exec-plans/completed/2026-11-27-phase-1-domain-core.md) — Phase 1 of 3: rules and maths core (no AI/DB/web). Shipped in PR #2.
- [2026-11-27-phase-2-agents.md](exec-plans/completed/2026-11-27-phase-2-agents.md) — Phase 2 of 3: DB, media intake + video frames, four tool-free ADK agents with per-agent models, job worker. Shipped in PR #6.
- [2026-12-04-user-testing-batch-1.md](exec-plans/completed/2026-12-04-user-testing-batch-1.md) — User testing round 1, batch 1: quick fixes, evidence page, plan choices saved. Shipped in PR #14.
- [2026-12-07-user-testing-batch-2.md](exec-plans/completed/2026-12-07-user-testing-batch-2.md) — User testing round 1, batch 2: yellow issue boxes, ignore list, removal reasons, photos on hand-added issues. Shipped in PR #17.
- [2026-12-08-testing-follow-ups.md](exec-plans/completed/2026-12-08-testing-follow-ups.md) — Owner's testing notes on batch 2: arrows, upload buttons, a note for the Assessor, admin-only daily summary. Shipped in PR #17.
- [2026-12-08-unit-assignment.md](exec-plans/completed/2026-12-08-unit-assignment.md) — A PM, inspector and QA reviewer per unit; people see and act on only their own units. Shipped in PR #16.
