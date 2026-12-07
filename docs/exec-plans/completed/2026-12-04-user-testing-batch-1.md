# User Testing Batch 1: Quick Fixes Implementation Plan

> **Outcome (2026-12-07):** shipped in PR #14 (merged). All nine tasks built test-first; 6238 tests. Review and Rule 2 changed the plan: saving and submitting also check a `choices_seen` fingerprint, `static/plan.js` holds Submit during saves, and a re-sent file fills a missing room (see the [design doc](../../design-docs/user-testing-2026-12.md); the code is authoritative). Open findings are TD-030–TD-032.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the friction and bugs from user testing round 1, batch 1. Room dropdowns start
empty, and the Assessor knows the app's rooms. Users can remove a file before upload, find New
unit, Issues and the plan, and get back from evidence. Tracking gets an overview. Lines with no
price are highlighted, and plan choices are saved as the PM makes them.

**Architecture:** Every change is in the existing FastAPI, Jinja2 and HTMX app; there's no
migration.
- One new route: an evidence page, `GET /units/{unit_id}/media/{media_id}/view`.
- One new service function: `save_scope_draft`. It shares its validation and write code with
  `submit_scope`.
- The existing `POST /units/{unit_id}/plan/_total` saves the draft when the form carries the page's
  `stage_seen` and `lines_seen`. Without them it prices only, as today.

**Tech Stack:** Python 3.11, FastAPI, Jinja2, htmx 2 (vendored), SQLAlchemy, pytest, ruff, mypy, uv.

**Spec:** [docs/design-docs/user-testing-2026-12.md](../../design-docs/user-testing-2026-12.md) § Batch 1 design

## Global Constraints

- CSP stays as it is: no inline `<script>`, no `style=` attributes, no `on*=` handlers. Scripts live in `static/*.js` and styles in `static/*.css`.
- Jinja2 autoescape stays on. Never use `|safe` on user, model or file-derived text.
- Every state change is a POST with a CSRF token. GET never writes.
- Roles are checked in the route and again in the service. Only the unit's PM changes or submits its plan (any PM while the unit has none).
- Unit-scoped ids are always looked up through the unit. Another unit's media id gives a 404.
- CSS uses only the design tokens in `static/app.css`. No external URLs, fonts or CDNs.
- Every input has a label, every control works from the keyboard, contrast is at least 4.5:1, and pages render at 360 px wide with no horizontal scroll.
- Requests never call a model.
- No schema change and no migration. Don't edit `db/migrations/versions/0003_phase3.py`: it holds a frozen copy of the room rule.
- Sample data and tests use fictional names and `example.com` emails only.
- Checks that must pass: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src`, `uv run pytest`.

## Review Focus

1. **An autosave racing a submit.** A draft save posted after the scope was submitted, or after the
   Planner re-ran, gets a 409 "reload" and writes nothing. Its test is in Task 8.
2. **A half-typed or bad estimate** (`12.`, `abc`, `-5`) on an autosave saves nothing. The total
   box shows the error, and the choices saved earlier stay as they were. Its test is in Task 8.
3. **Someone who isn't the unit's PM posts a draft save** (an asset manager, or another PM on a
   unit that has a PM). The answer is 403 and nothing is written. Its test is in Task 8.
4. **The evidence page's `back` and `t` come from the URL.** A `back` value of `//evil.example.com`,
   `https://…` or anything else outside the fixed list falls back to the unit page. A `t` that is
   negative, past 86400 or not a number is refused with 422. Its test is in Task 5.
5. **Clearing a saved procurement estimate.** Blanking the field and autosaving clears it. On
   reload the line is highlighted again, and submit says the estimate is missing. Its test is in
   Task 8.

---

### Task 1: Room dropdowns start empty

