# Web app screens

**Status:** In build · **Last updated:** 2026-12-11

The screens are built; deploy and an end-to-end test over HTTP are still open. Roles and the unit
lifecycle are in the [system design](../design-docs/reno-agents-system.md) §2–§3. Which units each
person sees is in [unit assignment](../design-docs/unit-assignment.md); "Who" below is further
limited to the units that are theirs.

## Screens

| Screen | Who | What they do |
|--------|-----|--------------|
| Portfolio dashboard | Unit-working roles | Own units (admins: all): counts by stage, budget, pending decisions (the daily summary's own figures); filter by stage, PM, at risk; from approval on, each row shows the unit's three statuses; for admins also the latest daily summary and a "Needs people" filter |
| Unit page | Unit-working roles | Overview (unit, timeline and budget status, milestones; the PM sets the ready-to-lease and move-in dates), People box (PM, inspector, QA reviewer), media, issues, plan, approvals, roadmap, POs, budget, timeline, audit log, job status; buttons to Issues and the plan |
| New unit | PM, admin | Create a unit; also offered on the dashboard and the upload page |
| Upload | Unit's inspector or PM | Phone first; the room is optional; each file uploads and retries on its own; a file not yet sent can be removed; one button at a time (Upload, then Assess the unit); "Not being renovated"; the PM may set a unit budget |
| Issue review | Unit's inspector or PM | Edit, add, remove issues; yellow boxes on evidence; "Not being renovated" (rooms, categories, a note) and "Left out"; mark a photo on a hand-added issue; queue the Assessor or Planner |
| Plan | Unit's PM edits and submits; asset manager edits a scope waiting for them; admin may view | Tier columns or a list, grouped and sorted; a budget bar; include or drop lines; edit any field of a line; add lines and delete hand-added ones; set the unit budget; submit |
| Evidence | Whoever may see the file | One photo, or the video at the cited second, with Back to where they came from. An issue's link draws that issue's yellow box; a gallery photo draws every issue's. Removed issues' boxes are never drawn, and leasing never sees any |
| Approvals inbox | Asset manager, PM | Decide scopes, change requests and vendor quotes over plan (each says what approving does to the budget); sign draft POs |
| Purchase order | Unit's PM signs; asset manager and admin may view | Sign, record delivery date, download PDF |
| Tracking | Unit's PM edits | Overview (tasks done and blocked, approved, spent, remaining, planned finish), task status, costs, invoices, installed items, item links, start and complete work; each task's vendor, giving ticked tasks to a vendor at a quote, changing or withdrawing it, vendor invoices, and what each task must wait for ("must finish first") |
| Vendors | PM, admin | The company vendor list: add and edit (PM, admin), deactivate (admin); admins also get a summary across units and a page per vendor (open, late and blocked tasks, committed, invoiced, over quote) |
| Change request | Unit's PM | Add scope while in progress, priced either way (below) |
| QA review | Unit's reviewer decides; reviewer or PM re-runs; asset manager may view; admin may read the page only (no PDF or zip) | Verdicts with before/after evidence, pass or fail, PDF and evidence zip |
| Leasing | Leasing; also PM, asset manager, admin | Ready-to-lease units and their finished-work photos, in Ready and Leased tabs; leasing and admins set the move-in date, mark a unit leased and undo it |
| Admin | Admin | Users and roles, read-only settings, reference uploads with rollback, email outbox, jobs |

## Rules a user will meet

- Model work is queued; the page shows the job's status.
- If a unit changed since the page was loaded (someone else submitted or decided, QA re-ran), the
  action is refused with "reload" and nothing is written. On the plan page this includes anything
  saved from another tab, and an asset manager's decision on a scope edited since their page
  showed it.
- The plan reads as three tier columns or as a list, grouped by tier or room and sorted by room,
  priority, total or what needs attention. The choice is in the page address and remembered per
  browser.
- A budget bar shows the included total by tier against the unit budget and the company limit,
  and turns red once it is over either.
- Include ticks are saved as they are made; other changes to a line with its **Save line** button.
  A form that doesn't validate saves nothing and says why. Whatever is sent while a save is on its
  way (Submit, a view change, another save) waits for it, and isn't sent if the save fails. In the
  list, or grouped by room, saving a line reloads the page at that line. Leaving by a link can
  still lose a tick that hasn't saved (TD-030).
- A line is **install only** (we order the item or estimate its materials; labor is rate ×
  quantity, at the company rate unless one is typed) or **supply and install** (one price, no
  purchase order).
- An included line missing a price or a labor rate is outlined, listed in the total box and blocks
  submit. A typed rate of 0 counts. An asset manager's save must leave an included line priced.
- Every saved change to a line is recorded with old and new values. Re-running the Planner keeps
  lines a person edited or added, and the other lines of those issues.
- A line can't sit below the priority its issue's severity requires: a re-plan raises it, and
  submit refuses it.
- The unit budget is optional and only tightens approval: a scope is approved automatically only
  at or under both the budget and the company limit. Once the scope has been submitted the PM can
  only lower it, or set one where there was none; an asset manager deciding it can change it;
  after approval nobody can. A change request goes to the asset manager whenever the unit's
  total with it would be over budget.
- Sending a file again with a room fills in a missing room; it never replaces one.
- Uploads stop at the per-phase limit and once a unit is Ready to lease.
- Work can't be marked complete while a room with approved scope has no after photo, or before
  the PM has set a ready-to-lease date. A line moved to another room needs a photo there and in
  its issue's room.
- Each status reads On track, At risk or Late (Over for budget), or Not started: the timeline
  before work starts, the budget before approval. Late and Over for slip, spend and blocked tasks
  are what the daily run escalates. A missed ready-to-lease or move-in date shows "On screen only,
  no email".
- A new ready-to-lease date can't be in the past, can't be cleared once the work is complete and
  is fixed once the unit is ready to lease. The move-in date can be changed at any stage.
- Leased is a date on a ready unit, not a stage.
- A vendor quote at or under what the plan has left for those tasks is committed at once; over it,
  it waits for an asset manager, and the work can't be marked complete meanwhile. Approving raises
  the approved budget by the overage; cancelling or lowering the quote takes that back out, except
  what was already spent above plan.
- A task is in at most one open commission; a second request for it is refused ("Task already has
  a vendor"). Rework is never in the plan, so paid rework always goes to the asset manager.
- A deactivated vendor keeps its history and gets no new work, so its waiting quote can only be
  sent back. Vendors never sign in.
- The unit's PM can make a task wait for another task of the unit. The unfinished tasks are
  re-planned at once and the baseline stays, so a longer job shows as slip. A link that would make
  tasks wait for each other is refused, naming them; a link to a task of another unit is "Not
  found". At most 10 waits per task and 300 links per unit.
- A task is late when it isn't done and its planned finish has passed; the vendor summary and the
  daily email's vendor line count that only on units still approved or in progress.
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
