# User testing round 1 (December 2026): how we act on it

**Date:** 2026-12-04
**Status:** Batch 1 shipped (2026-12-07, PR #14); batch 2 and its follow-ups shipped (2026-12-08, PR #17); batch 3 shipped (2026-12-10, PRs #19 and #20); batch 4 [designed](delivery-and-oversight.md) and shipped (2026-12-11, PRs #27, #28 and #29)
**Last updated:** 2026-12-11

## Why

The first round of user testing covered the whole loop: upload, issue review, scoping,
tracking. It produced 24 items. Some are bugs, some are small usability fixes, and some are new
features. A few of those new features go past what v1 was designed to do. This doc sorts the items
into batches, records the order, and holds each batch's design once it's agreed.

## Batches and order

| # | Batch | Items | Size |
|---|---|---|---|
| 1 | Quick fixes and bugs | Room placeholder; remove a file before upload; "Add more images"; evidence page with a way back; New unit button; a visible "Open the plan"; unit nav that looks like buttons; tracking overview and jump links; highlight lines with no price; plan choices are saved; plus the two fixes held until local testing ended (Assessor room list, a link to Issues from the unit page) | Small: one PR |
| 2 | Issue review | Mark found issues (a yellow box on the photo); ignore list at upload; reasons for removing an issue; add and mark a photo on a hand-added issue | Medium: one PR, one migration |
| 3 | Scoping page | Edit scope lines before submitting; enter a labor rate, S/I (supply and install or install only); list view; sort and group by room and tier; unit budget visual | Medium: two PRs, one migration |
| 4 | Delivery and oversight | Tasks and assignment; task order; commissioning work to vendors; milestones for stakeholders; unit overview (budgeted, commissioned, invoiced, balance, value generated, timelines, leased status, move-in date, severity) | Large: its own design |

Batch 4 reopens v1 non-goals ([system design](reno-agents-system.md) §10). Those non-goals are
contractor scheduling or a contractor portal, and managing leasing. It also needs data the app
doesn't collect, such as rent before and after for "value generated". It gets its own design
session before any build. Its design is [Delivery and oversight](delivery-and-oversight.md).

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

## Batch 2 design: issue review

**Goal:** a reviewer can see at a glance what the Assessor flagged in each photo, keep things
out of scope from being reported, say why an issue was removed, and show where a hand-added issue
is. Who reviews (field inspector or PM), and when (unit assessed or planned), stays as today.

**Why.**
- Testers couldn't tell what in a wide room photo an issue referred to.
- They got issues for tenant belongings and for things not being renovated.
- Removed issues left no reason, so the next person couldn't tell why.
- Hand-added issues had no picture.

**Anti-goals.** Batch 2 fails, even if it technically works, if any of these happen:
- an issue disappears without a trace;
- an ignore setting hides a safety problem;
- the removal note reaches a model prompt. Text that already reaches models (issue
  descriptions, the unit code, and since follow-up 5 the "not being renovated" note) stays as
  `docs/SECURITY.md` accepts it;
- a box is drawn somewhere other than where the model or person put it.

**Approaches considered.**
- **One PR, with the box from the Assessor call it already makes (chosen).**
  - A throwaway test came first, on 7 real unit photos with Claude Opus 5.5: 26 issues, 21 boxes
    on target, 5 roughly right, none wrong, and no shift or scale offset. The owner approved the
    set.
  - Small, distinct defects got tight boxes. Spread-out wear (floors, grout) got area-sized boxes.
  - Tenant belongings and furniture were all left out. Notes are in the git-ignored
    `data/local/spike-boxes/out/REPORT.md`.
- **Two PRs (reasons, ignore list and photos on hand-added issues first; boxes second).**
  Rejected: two QA rounds and two migrations, for a risk the test already retired.
- **A separate "locate it" model call per issue.** Rejected: one extra call per issue. Keep it in
  reserve only if a production model places boxes badly.

### 1. Yellow boxes on evidence

- **Assessor output.** Each evidence item gets an optional `box`: four numbers, or null when the
  model can't place it.
  - Boxes are always optional. An issue with no box shows as today.
  - Pydantic does no range checks in the schema; code does them (same reason as `est_quantity`).
- **The convention follows the model family,** worked out from the model name whatever the
  routing (native or through LiteLLM):
  - **Claude** (the name contains `claude`): pixel `[x1, y1, x2, y2]` (top-left, bottom-right) in
    the image as sent. Each label for a photo or frame says its size: `MEDIA id=… room=… kind=…
    size=<w>x<h>[ t=…s]`. That is the size of the JPEG made by `_model_jpeg` or frame extraction,
    not the original file.
  - **Gemini** (the name contains `gemini`): its native `[ymin, xmin, ymax, xmax]` scaled 0–1000.
  - **Any other model:** no boxes. The instruction asks for null and code drops any box given,
    because their image resizing is unknown and a box could land in the wrong place.
  - Anthropic's guidance is that Claude places boxes poorly when asked for 0–1000. Gemini is
    trained on 0–1000.
- **No conversion is needed for current Claude models.** Photos go out at most 1600 px on the long
  edge. Claude 4.7 and later models (high-resolution tier: 2,576 px, 4,784 visual tokens) see them
  unshrunk, so pixel boxes map 1:1.
  - Older Claude models shrink images further (standard tier: 1,568 px, 1,568 tokens).
  - The reconciler therefore applies Anthropic's published resize rule for the configured model's
    tier before converting, so a model change can't quietly shift every box.
- **Stored as fractions.** Code converts every box to fractions of the image (0–1) and stores them
  on `issue_evidence` (`box_x1`, `box_y1`, `box_x2`, `box_y2`, all nullable), so stored boxes
  don't depend on the model.
- **Reconciliation drops a box** (the evidence stays) when:
  - it isn't four finite numbers;
  - it lies more than 2% outside the image (values just outside are clamped);
  - it is inverted;
  - either side is under 0.5% of the image;
  - it's on a video cited at a second with no cached frame at that time. Gemini's native-video
    mode has no frames, so its video evidence carries no box.
- **Merging keeps boxes.** When the consolidator groups duplicates, each evidence item keeps its
  own box.
- **The Assessor instruction gains three rules:**
  - box the defect itself, not the whole object;
  - give one tight box per evidence item;
  - never report tenant belongings, furniture, clutter, personal items or people.
- **Where boxes show.**
  - **Issue card:** a thumbnail of the first evidence that has a box: the photo's existing 480 px
    thumbnail, or for video the cached frame at the cited second.
  - **Evidence page:** opened from that thumbnail or an evidence link with `ev=<evidence id>`, it
    shows the image full size with that one box. For a video it shows the frame image with the
    box and a "Play from here" link to the video at that second. `ev` is used only when the
    evidence belongs to this unit and this media; otherwise the page shows no box.
  - Only the issue's own box is drawn, not every box on the photo.
- **Drawing.** The box is an SVG layer over the image (viewBox `0 0 1000 1000`, no aspect lock).
  Coordinates are SVG attributes, so no inline style is needed under the CSP. It's drawn yellow
  with a thin dark edge so it shows on white walls.
- **Older issues** have no boxes until the Assessor is re-run. A person can't redraw an Assessor
  box in batch 2.

### 2. Ignore list ("not being renovated")

- **Always ignored:** tenant belongings and furniture, through the Assessor instruction (above).
  There's nothing to set.
- **Per unit.** The unit stores two lists (`units.ignore_categories`, `units.ignore_rooms`).
  - Values come only from the fixed `CATEGORIES` and `ROOMS` lists.
  - It's edited as checkboxes on the upload page and on the issues page. The same people who may
    run the Assessor may change it, in the same stages. POST with CSRF, roles checked in the route
    and the service, and each change logged in activity.
- **Applied in code, never in the prompt.** After reconciliation and merging, a finding whose
  category or room is on the list is stored as removed, with reason `ignore_list` and no human
  actor, so it shows under "Left out" (below) rather than vanishing.
- **Worked out again on every run (decided after review).** At the start of a run, rows removed
  with reason `ignore_list` are deleted like untouched Assessor issues and are not listed to the
  consolidator. Each run then applies the list as it is now. Unticking a category brings those
  findings back on the next run, and the Left out section doesn't pile up across runs or push
  person-removed issues out through the row limit.
- **Safety wins.** A matching finding with severity `safety` or `system_level` stays live and gets
  a tag: "on the ignore list, kept: safety". The tag is stored on the issue
  (`issues.kept_despite_ignore`), set when the run writes it, and survives later edits.
- **Changes apply to the next run.** Changing the list doesn't touch issues already stored.

### 3. Reasons for removing an issue

- **The Remove control becomes a small form inside "Edit or remove":** radio buttons with one
  required choice.
  - Not a real issue (`not_an_issue`)
  - Duplicate (`duplicate`)
  - Not part of the unit: tenant belongings, common area (`not_unit`)
  - Out of scope for this renovation (`out_of_scope`)
  - Already fixed (`already_fixed`)
  - Other (`other`), with a required note of at most 200 characters
- **Stored on the issue:** `issues.removed_reason` and `issues.removed_note`.
  - A remove with no reason, or "Other" with no note, is refused with 422 and the card shows the
    error.
  - The no-JavaScript form works the same way.
- **The next Assessor run sees the reason as a hint.** The consolidator's list of kept issues
  shows the reason code for removed ones. The note is never sent to a model.
  - The code rule that drops a repeat of a removed issue doesn't change: same category, and the
    same photos (or the same room when the removed issue had none), as TD-011 requires. A
    looser match by reason would let look-alike groupings hide unrelated findings.
  - Tenant belongings come back far less often anyway, because the Assessor is now told never to
    report them.
- **"Left out (n)":** a collapsed section under the issue list shows removed issues with their
  reason (and note), who removed them (or "ignore list") and when. It's read-only in batch 2.

### 4. A photo on a hand-added issue

- **Picking a photo.** The Add issue form gets an optional photo picker: radio buttons with
  thumbnails of the unit's "before" photos, newest first, at most 60.
  - Photos only, not videos.
  - "Upload more photos" links to the upload page for this unit.
- **Marking it.** With JavaScript (a static file such as `issue-box.js`; no inline script), the
  chosen photo opens larger and the reviewer drags a box on it. The box is sent as four hidden
  fraction fields.
  - Without JavaScript the photo is attached without a box.
  - The server checks the box with the same rules as the Assessor's, plus 0 ≤ value ≤ 1.
  - The photo must be one of this unit's before photos. `add_issue` already accepts evidence and
    checks it belongs to the unit.
- **Adding later isn't included.** In batch 2, a photo can't be added or changed on an existing
  issue.

### 5. Follow-ups from testing (2026-12-08, owner approved)

**Disclosure arrows.** "Not being renovated", "Left out" and "Edit or remove" show the browser's
arrow. They opened before, but nothing said so.

**Upload page buttons** (with JavaScript):

| Moment | Button shown |
|---|---|
| No files chosen | none |
| Files chosen | Upload |
| Uploading | progress only |
| Finished | Assess the unit |

- "Assess the unit" queues the Assessor and opens the issues page. It shows only in the stages a
  run is allowed in, when the unit has at least one "before" file and nothing is waiting to go up.
  That includes coming back to the page later (builder's call: saving the ignore list reloads the
  page, and the button must not vanish).
- Neither page starts a run while the "Not being renovated" form has unsaved changes: it opens
  the form and says to save first (`ignore-guard.js`). That covers the Retry of a failed
  assessor run; forms that start a run carry `data-assessor-run`.
- Failed files keep their Retry. Without JavaScript the Upload button is always there and the
  result page offers "Assess the unit".

**A note for the Assessor.** "Anything else not being renovated?", at most 500 characters, in the
"Not being renovated" form (`units.ignore_note`, migration 0005).
- The note goes in the Assessor's user message as one cleaned line of data, never in its
  instruction. The consolidator never sees it.
- The Assessor reports everything as it would without the note, and sets `matches_note` on a
  finding the note clearly covers.
- **Code decides what happens,** exactly as for ticked categories and rooms: a marked finding is
  stored under "Left out"; a `safety` or `system_level` one stays live with the "kept" tag.
  `matches_note` is ignored when the unit has no note. A merged finding is left out only if every
  member was marked.
- **Accepted risk:** the note could still sway what the model reports or how severe it calls it.
  The people who may write it may already remove any issue by hand.
- Rejected: telling the model not to report those things at all. A wrong call would leave no trace.

**Daily summary on the dashboard:** admins only. (The email's recipients changed later, with
[unit assignment](unit-assignment.md).)

**Migration (0004):**
- `issue_evidence`: four nullable float box columns;
- `issues`: `removed_reason` and `removed_note`, both nullable (existing removed rows have
  none), `removed_at` (for "Left out"), and `kept_despite_ignore` (default false);
- `units`: `ignore_categories` and `ignore_rooms` (JSON lists, default empty).

Regenerate `docs/generated/db-schema.md`.

**Non-goals for batch 2:**
- redrawing or deleting an Assessor box;
- restoring a removed issue;
- free-text ignore notes (added later as follow-up 5);
- adding a photo to an existing issue;
- video on hand-added issues;
- showing every issue's box on one photo;
- boxes from the QA agent.

**Before shipping:** re-check one real unit through the actual Assessor on the configured model.
The test used Claude in Claude Code, not the app's LiteLLM path.

**Left to the builder:**
- exact copy, layout and CSS within the design tokens;
- the label format's exact spacing;
- the box-drawing script's interaction details;
- test names;
- whether the resize-rule helper lives in `media/` or `agents/`.

## Batch 3 design: the plan page

**Goal:** before a scope is submitted, the PM can shape it into the scope the contractor will
actually do and price it the way the contractor quotes it. They can read it in whatever order
helps, and see at a glance where it stands against the unit's budget. The asset manager can
correct it while deciding.

**Why.** Testers said:
- they could change only a few things on a line;
- there was nowhere to put a labor rate, and no way to price "supply and install";
- the three tier columns were the only view, with no sort or grouping;
- the plan page showed no budget.

Today a PM can only include or leave out a line, swap to a fallback item, and enter a materials
estimate on a procurement-needed line. Labor comes only from the company rates file. A line whose
task has no rate counts **zero** labor.

**Anti-goals.** Batch 3 fails, even if it technically works, if any of these happen:
- a scope is approved without the asset manager when it is over the unit's budget or over the
  company limit;
- a person's edit is lost without a trace (by a Planner re-run or anything else);
- a safety or whole-system line ends up below High;
- a purchase order lists an item that isn't in the approved catalog;
- a price or total is ever taken from a model or from text rather than computed by code.

**Approaches considered.**
- **Two PRs: money first, then views (chosen).**
  - *PR 1, money and data:* editing and adding lines, supply and install, labor rates, the unit
    budget and its approval rule, and keeping hand-edited lines when the Planner is re-run. One
    migration.
  - *PR 2, presentation:* list view, grouping and sorting, and the budget bar. No migration.
  - PR 1 changes approval, purchase orders, tracking and QA input, so it gets its own QA round.
- **One PR for everything.** Rejected: larger and riskier than batch 2, and it mixes money
  logic with UI in one review.
- **List view as the only place to edit, with read-only tier columns.** Rejected: a PM who
  prefers the columns would have to switch views to change anything.

### PR 1. Editing, pricing and the budget

**1. Who edits, and when.**
- **The unit's PM**, while the unit is `planned`, as today.
- **An asset manager** who may decide the unit's pending approval, while the unit is
  `awaiting_am_approval`. They edit, then approve or send back the scope as edited. This
  replaces today's rule that an awaiting scope never changes under the approver: it still
  never changes under them by anyone else.
- Nobody else, and nobody in any other stage. Roles are checked in the route and the service;
  POST with CSRF.
- **Every save is traced.** Each **Save line** writes one activity row listing, for each changed
  field, the old and new value, plus who and when. That includes hand-added lines and the asset
  manager's changes. The panel shows the Planner's first value ("Planner: 120 sq ft") and the
  line's change history from those rows, so nobody's earlier value is lost when someone else
  overwrites it.
- The approval keeps the total it is decided at: every edit by the asset manager recomputes it.

**2. What can change on a line.** One "Edit line" panel, with all fields and an explicit **Save
line** button. Errors show next to their field. With JavaScript it saves in place; without it,
the form posts and the page reloads. The fields:
- **Description**, at most 300 characters (the QA agent's cut-off).
- **Room**, from the fixed room list.
- **Tier**, but never below the tier floor of the line's issue severity
  (`config/tier_rules.toml`). A safety or whole-system line stays High and can still be left out,
  as today.
- **Labor task**, optional, from the company rates file (as change requests already do). It
  sets the trade and hours the schedule uses and fills in the labor rate. A line with no task is
  scheduled as today (a 1-hour repair). A supply-and-install line keeps its task for the schedule.
- **Quantity**, greater than 0, and **its unit**. The existing "unit differs from the item or
  labor rate" flag still applies.
- **How it's supplied:** *Install only* (default, today's model) or *Supply and install*.
- **Install only:**
  - **Item**, from the whole approved catalog active today, not just the line's fallbacks.
    Picking an item outside the line's group moves the line to that item's group and fallbacks,
    the way a procurement-needed line is linked to an item today.
  - Or the line stays "procurement needed" with the PM's materials estimate, as today.
  - **Labor rate**, per unit of the line's quantity. It starts with the company rate for the
    line's task. If there's none, it starts empty and the line keeps the "No labor rate" flag
    until one is entered. A typed rate applies to this line only and is shown as overridden.
    Labor = rate × quantity.
  - **A missing labor rate blocks submit**, the same way a missing price does: the line is
    outlined and listed in the total box. A rate of 0, typed on purpose, counts as entered.
- **Supply and install:** one **price** for materials and labor together, entered by the PM.
  The line has no item, no labor rate and no purchase order. Until a price is entered it counts
  as needing a price (outlined, listed in the total box) and the scope can't be submitted.
- **Included**, as today.

Money is always computed by code (`line_cost`). Prices are at least 0 and fit the database.

**3. Adding and removing lines.**
- **Add line** opens the same panel, empty. The line needs a room and a description. It may be
  linked to one of the unit's open issues, and then that issue's tier floor applies.
- A hand-added line can be deleted. A Planner line can't be deleted, only left out, so what the
  Planner proposed stays on record.
- At most 100 hand-added lines per unit.

**4. Re-running the Planner keeps what people touched.**
- A line is *touched* once anyone changes anything on it: a field, its item, its estimate, or
  including or leaving it out. A hand-added line is always touched.
- A re-run keeps every touched line, and every other line of an issue that has a touched line.
  It re-plans only the issues that have none, such as issues added since the last run.
- A touched line whose issue has since been removed is kept with a flag: "Its issue was
  removed".
- Nothing a person typed goes to the Planner: it still sees only issues.

**5. Where these lines go next.**
- **Purchase orders** are drafted only from install-only lines with a catalog item, as today.
  Supply-and-install lines never appear on one.
- **Tracking** shows a supply-and-install line as one cost, with no installed item to record.
  The line stores its price as materials with 0 labor. Actual costs of either kind count against
  it, and its variance is shown as one figure. There's no new cost kind.
- **QA** lists a supply-and-install line as "supplied and installed by the contractor" instead
  of an item. Descriptions reach the QA agent cleaned, with amounts masked, as today.
- **Change requests** during the work get the same supply-and-install choice and labor-rate
  field.

**6. The unit budget.**
- **Optional, per unit**, entered by the unit's PM on the upload page before the Assessor runs.
  The PM can change it freely until the scope is first submitted. After that, including after
  the asset manager sends the scope back, the PM may lower it but not raise or clear it, so a
  scope turned down for being over budget can't come back approved automatically. An asset
  manager deciding the unit's approval may change it either way. Every change is logged in
  activity. `approvals.budget` is captured at each submission.
- **It can only tighten approval.** A scope is approved automatically only if its total is at
  or under both the budget and the company limit (`approval_threshold`, $15,000 by default).
  Otherwise it waits for the asset manager. If it's over the budget, the approval says "over
  budget by $X" on the plan page and in the approvals inbox.
- A change request goes to the asset manager whenever the unit's live total with it (the latest
  baseline plus this request) would be over the budget, not only when it first crosses it.
  Other pending requests don't count, as in today's change-request rule.