**Files:**
- Modify: `src/reno_agents/web/templates/uploads/page.html` (room select)
- Modify: `src/reno_agents/web/templates/issues/page.html` (add-issue room select)
- Modify: `src/reno_agents/web/routes/issues.py` (add-issue handler, about line 215-240)
- Test: `tests/web/test_uploads.py`, `tests/web/test_issues.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: nothing other tasks use.

- [ ] **Step 1: Write the failing tests**

```python
# tests/web/test_uploads.py
def test_room_select_starts_on_an_optional_placeholder(...):  # PM, unit in draft
    html = client.get(f"/upload?unit_id={unit_id}").text
    select = html.split('id="room"', 1)[1].split("</select>", 1)[0]
    assert '<option value="">Choose a room (optional)</option>' in select
    assert " selected" not in select
    assert "Leave the room blank and the assessor works it out." in html

# tests/web/test_issues.py
def test_add_issue_room_has_a_required_placeholder(...):  # PM, unit assessed
    html = client.get(f"/units/{unit_id}/issues").text
    assert '<select id="add-room" name="room" required>' in html
    assert '<select id="add-room" name="room" required><option value="" selected>Choose a room</option>' in html

def test_add_issue_without_a_room_is_422_and_adds_nothing(...):
    resp = post(f"/units/{unit_id}/issues/add", {"room": "", "category": "paint", "description": "Scuffed wall", "severity": "minor"})
    assert resp.status_code == 422
    assert "Choose a room" in resp.text
    # no issue row was added for the unit
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/web/test_uploads.py tests/web/test_issues.py -k "placeholder or without_a_room" -v`
Expected: 3 FAILED.

- [ ] **Step 3: Implement**
  - In the upload select, add a first option `<option value="">Choose a room (optional)</option>`, then the rooms. Under it, the hint reads "Leave the room blank and the assessor works it out. For after photos, pick the room so the work can be marked complete.", and keep the existing JavaScript hint.
  - In the add-issue select, add `required` and a first option `<option value="" selected>Choose a room</option>`.
  - In the add-issue handler, give `room` the form default `""`. A blank room raises `ValueError("Choose a room")`, which the page's existing error handling shows as 422.
  - `static/upload.js` already copies the main select's value into each file's row, so a blank room carries through with no change.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/web/test_uploads.py tests/web/test_issues.py -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/web/templates/uploads/page.html src/reno_agents/web/templates/issues/page.html src/reno_agents/web/routes/issues.py tests/web/test_uploads.py tests/web/test_issues.py
git commit -m "fix: room dropdowns start on a placeholder instead of Kitchen"
```

### Task 2: The Assessor knows the app's rooms

**Files:**
- Modify: `src/reno_agents/media/intake.py` (`normalize_room`, plus a new `ROOM_ALIASES`)
- Modify: `src/reno_agents/agents/assessor.py` (`ASSESSOR_INSTRUCTION`)
- Modify: `src/reno_agents/cli/demo.py` (delete `_ROOM_ALIASES` and its branch in `room_hint`)
- Test: `tests/media/test_intake.py`, `tests/agents/test_assessor_rooms.py` (create)

**Interfaces:**
- Produces: `ROOM_ALIASES: Final[Mapping[str, str]] = {"bath": "Bath 1", "bathroom": "Bath 1", "bedroom": "Bedroom 1"}` in `media/intake.py`, used by `normalize_room`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/media/test_intake.py
@pytest.mark.parametrize(("typed", "room"), [
    ("Bathroom", "Bath 1"), ("bath", "Bath 1"), ("BEDROOM", "Bedroom 1"),
    ("Bath 2", "Bath 2"), ("living room", "Living"), ("Master bedroom", "Other"), ("Hallway", "Other"),
])
def test_normalize_room_maps_common_names(typed: str, room: str) -> None:
    assert normalize_room(typed) == room

# tests/agents/test_assessor_rooms.py
def test_assessor_instruction_lists_every_room() -> None:
    for room in ROOMS:
        assert room in ASSESSOR_INSTRUCTION

