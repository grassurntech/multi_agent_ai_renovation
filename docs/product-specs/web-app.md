# Web app screens

**Status:** In build · **Last updated:** 2026-12-08

The screens are built; deploy and an end-to-end test over HTTP are still open. Roles and the unit
lifecycle are in the [system design](../design-docs/reno-agents-system.md) §2–§3. Which units each
person sees is in [unit assignment](../design-docs/unit-assignment.md); "Who" below is further
limited to the units that are theirs.

## Screens

| Screen | Who | What they do |
|--------|-----|--------------|
| Portfolio dashboard | Unit-working roles | Own units (admins: all): counts by stage, budget, pending decisions (the daily summary's own figures); filter by stage, PM, at risk; for admins also the latest daily summary and a "Needs people" filter |
| Unit page | Unit-working roles | People box (PM, inspector, QA reviewer), media, issues, plan, approvals, roadmap, POs, budget, timeline, audit log, job status; buttons to Issues and the plan |
| New unit | PM, admin | Create a unit; also offered on the dashboard and the upload page |
| Upload | Unit's inspector or PM | Phone first; the room is optional; each file uploads and retries on its own; a file not yet sent can be removed; one button at a time (Upload, then Assess the unit); "Not being renovated" |
| Issue review | Unit's inspector or PM | Edit, add, remove issues; yellow boxes on evidence; "Not being renovated" (rooms, categories, a note) and "Left out"; mark a photo on a hand-added issue; queue the Assessor or Planner |
| Plan | Unit's PM submits; asset manager and admin may view | Tiers side by side, include or drop lines, swap to a fallback, enter estimates, submit; choices are saved as they are made |
| Evidence | Whoever may see the file | One photo, or the video at the cited second, with Back to where they came from |
| Approvals inbox | Asset manager, PM | Decide scopes and change requests; sign draft POs |
| Purchase order | Unit's PM signs; asset manager and admin may view | Sign, record delivery date, download PDF |
| Tracking | Unit's PM edits | Overview (tasks done and blocked, approved, spent, remaining, planned finish), task status, costs, invoices, installed items, item links, start and complete work |
| Change request | Unit's PM | Add scope while in progress |
| QA review | Unit's reviewer decides; reviewer or PM re-runs; asset manager may view | Verdicts with before/after evidence, pass or fail, PDF and evidence zip |
| Leasing | Leasing; also PM, asset manager, admin | Ready-to-lease units and their finished-work photos |
| Admin | Admin | Users and roles, read-only settings, reference uploads with rollback, email outbox, jobs |

## Rules a user will meet

- Model work is queued; the page shows the job's status.
- If a unit changed since the page was loaded (someone else submitted or decided, QA re-ran), the
  action is refused with "reload" and nothing is written. On the plan page this includes choices
  saved from another tab.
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
- A unit someone may not see answers "Not found". Seeing a unit through one role does not let them
  act on it through another.
- An admin assigns the PM and QA reviewer; an admin or the unit's PM assigns the inspector. A unit
  with no PM waits for an admin. Nobody is notified when assigned.
- The daily summary email goes to admins; a unit's alerts go to its PM, or to admins without one.
- Removing an issue needs a reason. Ignored findings stay under "Left out"; safety and system-level
  ones are never left out. Changes to the ignore list apply to the next run, and with JavaScript a run
  can't start while that form has unsaved changes.
- A box can only be drawn with a mouse or finger; a hand-added photo works without one.
