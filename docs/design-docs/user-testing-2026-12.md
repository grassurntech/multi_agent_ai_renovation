# User testing round 1 (December 2026): how we act on it

**Date:** 2026-12-04
**Status:** Batch 1 shipped (2026-12-07, PR #14); batch 2 and its follow-ups built (2026-12-08), in review; batches 3–4 not yet designed
**Last updated:** 2026-12-08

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