def test_assessor_instruction_has_no_adk_placeholders() -> None:
    assert "{" not in ASSESSOR_INSTRUCTION and "}" not in ASSESSOR_INSTRUCTION
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/media/test_intake.py -k common_names tests/agents/test_assessor_rooms.py -v`
Expected: the Bathroom, bath, BEDROOM and lists-every-room cases FAIL.

- [ ] **Step 3: Implement**
  - `normalize_room` checks `ROOM_ALIASES` for each candidate only after the exact-match loop finds nothing.
  - The instruction's room bullet becomes: `"- room: the room tag from the label; if the room is unknown, the closest of: " + ", ".join(ROOMS) + ".\n"`.
  - `demo.room_hint` keeps its `normalize_room` call and loses its own alias branch.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/media tests/agents tests/cli -v`
Expected: all pass, including the existing demo room-hint tests.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/media/intake.py src/reno_agents/agents/assessor.py src/reno_agents/cli/demo.py tests/media/test_intake.py tests/agents/test_assessor_rooms.py
git commit -m "fix: the assessor is given the app's room list; bath and bedroom map to rooms"
```

### Task 3: Find New unit, Issues and the plan; nav that looks like buttons

**Files:**
- Modify: `src/reno_agents/web/templates/dashboard/index.html` (by the `<h1>`)
- Modify: `src/reno_agents/web/templates/uploads/page.html` (unit picker form)
- Modify: `src/reno_agents/web/templates/units/_header.html`, `src/reno_agents/web/templates/units/page.html`
- Modify: `src/reno_agents/web/unit_view.py` or `src/reno_agents/web/routes/units.py` (wherever the unit page context is built), to add `plan_is_mine: bool`
- Modify: `src/reno_agents/web/templates/issues/page.html` (upload button text)
- Modify: `src/reno_agents/web/static/app.css` (add `.jump-nav`), `src/reno_agents/web/static/units.css` (remove `.section-nav` rules)
- Test: `tests/web/test_dashboard.py`, `tests/web/test_uploads.py`, `tests/web/test_unit_page.py`, `tests/web/test_issues.py`

**Interfaces:**
- Produces: a shared CSS class `.jump-nav` (a `<nav>` wrapping a `<ul>` of links that look like small outlined buttons), used again in Task 6.

- [ ] **Step 1: Write the failing tests**

```python
# test_dashboard.py
def test_pm_and_admin_see_new_unit_button(...):   # parametrize "pm", "admin"
    assert 'href="/units/new"' in client.get("/").text
def test_others_do_not_see_new_unit_button(...):  # parametrize "field_inspector", "asset_manager", "qa_reviewer"
    assert 'href="/units/new"' not in client.get("/").text

# test_uploads.py
def test_unit_picker_offers_new_unit_to_a_pm(...):  # units exist
    assert 'href="/units/new"' in client.get("/upload").text

# test_unit_page.py
def test_header_has_plan_and_issues_buttons(...):  # PM of a planned unit
    head = page.split('class="unit-head"', 1)[1].split("</header>", 1)[0]
    assert f'class="btn btn-primary btn-sm" href="/units/{unit_id}/plan"' in head
    assert f'href="/units/{unit_id}/issues"' in head
def test_plan_button_is_secondary_for_an_asset_manager(...):
    assert f'class="btn btn-ghost btn-sm" href="/units/{unit_id}/plan"' in head
def test_draft_unit_has_no_plan_button(...):
    assert f"/units/{unit_id}/plan" not in head
def test_section_links_use_jump_nav(...):
    assert '<nav class="jump-nav"' in page

