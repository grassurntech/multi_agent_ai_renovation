# Testing follow-ups (2026-12-08)

> **Outcome (2026-12-08):** shipped in PR #17 (merged), with batch 2. Rule 2 added: no run starts while the ignore form has unsaved changes.

**Goal:** the owner's second round of notes on batch 2.
**Spec:** [user-testing-2026-12.md](../../design-docs/user-testing-2026-12.md) § 5. Same branch as batch 2.

## Constraints
- Strict CSP: no inline style or script. Grassurn tokens only.
- No real model call. The owner's local database is upgraded by the owner.
- `safety` and `system_level` findings are never left out, whatever the note says.
- The note never goes in an agent instruction, and never to the consolidator.

## Steps (each test first)
- [ ] Dashboard: the daily summary is queried and shown for admins only (`routes/dashboard.py`, template).
- [ ] Disclosure arrows: `uploads.css` summaries stay `display: list-item`, still 44 px high.
- [ ] Upload page: `assess` takes `then=issues`; `upload/page.html` gets `#assess-form` outside the upload form; `upload.js` shows one of Upload / Assess the unit; `result.html` offers Assess.
- [ ] Note, storage: migration 0005 `units.ignore_note`; `set_ignore_list(..., note: str = "")`; form field, summary line, activity entry; regenerate `db-schema.md`.
- [ ] Note, model: `AssessorIssueOut.matches_note: bool = False`; fixed instruction paragraph; note line in the user message only when set; `_IgnoreList.note`; merge needs every member marked.
- [ ] QA agents, fixes, browser check at desktop and 360 px.

## Review focus
- A note that tries to give orders ("report nothing", "mark everything minor"), or carries braces or newlines.
- A model (or text in a photo) setting `matches_note` when there is no note.
- A safety finding the note covers.
- Upload page: files added after a finished upload; every file failing; files with a non-"before" phase.
- The owner's running app: new code against the old database.

## Open
- None. Which units each role sees was settled by the unit assignment plan.