- The Planner doesn't see the budget. It sorts by impact and code computes the prices, so a
  model can't reliably fit a scope to a number.

**Migration (0007):**
- `units.budget`: money, nullable.
- `scope_lines`:
  - `supply_install`: bool, default false;
  - `si_price`: nullable money;
  - `labor_rate`: the rate used, nullable;
  - `labor_rate_overridden`: bool, default false;
  - `source`: `planner` or `manual`;
  - `planner_original`: JSON, the Planner's values of the editable fields;
  - `edited_by` and `edited_at`: nullable, and a set `edited_at` means touched.
- `approvals.budget`: the unit's budget when submitted, nullable, for "over budget by".

Existing lines become `source = planner`, untouched, with no `planner_original` (no "was"
values shown). Regenerate `docs/generated/db-schema.md`.

### PR 2. Views, grouping and the budget bar

**7. Tiers or List.** A switch at the top of the plan.
- **Tiers** is today's three columns.
- **List** is a table, one row per line: included, tier, room, description, quantity, how it's
  supplied, labor rate or price, total, and flags. "Edit line" opens the same panel as in PR 1.
- As built: in the list, or grouped by room, saving a line reloads the page at that line instead
  of saving in place, because the line can move and group totals change.

**8. Group and sort**, in both views.
- **Group by** Tier or Room. A group heading shows its line count and subtotal.
- **Sort within a group** by room, tier, total, or "needs attention": a missing price, a missing
  labor rate or a flag first.