# test_issues.py
def test_upload_button_says_add_more_images_once_there_is_media(...):
    assert ">Add more images<" in html_with_media
    assert ">Upload images<" in html_without_media
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/web/test_dashboard.py tests/web/test_uploads.py tests/web/test_unit_page.py tests/web/test_issues.py -k "new_unit or plan_and_issues or secondary or no_plan_button or jump_nav or add_more" -v`
Expected: all FAIL.

- [ ] **Step 3: Implement**
  - **Dashboard:** a "New unit" `btn btn-primary btn-sm` beside the `<h1>`, shown when the user has `pm` or `admin` (the `CREATORS` of `routes/new_unit.py`).
  - **Upload unit picker:** the same check, as "Or create a new unit" under the Continue button.
  - **Unit header:**
    - "Open the plan" shows for stages `planned` through `ready_to_lease` and the roles `pm`, `asset_manager` and `admin`. It is `btn-primary` when `plan_is_mine`, meaning the stage is `planned` and the user is the unit's PM (or any PM while the unit has none). Otherwise it is `btn-ghost`.
    - "Issues" shows for `field_inspector` and `pm` at every stage.
  - **Unit page:** `<nav class="section-nav">` becomes `<nav class="jump-nav">`.
  - **`.jump-nav` in `app.css`:** the same layout as the old pills, with a 44 px tap height. Each link has a 1 px `--black` border, a `--white` background, `--black` text and `--radius-pill`. On hover it inverts to the `.btn-ghost` hover colours, and `:focus-visible` gets the app's focus ring.
  - **Issues page:** the upload button text is `"Add more images" if media_count else "Upload images"`.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/web -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/web tests/web
git commit -m "feat: New unit, Issues and Open the plan buttons; section links look like buttons"
```

### Task 4: Remove a file before uploading

**Files:**
- Modify: `src/reno_agents/web/static/upload.js` (`setState`, `addFiles`)
- Modify: `src/reno_agents/web/static/uploads.css` (row layout for the extra button)
- Test: `tests/web/test_static_assets.py`

**Interfaces:** none.

