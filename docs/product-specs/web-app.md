# Web app screens

**Status:** In build · **Last updated:** 2026-12-07

The screens are built; deploy and an end-to-end test over HTTP are still open. Roles and the unit
lifecycle are in the [system design](../design-docs/reno-agents-system.md) §2–§3.

## Screens

| Screen | Who | What they do |
|--------|-----|--------------|
| Portfolio dashboard | Unit-working roles | Counts by stage, budget, pending decisions (the daily summary's own figures); filter by stage, PM, at risk; the latest daily summary for admins only |
| Unit page | Unit-working roles | Media, issues, plan, approvals, roadmap, POs, budget, timeline, audit log, job status; buttons to Issues and the plan |
| New unit | PM, admin | Create a unit; also offered on the dashboard and the upload page |
| Upload | Field inspector, PM | Phone first; the room is optional; each file uploads and retries on its own; a file not yet sent can be removed |
| Issue review | Field inspector, PM | Edit, add, remove issues; queue the Assessor or Planner |
| Plan | Unit's PM submits; asset manager and admin may view | Tiers side by side, include or drop lines, swap to a fallback, enter estimates, submit; choices are saved as they are made |
| Evidence | Whoever may see the file | One photo, or the video at the cited second, with Back to where they came from |
| Approvals inbox | Asset manager, PM | Decide scopes and change requests; sign draft POs |
| Purchase order | Unit's PM signs; asset manager and admin may view | Sign, record delivery date, download PDF |
| Tracking | Unit's PM edits | Overview (tasks done and blocked, approved, spent, remaining, planned finish), task status, costs, invoices, installed items, item links, start and complete work |
| Change request | Unit's PM | Add scope while in progress |
| QA review | QA reviewer decides; reviewer or PM re-runs; asset manager may view | Verdicts with before/after evidence, pass or fail, PDF and evidence zip |
| Leasing | Leasing; also PM, asset manager, admin | Ready-to-lease units and their finished-work photos |
| Admin | Admin | Users and roles, read-only settings, reference uploads with rollback, email outbox, jobs |

## Rules a user will meet

- Model work is queued; the page shows the job's status.
- If a unit changed since the page was loaded (someone else submitted or decided, QA re-ran), the
  action is refused with "reload" and nothing is written. On the plan page this includes choices
  saved from another tab or by another PM.
- Only the unit's PM's plan choices are saved, while the unit is planned. A form that doesn't
  validate saves nothing and says why. Submit waits for a save still on its way. A save that never
  reaches the server is not reported (TD-030).
- An included line that still needs a price is outlined and listed in the total box.
- Sending a file again with a room fills in a missing room; it never replaces one.
- Uploads stop at the per-phase limit and once a unit is Ready to lease.
- Work can't be marked complete while a room with approved scope has no after photo.
- A line whose room has no after media (and there is none without a room) is "not verifiable", so a
  mis-tagged photo means the reviewer asks for evidence again.
- Nobody reviews QA on a unit they acted on as PM. A very small team may have no eligible reviewer.