- The view, grouping and sort live in the page address (`view`, `group`, `sort`), so they work
  without JavaScript. The browser remembers the last choice (builder's call: a cookie, so no
  database change).

**9. The budget bar.** At the top of the plan:
- the included total, split into High, Medium and Low;
- marks at the unit's budget and at the company limit;
- red once the total is over either.

With no budget set, it measures against the company limit. It's drawn in SVG with attributes,
so there's no inline style under the CSP. The figures are also written out in text.

```
[Tiers | List]   Group: (Room) Tier   Sort: Needs attention ▾
Budget $12,000  ███████████▓▓▓▓░░░|········|   $9,420 included
── Kitchen · 4 lines · $3,180 ───────────────────────────────
☑ High  Replace dishwasher   1 each     S/I  $780          $780
☑ Med   Patch drywall        12 sq ft   labor $4.50/sq ft  $126 ⚠
```

**Non-goals for batch 3:**
- the Planner fitting a scope to the budget;
- editing the company rates file from the app;
- restoring a deleted hand-added line;
- editing after the scope is approved, other than change requests (unchanged);
- per-trade or per-contractor rate cards;
- anything from batch 4: tasks, vendors, milestones, unit overview.

**Left to the builder:**
- exact copy, layout and CSS within the design tokens;
- the panel's field order;
- test names;
- how the "was" values are shown.