- [ ] **Step 1: Write the failing test** (there's no JavaScript test runner, so this pins the contract the manual check verifies)

```python
def test_upload_script_lets_a_waiting_file_be_removed() -> None:
    js = (STATIC / "upload.js").read_text()
    assert '"Remove"' in js
    assert "items.splice(" in js
```

- [ ] **Step 2: Run it to see it fail**

Run: `uv run pytest tests/web/test_static_assets.py -k removed -v`
Expected: FAIL.

- [ ] **Step 3: Implement**
  - Each row gets a `Remove` button (`btn btn-ghost btn-sm`, `aria-label="Remove " + file.name`).
  - It is visible in the states `ready`, `rejected` and `failed`, and hidden in `waiting`, `sending`, `stored` and `duplicate` (handled in `setState`).
  - Clicking it splices the item out of `items`, removes its row, calls `summarise()`, and moves focus to the file input.

- [ ] **Step 4: Run the test, then check in a browser**

Run: `uv run pytest tests/web/test_static_assets.py -v`. Expected: PASS.

Then start the app (`uv run reno-web` with the sample settings) and open `/upload?unit_id=…` in the built-in browser at 360 px wide:
- Pick 3 files and remove the middle one. The summary counts 2.
- Press Upload. Only 2 files are sent.
- A file that's too large shows Remove. A file that has been stored doesn't.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/web/static/upload.js src/reno_agents/web/static/uploads.css tests/web/test_static_assets.py
git commit -m "feat: remove a file from the upload list before sending"
```

### Task 5: Evidence page with a way back

**Files:**
- Modify: `src/reno_agents/web/routes/media.py` (new route `media_view`)
- Create: `src/reno_agents/web/templates/media/view.html`, `src/reno_agents/web/static/media.css`
- Modify: `src/reno_agents/web/templating.py` (new Jinja global `evidence_url`)
- Modify the links in: `templates/issues/_card.html`, `templates/units/_issues.html`, `templates/units/_media.html`, `templates/qa/page.html` (2 lists), `templates/leasing/index.html`
- Modify: `tests/web/access_rows_dashboard.py` (one new row)
- Test: `tests/web/test_media_routes.py`

**Interfaces:**
- Produces:
  - `evidence_url(unit_id: str, media_id: str, back: str, fragment: str = "") -> str` builds `/units/{unit_id}/media/{media_id}/view?back={back}`, plus `&t={seconds}` when `fragment` is `"#t=<seconds>"`. The result is URL-encoded.
  - The route is `GET /units/{unit_id}/media/{media_id}/view`, with query `back: str = "unit"` (at most 10 characters) and `t: float | None` (0 ≤ t ≤ 86400). Roles are the same as `media_file`, through `media_access` and `_may_see`.
  - `BACK_TARGETS: Final = {"issues": ("/units/{id}/issues", "Back to issues"), "unit": ("/units/{id}", "Back to the unit"), "qa": ("/units/{id}/qa", "Back to QA review"), "leasing": ("/leasing", "Back to leasing")}`. Any other `back` value uses `"unit"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_view_page_shows_the_photo_with_a_back_button(...):  # PM, media of the unit
    html = client.get(f"/units/{u}/media/{m}/view?back=issues").text
    assert f'<img src="/units/{u}/media/{m}"' in html
    assert f'href="/units/{u}/issues">Back to issues</a>' in html
def test_view_page_starts_a_video_at_the_cited_second(...):
    assert f'src="/units/{u}/media/{m}#t=12.5"' in client.get(f"/units/{u}/media/{m}/view?back=unit&t=12.5").text
@pytest.mark.parametrize("back", ["//evil.example.com", "https://evil.example.com", "javascript:alert(1)", "nope"])
def test_unknown_back_falls_back_to_the_unit(back, ...):
    html = client.get(f"/units/{u}/media/{m}/view", params={"back": back}).text
    assert f'href="/units/{u}">Back to the unit</a>' in html and "evil" not in html
@pytest.mark.parametrize("t", ["-1", "86401", "abc"])
def test_bad_timestamp_is_422(t, ...):
    assert client.get(f"/units/{u}/media/{m}/view", params={"t": t}).status_code == 422
def test_another_units_media_is_404(...):
    assert client.get(f"/units/{other}/media/{m}/view").status_code == 404
def test_evidence_links_open_the_view_page(...):  # issues page with evidence
    assert f"/units/{u}/media/{m}/view?back=issues" in client.get(f"/units/{u}/issues").text
```

Matrix row, next to the `media_file` row: `Row("GET", "/units/{unit_id}/media/{media_id}/view", MEDIA_ROLES, ok=frozenset({404}), params=_media)`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/web/test_media_routes.py tests/web/test_access_matrix.py -v`
Expected: the new tests FAIL. The access matrix fails for the unknown route.

- [ ] **Step 3: Implement**
  - **The page:**
    - A heading "Evidence", then the room (or "No room"), the phase and the date.
    - For a photo, `<img>`. For a video, `<video controls preload="metadata">`, whose `src` carries `#t=` when `t` is given.
    - The back button is `btn btn-primary`.
    - An "Open the original file" link goes to the raw URL.
    - The media is at most 100% wide (`media.css`).
  - **Link sources:** `unit_view.EvidenceLink` and `qa_view.MediaLink` keep their `fragment`. Templates pass it to `evidence_url`.
  - **`back` value per page:** issues page → `issues`, unit page → `unit`, QA → `qa`, leasing → `leasing`.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/web -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/web tests/web
git commit -m "feat: evidence opens on an in-app page with a back button"
```

### Task 6: Progress and costs overview with jump links

**Files:**
- Modify: `src/reno_agents/web/routes/tracking.py` (`page_context`, new `tracking_overview`)
- Modify: `src/reno_agents/web/templates/tracking/page.html` (strip and `.jump-nav` under the head; `id`s on the sections)
- Modify: `src/reno_agents/web/static/tracking.css`
- Test: `tests/web/test_tracking.py`

**Interfaces:**
- Consumes: `.jump-nav` from Task 3.
- Produces:
  - A frozen dataclass `TrackingOverview(tasks_done: int, tasks_total: int, blocked: int, approved: Decimal, spent: Decimal, remaining: Decimal, planned_finish: date | None)` in `routes/tracking.py`.
  - `tracking_overview(tasks: Sequence[Task], lines: Sequence[ScopeLine], spent: Mapping[str, Decimal]) -> TrackingOverview`, built from the same line set and per-line spend that `tasks_and_lines` uses. Factor that spend sum into a helper so both call it once.
  - `remaining = approved - spent`, which may be negative. `planned_finish` is the latest `Task.planned_finish`, or `None` when there are no tasks.

- [ ] **Step 1: Write the failing tests**

```python
def test_overview_counts_tasks_and_money(...):  # 3 tasks: done, blocked, not_started; lines 1000.00 + 500.00; costs 300.00
    ov = tracking_overview(tasks, lines, spent)
    assert (ov.tasks_done, ov.tasks_total, ov.blocked) == (1, 3, 1)
    assert (ov.approved, ov.spent, ov.remaining) == (Decimal("1500.00"), Decimal("300.00"), Decimal("1200.00"))
    assert ov.planned_finish == max(t.planned_finish for t in tasks)
def test_overview_with_no_tasks_has_no_finish(...):
    assert tracking_overview([], lines, {}).planned_finish is None
def test_tracking_page_shows_overview_and_jump_links(...):
    html = client.get(f"/units/{u}/tracking").text
    assert "1 of 3 tasks done" in html and "1,200.00" in html
    for anchor in ("#h-tasks", "#h-lines", "#h-invoice"):
        assert f'href="{anchor}"' in html
    assert html.index('class="trk-overview"') < html.index('id="h-tasks"')
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/web/test_tracking.py -k overview -v`
Expected: FAIL (ImportError for `tracking_overview`).

- [ ] **Step 3: Implement**
  - The strip is a `<dl class="trk-overview">` with six items:
    - Tasks ("1 of 3 tasks done")
    - Blocked
    - Approved
    - Spent
    - Remaining, with the `danger` tag when negative
    - Planned finish
  - Money is formatted like the existing `money()`.
  - A `.jump-nav` follows, with links to Tasks, Lines and costs, and Invoice. The Invoice link is shown only when that section renders.
  - The strip wraps to 2 columns at 360 px.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/web/test_tracking.py -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/web/routes/tracking.py src/reno_agents/web/templates/tracking/page.html src/reno_agents/web/static/tracking.css tests/web/test_tracking.py
git commit -m "feat: progress and costs overview with jump links"
```

### Task 7: Highlight included lines that still need a price

**Files:**
- Modify: `src/reno_agents/web/routes/plan.py` (`PlanTotal`, `price_selection`)
- Modify: `src/reno_agents/web/templates/plan/plan.html` (article `id` and classes, estimate input class), `src/reno_agents/web/templates/plan/_total.html`
- Modify: `src/reno_agents/web/static/plan.css`
- Test: `tests/web/test_plan.py`

**Interfaces:**
- Produces: `PlanTotal.missing_lines: tuple[tuple[str, str], ...] = ()`, a tuple of `(line id, _short(line))` for each included procurement line with no estimate, in page order. `missing` stays equal to `len(missing_lines)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_total_links_each_line_missing_a_price(client, planned):
    form = full_form(client, planned, odd_estimate="")
    resp = post_form(client, f"/units/{planned.unit_id}/plan/_total", form)
    assert f'href="#line-{planned.lines["odd"]}"' in resp.text
def test_plan_lines_carry_anchor_and_procurement_class(client, planned):
    html = client.get(f"/units/{planned.unit_id}/plan").text
    assert f'id="line-{planned.lines["odd"]}"' in html
    assert 'class="plan-line is-procurement' in html
    assert 'class="input estimate-input"' in html
def test_plan_css_outlines_an_included_line_with_an_empty_estimate() -> None:
    css = (STATIC / "plan.css").read_text()
    assert '.plan-line.is-procurement:has(input[name="include"]:checked):has(.estimate-input:placeholder-shown)' in css
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/web/test_plan.py -k "missing_a_price or anchor or outlines" -v`
Expected: 3 FAILED.

- [ ] **Step 3: Implement**
  - Each article gets `id="line-{{ line.id }}"`, plus `is-procurement` when `line.procurement_needed`.
  - The estimate input gets the class `estimate-input`.
  - The CSS rule gives a 2 px `--danger` outline and a "Needs a price" label through `::after` with `content`, which is plain CSS and allowed by the CSP.
  - The `_total.html` warning lists each missing line as a link.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/web/test_plan.py -v`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/web/routes/plan.py src/reno_agents/web/templates/plan src/reno_agents/web/static/plan.css tests/web/test_plan.py
git commit -m "feat: highlight included lines that still need a price"
```

### Task 8: Plan choices are saved as the PM makes them

**Files:**
- Modify: `src/reno_agents/services/planning.py` (split `submit_scope`; add `save_scope_draft`)
- Modify: `src/reno_agents/web/routes/plan.py` (`plan_total`)
- Modify: `src/reno_agents/web/templates/plan/plan.html` (a "Saved" note in the total box)
- Modify: `tests/web/access_rows_plan.py` (the `_total` row also sends `stage_seen` and `lines_seen`)
- Test: `tests/services/test_planning.py`, `tests/web/test_plan.py`

**Interfaces:**
- Produces, in `services/planning.py`:
  - `_checked_choices(lines: Mapping[str, ScopeLine], selection: ScopeSelection, approved_items: Mapping[str, InventoryItem], ref: Reference) -> dict[str, LineCost]`. This is the validation now inside `submit_scope`: ids must be proposed lines, swaps must be the primary or a fallback and still approved, and estimates are allowed only on procurement lines. It raises `ValueError` and writes nothing.
  - `_write_choices(lines, selection, costs, approved_items, ref) -> None`. This is the "Everything is valid: write" block: costs, estimates, swaps (rotating primary and fallbacks, and setting the unit-mismatch flag), and `included`. It also handles an included procurement line with no estimate in `selection`: `pm_estimate = None`, `materials = 0`, `total = labor`.
  - `save_scope_draft(s: Session, unit_id: str, selection: ScopeSelection, *, actor_id: str, ref: Reference, today: date) -> None`. It runs the same actor check and `_require_event(unit, Event.SCOPE_SUBMITTED)` as submit, then `_checked_choices`, then `_write_choices`. It doesn't need a non-empty scope or every estimate, writes no approval and no stage event, and builds no roadmap.
  - `submit_scope` keeps its signature and behaviour, and uses the two helpers.
- Route contract, `POST /units/{unit_id}/plan/_total`:
  - Without `stage_seen` or `lines_seen`: price only, as today.
  - With both, the route checks in this order:
    1. `require_unit_pm` fails → 403.
    2. The stage or the digest differs → `error_response(request, 409, STALE_MESSAGE)`.
    3. The form doesn't parse or doesn't validate → 200 total fragment carrying the error, nothing saved.
    4. Otherwise → `save_scope_draft`, then the total fragment with `saved=True` ("Choices saved").

- [ ] **Step 1: Write the failing tests**

```python
# tests/services/test_planning.py
def test_draft_saves_include_swap_and_estimate_without_submitting(...):  # planned unit from plan_support
    save_scope_draft(s, unit_id, ScopeSelection(frozenset({paint, odd}), {paint: "PNT-003"}, {odd: Decimal("250.50")}), actor_id=pm.id, ref=ref, today=TODAY)
    assert unit.stage == "planned" and no Approval rows for the unit
    assert lines[paint].primary_sku == "PNT-003" and "PNT-002" in lines[paint].fallback_skus
    assert lines[odd].pm_estimate == Decimal("250.50") and not lines[trim].included
def test_draft_with_an_invalid_swap_writes_nothing(...):        # swap to a SKU outside the options -> ValueError; lines unchanged
def test_draft_by_another_pm_is_refused(...):                   # PermissionError; lines unchanged
def test_draft_after_submit_is_refused(...):                    # stage approved -> the same error submit gives; lines unchanged
def test_blank_estimate_clears_a_saved_one(...):                # save 250.50, then save with no estimate -> pm_estimate None, materials 0
def test_submit_scope_behaviour_is_unchanged(...):              # the existing submit tests stay green; no new code here

# tests/web/test_plan.py
def test_choices_survive_leaving_the_page(client, planned):
    form = {**full_form(client, planned, odd_estimate="250.50"), "include": [planned.lines["paint"], planned.lines["odd"]]}
    assert post_form(client, f"/units/{planned.unit_id}/plan/_total", form).status_code == 200
    html = client.get(f"/units/{planned.unit_id}").text  # leave the page...
    html = client.get(f"/units/{planned.unit_id}/plan").text  # ...and come back
    assert f'id="inc-{planned.lines["trim"]}" name="include" value="{planned.lines["trim"]}">' in html  # not checked
    assert 'value="250.50"' in html
def test_stale_draft_is_409_and_writes_nothing(...):            # submit first, then post the old form -> 409; lines as submitted
def test_bad_estimate_on_draft_saves_nothing(...):              # parametrize "12.", "abc", "-5": error in fragment; earlier draft intact
def test_draft_by_asset_manager_is_403(...):                    # with seen fields
def test_cleared_estimate_is_highlighted_and_blocks_submit(...):
    # save 500 -> save "" -> page shows an empty estimate and the "Needs a price" link -> submit gives 422 "Add a materials estimate"
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/services/test_planning.py tests/web/test_plan.py -k "draft or survive or cleared" -v`
Expected: FAIL (ImportError for `save_scope_draft`).

- [ ] **Step 3: Refactor `submit_scope` into `_checked_choices` and `_write_choices`, with no change in behaviour**

Run: `uv run pytest tests/services/test_planning.py tests/web/test_plan.py tests/qa -q`
Expected: everything that passed before still passes.

- [ ] **Step 4: Add `save_scope_draft` and the route contract above. The form's existing `hx-trigger="change, input delay:500ms"` stays.**

- [ ] **Step 5: Run the tests to see them pass**

Run: `uv run pytest tests/services tests/web tests/qa -q`
Expected: all pass, including the access matrix with the updated `_total` row.

- [ ] **Step 6: Commit**

```bash
git add src/reno_agents/services/planning.py src/reno_agents/web/routes/plan.py src/reno_agents/web/templates/plan tests/services/test_planning.py tests/web/test_plan.py tests/web/access_rows_plan.py
git commit -m "fix: plan choices are saved as the PM makes them"
```

### Task 9: Whole-branch check

**Files:** none new.

- [ ] **Step 1: Run every check**

Run: `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest`
Expected: all green, and no real model is called.

- [ ] **Step 2: Walk the flow in the built-in browser, at 360 px and on desktop**
  1. A PM creates a unit from the dashboard button.
  2. Upload with the room left blank, removing one file first.
  3. On Issues the button says "Add more images". Open an evidence link, then use Back.
  4. Use the unit header's Issues and Open the plan buttons, and the jump-nav buttons.
  5. On the plan, untick a line and type an estimate. Go to the unit, come back, and the choices are still there. Clear the estimate and the line is outlined. Submit is refused.
  6. Tracking shows the overview and its jump links work.

- [ ] **Step 3: Hand over for CLAUDE.md Rule 2** (both QA agents, in worktrees, against this branch). Don't open a PR before that.

After the PR, Rule 1 docs sync covers:
- `docs/product-specs/web-app.md`: evidence page, autosaved plan, tracking overview
- `docs/QUALITY_SCORE.md`, if the grade changes
- moving this plan to `completed/`
- removing the "deferred fixes" memory, which this batch closes
