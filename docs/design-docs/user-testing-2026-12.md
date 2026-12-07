# User testing round 1 (December 2026): how we act on it

**Date:** 2026-12-04
**Status:** Batch 1 shipped (2026-12-07, PR #14); batches 2–4 not yet designed
**Last updated:** 2026-12-07

## Why

The first round of user testing covered the whole loop: upload, issue review, scoping,
tracking. It produced 24 items. Some are bugs, some are small usability fixes, and some are new
features. A few of those new features go past what v1 was designed to do. This doc sorts the items
into batches, records the order, and holds each batch's design once it's agreed.

## Batches and order

| # | Batch | Items | Size |
|---|---|---|---|
| 1 | Quick fixes and bugs | Room placeholder; remove a file before upload; "Add more images"; evidence page with a way back; New unit button; a visible "Open the plan"; unit nav that looks like buttons; tracking overview and jump links; highlight lines with no price; plan choices are saved; plus the two fixes held until local testing ended (Assessor room list, a link to Issues from the unit page) | Small: one PR |
| 2 | Issue review | Mark found issues; ignore list at upload; reasons for removing an issue; add an image to a hand-added issue | Medium |
| 3 | Scoping page | Edit scope lines before submitting; enter a labor rate, S/I; list view; sort and group by room and tier; unit budget visual | Medium |
| 4 | Delivery and oversight | Tasks and assignment; task order; commissioning work to vendors; milestones for stakeholders; unit overview (budgeted, commissioned, invoiced, balance, value generated, timelines, leased status, move-in date, severity) | Large: its own design |

Batch 4 reopens v1 non-goals ([system design](reno-agents-system.md) §10). Those non-goals are
contractor scheduling or a contractor portal, and managing leasing. It also needs data the app
doesn't collect, such as rent before and after for "value generated". It gets its own design
session before any build.

## Batch 1 design

**Goal:** remove friction users hit in testing, with no new concepts and no change to the stage
machine, roles or agent contracts.

**Approaches considered.**
- **One PR of targeted fixes on today's screens (chosen).** Every item fits the existing pages.
- **Redesign the unit and plan pages first.** Rejected because batches 3 and 4 will reshape those
  pages, so a redesign now would be redone.
- **Ship each fix as its own PR.** Rejected because QA (Rule 2) runs per PR, so the cost would be
  many times higher for no gain.

**Decisions.**
- **Room dropdowns start empty.**
  - Upload: "Choose a room (optional)" posts no room, so the Assessor infers it. Before this, every
    upload defaulted to Kitchen.
  - Add issue: "Choose a room" is a required placeholder.
- **Remove before upload.** Each file that hasn't been sent has a Remove button (JavaScript
  version; the plain-form fallback is unchanged).
- **Issues page.** The upload button reads "Add more images" once the unit has media.
- **Evidence page.** Evidence links open an in-app page showing the photo, or the video at the
  cited second. It has a Back button to where the user came from: Issues, the unit, or QA. The
  allowed targets are a fixed list, so this can't become an open redirect.
- **New unit.** PMs and admins get a "New unit" button on the dashboard and in the upload unit
  picker.
- **Unit page header.** Buttons for "Open the plan" (primary while the unit is planned and the
  user is its PM) and "Issues" sit with the existing links.
  - Section jump links become outlined buttons, as a shared `.jump-nav` style.
- **Progress and costs page.**
  - A summary strip at the top shows tasks done of total, blocked tasks, approved, spent,
    remaining, and planned finish.
  - Jump links go to Tasks, Lines and costs, and Invoice.
- **Missing prices.** An included line that needs procurement and has no estimate gets a red
  outline, live (CSS `:has()`, no script). The total box lists each such line as a link.
- **Plan choices persist.** Each change on the plan page saves the PM's include, swap and
  estimate choices on the proposed lines, using the existing columns with no migration.
  - Only the unit's PM can save, and only while the unit is planned.
  - The page carries a fingerprint of the saved choices (`choices_seen`) besides the stage and line
    checks. A save needs it to match. Submit is refused only when it doesn't match **and** the form
    differs from what is stored, so a save whose answer was lost doesn't block the PM. Both lock the
    unit row before reading the lines.
  - Because a page learns the new fingerprint only when a save answers, `static/plan.js` holds
    Submit while one is on its way (at most 15 s). Chosen over loosening the server check.
  - An invalid form saves nothing and shows the error, as today.
  - Re-running the Planner still replaces the lines and the choices made on them.
- **Missing rooms.** After photos sent without a room can be sent again with one; that fills the
  room, so completion isn't stuck. Rooms stay optional.
- **Assessor rooms.** The Assessor's instruction lists the app's rooms. `normalize_room` maps
  "bath" and "bathroom" to Bath 1 and "bedroom" to Bedroom 1 (moved from the demo CLI, so there is
  one rule).

**Non-goals for batch 1:**
- new screens beyond the evidence page;
- schema changes;
- any change to who may do what.

**Left to the builder:**
- exact copy, layout and CSS within the design tokens;
- the summary strip's markup;
- test names.
