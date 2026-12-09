# User Testing Batch 2: Issue Review Implementation Plan

> **Outcome (2026-12-08):** shipped in PR #17 (merged). All ten tasks built test-first. Review and Rule 2 changed the result: a merged issue keeps the wording and box of its most severe finding, and removing an issue updates "Left out" in place. Not done: the check of one real unit through the actual Assessor.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reviewers see a yellow box on each photo around what the Assessor flagged. They can keep
out-of-scope rooms and categories from being reported, must give a reason when removing an
issue, and can attach and mark a photo on a hand-added issue.

**Architecture:**
- **Boxes.** The Assessor's evidence gains an optional `box`, in the coordinate convention of its
  model family. A pure module, `media/boxes.py`, converts and checks boxes. Every box is stored as
  fractions (0–1) on `issue_evidence`.
- **Ignore list and removal reasons.** These are new columns, applied in code: the ignore list in
  `run_assessment`, the reason in `remove_issue`.
- **Web.** The work adds:
  - one new route, `POST /units/{unit_id}/ignore`;
  - a reason form on Remove;
  - a "Left out" section;
  - box thumbnails on issue cards;
  - an `ev=` box on the evidence page;
  - a photo picker with a drag-to-box script on Add issue.
- **Migration.** One migration, `0004`.

**Tech Stack:** Python 3.11, FastAPI, Jinja2, htmx 2 (vendored), SQLAlchemy, Alembic, Pillow, Google ADK and LiteLLM, pytest, ruff, mypy, uv.

**Spec:** [docs/design-docs/user-testing-2026-12.md](../../design-docs/user-testing-2026-12.md) § Batch 2 design

## Global Constraints

- **CSP.** No inline `<script>`, no `style=` attributes, no `on*=` handlers. Box geometry goes in
  SVG attributes (`x`, `y`, `width`, `height`), never in `style`.
- **Templates.** Jinja2 autoescape stays on. Never use `|safe` on user, model or file-derived
  text.
- **Changes.** Every state change is a POST with a CSRF token. Roles are checked in the route and
  again in the service. Unit-scoped ids are looked up through the unit, so another unit's
  id gives 404.
- **Who and when.**
  - Reviewers (`field_inspector`, `pm`) edit, add and remove issues only in `assessed` or
    `planned` (`EDITABLE_STAGES`).
  - The ignore list may be changed by the same roles in `draft` or `assessed` (the stages that
    allow an Assessor run).
- **Prompts.** No `{` or `}` in agent instruction strings (ADK placeholder rule). The removal note
  is never sent to a model. Ignore lists are applied in code and never sent to a model.
- **Box rules** (design §1). Fractions are stored as floats in [0, 1]. A box is dropped (and the
  evidence kept) when:
  - it isn't four finite numbers;
  - after conversion, any edge lies more than 0.02 outside [0, 1] (values within 0.02 are
    clamped);
  - x1 ≥ x2 or y1 ≥ y2;
  - either side is under 0.005.
- **Model families.**
  - The name contains `claude` (case-insensitive): pixel `[x1, y1, x2, y2]`.
  - The name contains `gemini`: `[ymin, xmin, ymax, xmax]` on a 0–1000 scale.
  - Anything else: no boxes.
- **Claude resize tiers.**
  - Standard: max edge 1568, max 1568 visual tokens.
  - High: max edge 2576, max 4784 visual tokens.
  - Claude 4.7 and later are high. Claude 3.x and 4.0–4.6 are standard.
- **Removal reasons:**
  - shown in the form: `not_an_issue`, `duplicate`, `not_unit`, `out_of_scope`,
    `already_fixed`, `other`;
  - set by code only: `ignore_list`.
  - `other` needs a note of 1–200 characters.
- **Migrations** never import app code. Don't edit `0003_phase3.py`.
- **Sample data** uses fictional names and `example.com` emails only.
- **Checks that must pass:** `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run mypy src`, `uv run pytest`.

## Review Focus

1. **A model box in the wrong convention or out of range.** Examples: a Claude box of
   `[-500, 10, 20, 30]`, a box bigger than the image, a Gemini box with ymin > ymax, NaN or
   three numbers. The evidence is stored and the box is null; nothing crashes the run. Its test is
   in Task 5.
2. **Unticking an ignored category, then re-running.** Findings in that category come back live,
   and the earlier `ignore_list` rows are gone, not doubled. Its test is in Task 6.
3. **The evidence page with a forged `ev`.** Another unit's evidence id, evidence on a different
   media, a non-existent id or a 500-character value shows the page with no box (200), never
   another unit's box and never a 500. Its test is in Task 9.
4. **A hand-drawn box posted partially or out of range.** Two of four fields, `1.5`, `nan`, or a
   box with no photo gets 422 and adds no issue. Its test is in Task 7.
5. **Old removal requests with no reason.** A stale tab or the no-JS form posts Remove without
   `reason`. The answer is 422 and the issue stays live. Its test is in Task 8.

---

### Task 1: Box conversion and checks (pure)

**Files:**
- Create: `src/reno_agents/media/boxes.py`
- Test: `tests/media/test_boxes.py`

**Interfaces:**
- Produces:
  - `Box = tuple[float, float, float, float]`: fractions `(x1, y1, x2, y2)`.
  - `BoxFamily = Literal["claude", "gemini"]`
  - `box_family(model: str) -> BoxFamily | None`
  - `claude_tier(model: str) -> Literal["standard", "high"]`
  - `claude_seen_size(width: int, height: int, tier: Literal["standard", "high"]) -> tuple[int, int]`
  - `model_box_to_fractions(raw: Sequence[float] | None, family: BoxFamily | None, sent_size: tuple[int, int] | None, model: str) -> Box | None`
  - `check_fractions(raw: Sequence[float] | None) -> Box | None`: the shared checks for a box
    that is already in fractions.
  - `svg_rect(box: Box) -> dict[str, int]`: keys `x`, `y`, `width`, `height` on the 0–1000
    viewBox, rounded.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("model, family", [
    ("anthropic/claude-opus-5-5", "claude"), ("claude-sonnet-4-6", "claude"),
    ("gemini-pro-latest", "gemini"), ("vertex_ai/gemini-2.5-pro", "gemini"),
    ("gemini/gemini-flash-latest", "gemini"), ("openai/gpt-5", None), ("ollama/llava", None),
])
def test_box_family(model, family): assert box_family(model) == family

@pytest.mark.parametrize("model, tier", [
    ("anthropic/claude-opus-5-5", "high"), ("claude-opus-4-7", "high"), ("claude-fable-5-2", "high"),
    ("claude-opus-4-6", "standard"), ("anthropic/claude-sonnet-4-5", "standard"),
    ("claude-haiku-4-5-20251001", "standard"), ("claude-3-5-sonnet-latest", "standard"),
])
def test_claude_tier(model, tier): assert claude_tier(model) == tier

def test_claude_seen_size_matches_anthropic_examples():
    assert claude_seen_size(1075, 1520, "standard") == (924, 1307)
    assert claude_seen_size(1920, 1080, "standard") == (1456, 819)
    assert claude_seen_size(1600, 1200, "high") == (1600, 1200)   # app's photos: unshrunk

def test_claude_pixels_become_fractions():
    assert model_box_to_fractions([400, 300, 800, 600], "claude", (1600, 1200),
                                  "anthropic/claude-opus-5-5") == (0.25, 0.25, 0.5, 0.5)

def test_claude_standard_tier_uses_the_shrunk_size():
    # 1600x1200 shrinks to 1270x952 on the standard tier; the box is in those pixels
    box = model_box_to_fractions([0, 0, 1270, 952], "claude", (1600, 1200), "claude-opus-4-6")
    assert box == pytest.approx((0.0, 0.0, 1.0, 1.0))

def test_gemini_is_y_first_on_1000():
    assert model_box_to_fractions([250, 100, 500, 400], "gemini", (1600, 1200),
                                  "gemini-pro-latest") == (0.1, 0.25, 0.4, 0.5)

@pytest.mark.parametrize("raw", [None, [1, 2, 3], [0, 0, float("nan"), 5], [800, 300, 400, 600],
                                 [-500, 10, 20, 30], [0, 0, 5000, 5000], [10, 10, 11, 11]])
def test_bad_model_boxes_are_dropped(raw):
    assert model_box_to_fractions(raw, "claude", (1600, 1200), "claude-opus-5-5") is None

def test_unknown_family_or_size_gives_no_box():
    assert model_box_to_fractions([1, 1, 50, 50], None, (1600, 1200), "openai/gpt-5") is None
    assert model_box_to_fractions([1, 1, 50, 50], "claude", None, "claude-opus-5-5") is None

def test_small_overshoot_is_clamped():
    assert check_fractions([-0.01, 0.0, 1.015, 0.5]) == (0.0, 0.0, 1.0, 0.5)

def test_svg_rect():
    assert svg_rect((0.25, 0.1, 0.5, 0.4)) == {"x": 250, "y": 100, "width": 250, "height": 300}
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/media/test_boxes.py -v`
Expected: FAIL (ImportError: no `reno_agents.media.boxes`).

- [ ] **Step 3: Implement `media/boxes.py`**

- `claude_seen_size` is Anthropic's published reference algorithm:
  - an image is returned unchanged if `ceil(w/28)*28 <= max_edge`, `ceil(h/28)*28 <= max_edge`
    and `ceil(w/28)*ceil(h/28) <= max_tokens`;
  - otherwise, binary-search the long edge for the largest aspect-preserving size that fits;
  - round the short edge half to even (Python `round`), at least 1;
  - transpose for portrait images.
- `claude_tier` returns "standard" when the name matches
  `claude-3|claude-(?:[a-z]+-)?4-[0-6](?:\D|$)`, and "high" otherwise.
- `model_box_to_fractions` divides Claude pixels by `claude_seen_size(*sent_size, tier)`. It
  reorders Gemini's values to x-first and divides by 1000. Then it applies `check_fractions`.

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/media/test_boxes.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/reno_agents/media/boxes.py tests/media/test_boxes.py
git commit -m "feat: convert and check issue boxes per model family"
```

### Task 2: Media labels carry the sent image size

**Files:**
- Modify: `src/reno_agents/media/adapter.py` (`MediaRef`, `_label`, `media_parts`)
- Modify: `src/reno_agents/cli/demo.py:38-40` (`_MEDIA_LABEL` regex)
- Modify: `src/reno_agents/agents/qa.py` (the sentence describing the label form)
- Test: `tests/media/test_adapter.py`, `tests/cli/` (whichever test covers the demo label parse)

**Interfaces:**
- Produces:
  - `MediaRef.size: tuple[int, int] | None`: the pixel size of the JPEG actually sent. It is
    `None` for native video, or a frame whose header can't be read.
  - The label is `MEDIA id=<id> room=<room> kind=<kind> size=<w>x<h>[ t=<s>s]`, with `size=`
    left out when unknown.

- [ ] **Step 1: Update the label tests and add one for size.** Change the expected label strings
  in `test_parts_are_labelled_with_media_id`, `test_unknown_room_label`, and both frame tests to
  include `size=<w>x<h>`. Add:

```python
def test_photo_label_gives_the_sent_size(...):  # a 3000x2000 photo, model_image_max_px=1600
    parts, refs = media_parts(...)
    assert parts[0].text.endswith(" size=1600x1067")
    assert refs[0].size == (1600, 1067)

def test_native_video_has_no_size(...):
    assert "size=" not in parts[0].text and refs[0].size is None
```

- [ ] **Step 2: Run the tests and see them fail**

Run: `uv run pytest tests/media/test_adapter.py -v`
Expected: FAIL on the label strings.

- [ ] **Step 3: Implement.**
  - `_model_jpeg` returns `(bytes, (w, h))`.
  - For frames, read the size with `Image.open(...).size` from the stored frame bytes, under
    `DECODE_LOCK`. On error the size is `None`.
  - Extend the demo regex with an optional ` size=(?P<w>\d+)x(?P<h>\d+)` before ` t=`.
  - In `qa.py`, change the label sentence to the new form, with no braces.

- [ ] **Step 4: Run the tests and see them pass**

Run: `uv run pytest tests/media tests/cli tests/agents -v`
Expected: PASS

- [ ] **Step 5: Commit** with the message `feat: media labels give the size of the image sent`.

### Task 3: Migration 0004, models and the removal-reason enum

**Files:**
- Create: `src/reno_agents/db/migrations/versions/0004_issue_review.py`
- Modify: `src/reno_agents/db/models.py` (`Issue`, `IssueEvidence`, `Unit`)
- Modify: `src/reno_agents/domain/enums.py` (add `RemovalReason`)
- Regenerate: `docs/generated/db-schema.md` (`uv run python scripts/gen_db_schema.py`)
- Test: the existing migration tests (find them with `grep -rln "0003" tests`), plus a new
  `test_0004_*` beside them

**Interfaces:**
- Produces:
  - `RemovalReason(StrEnum)` with the seven values in Global Constraints.
    `HUMAN_REASONS: tuple[RemovalReason, ...]` holds the first six, in form order.
  - `Issue.removed_reason: str | None`, `Issue.removed_note: str | None`,
    `Issue.removed_at: datetime | None` (UtcDateTime, used by "Left out"), and
    `Issue.kept_despite_ignore: bool` (default False).
  - `IssueEvidence.box_x1`, `box_y1`, `box_x2`, `box_y2`: `float | None`.
  - `Unit.ignore_categories: list[str]` and `Unit.ignore_rooms: list[str]`. Both are JSON, and
    `server_default='[]'`.

- [ ] **Step 1: Write the failing test.** Upgrade a database to `0004` and check that the
  columns exist with the stated nullability and defaults. Check that an existing removed issue
  reads `removed_reason IS NULL`, and that `downgrade()` to `0003` drops all eight columns.

- [ ] **Step 2: Run it and see it fail**

Run: `uv run pytest tests -k "0004" -v`
Expected: FAIL (no revision 0004).

- [ ] **Step 3: Implement.** Write the migration in the `0003` style: a docstring listing the
  changes, `revision="0004"`, `down_revision="0003"`, and `batch_alter_table` for SQLite. Then add
  the model columns and enum, and regenerate the schema doc.

- [ ] **Step 4: Run it and see it pass**

Run: `uv run pytest tests -k "migration or 0004 or schema" -v`
Expected: PASS

- [ ] **Step 5: Commit** with the message `feat: migration 0004 for issue boxes, removal reasons and ignore lists`.

### Task 4: The Assessor asks for boxes in its model's convention

**Files:**
- Modify: `src/reno_agents/agents/assessor.py`
- Test: `tests/agents/test_assessor_rooms.py`, `tests/agents/test_gemini_schemas.py`

**Interfaces:**
- Consumes: `box_family` (Task 1).
- Produces:
  - `EvidenceOut.box: list[float] | None = None`, with no schema constraints.
  - `assessor_instruction(model: str) -> str` returns `ASSESSOR_INSTRUCTION` plus one box
    paragraph.
  - `build_assessor_agent(model)` uses `assessor_instruction(model)`.
- Instruction changes:
  - `ASSESSOR_INSTRUCTION` gains the "never report tenant belongings, furniture, clutter,
    personal items or people" rule.
  - Each family's paragraph tells the model to box the defect itself, not the whole object, with
    one tight box per evidence item:
    - **Claude:** "box: [x1, y1, x2, y2] in pixels of that image, using the size= in its label;
      null if you cannot place it".
    - **Gemini:** "box: [ymin, xmin, ymax, xmax] scaled 0 to 1000".
    - **Other models:** "box: always null".

- [ ] **Step 1: Write the failing tests**

```python
def test_instruction_by_family():
    assert "pixels" in assessor_instruction("anthropic/claude-opus-5-5")
    assert "0 to 1000" in assessor_instruction("gemini-pro-latest")
    assert "always null" in assessor_instruction("openai/gpt-5")
    for m in ("anthropic/claude-opus-5-5", "gemini-pro-latest", "openai/gpt-5"):
        text = assessor_instruction(m)
        assert "{" not in text and "}" not in text
        assert "furniture" in text and "the defect itself" in text

def test_evidence_box_is_optional():
    assert EvidenceOut(media_id="m1").box is None
```

  Also add `EvidenceOut` with `box` to whatever `test_gemini_schemas.py` already checks.

- [ ] **Step 2: Run the tests and see them fail**

Run: `uv run pytest tests/agents -v`
Expected: FAIL

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run the tests and see them pass**

Run: `uv run pytest tests/agents -v`
Expected: PASS

- [ ] **Step 5: Commit** with the message `feat: the Assessor gives a box per evidence item`.

### Task 5: Boxes flow from the model answer to `issue_evidence`

**Files:**
- Modify: `src/reno_agents/services/assessment.py` (`_assess_batches`, `_Found`, `_reconcile`,
  `_valid_evidence`, `_combine`, `_insert`, `_human_evidence` call sites)
- Test: `tests/services/test_assessment.py`

**Interfaces:**
- Consumes:
  - `MediaRef.size` (Task 2);
  - `model_box_to_fractions` and `box_family` (Task 1);
  - the box columns (Task 3).
- Produces:
  - `_Found.evidence: list[tuple[str, Decimal | None, Box | None]]`. It is deduplicated on
    `(media_id, ts)`, and the first box wins.
  - `_assess_batches` returns
    `list[tuple[int, list[Media], AssessorOutput, dict[tuple[str, Decimal | None], tuple[int, int]]]]`.
    The last element maps `(media_id, ts)` to the sent size. A frame's `ts` key is
    `Decimal(f"{ts:.1f}")`, which matches `_video_ts`'s 0.1 quantising.
  - `_reconcile(answer, batch, batch_no, *, sizes, model)`.
  - `_matches`, `_combine` and `_insert` unpack 3-tuples. `_insert` writes
    `box_x1..box_y2`.

- [ ] **Step 1: Write the failing tests.** Use the file's `model_override` and `FakeLlm`.

```python
def test_claude_box_is_stored_as_fractions(...):   # settings.assessor_model="anthropic/claude-opus-5-5"
    # one 1600x1200 photo; the fake answer cites it with box [400, 300, 800, 600]
    ev = s.scalars(select(IssueEvidence)).one()
    assert (ev.box_x1, ev.box_y1, ev.box_x2, ev.box_y2) == (0.25, 0.25, 0.5, 0.5)

def test_bad_box_keeps_the_evidence(...):          # box [-500, 10, 20, 30]
    ev = s.scalars(select(IssueEvidence)).one()
    assert ev.media_id == photo.id and ev.box_x1 is None

def test_video_box_needs_a_cached_frame(...):       # frames mode; cite t=2.0 (cached) and t=3.3 (not)
    boxes = {ev.ts_s: ev.box_x1 for ev in s.scalars(select(IssueEvidence))}
    assert boxes[Decimal("2.0")] is not None and boxes.get(Decimal("3.3")) is None

def test_merged_findings_keep_each_box(...):        # two batches, consolidator groups b1-1 with b2-1
    assert sum(ev.box_x1 is not None for ev in s.scalars(select(IssueEvidence))) == 2

def test_other_model_family_stores_no_box(...):     # assessor_model="openai/gpt-5"
    assert s.scalars(select(IssueEvidence)).one().box_x1 is None
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/services/test_assessment.py -k "box" -v`
Expected: FAIL

- [ ] **Step 3: Implement.**
  - Build `sizes` from the `refs` that `media_parts` already returns.
  - A frame's size needs no lookup: its ref exists only for a cached frame. So an evidence `ts`
    with no `sizes` key gets no box.

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/services/test_assessment.py tests/qa -v`
Expected: PASS. The existing assessment and QA regression tests still pass with 3-tuple evidence.

- [ ] **Step 5: Commit** with the message `feat: store Assessor boxes on issue evidence`.

### Task 6: Ignore list in the run, and reasons for the consolidator

**Files:**
- Modify: `src/reno_agents/services/assessment.py` (`run_assessment`, `_kept_issues`, `_Kept`,
  `_listing`, `_insert`; new `set_ignore_list`)
- Test: `tests/services/test_assessment.py`

**Interfaces:**
- Consumes: the `Unit.ignore_*` and `Issue` columns, and `RemovalReason` (Task 3).
- Produces:
  - `IGNORE_STAGES = (Stage.DRAFT, Stage.ASSESSED)`.
  - `set_ignore_list(s: Session, unit_id: str, *, actor_id: str, categories: Sequence[str], rooms: Sequence[str]) -> None`:
    - raises `ValueError` for a value outside `CATEGORIES` or `ROOMS`;
    - raises `IssueEditBlocked` outside `IGNORE_STAGES`;
    - stores sorted, de-duplicated lists.
  - `_Found.kept_despite_ignore: bool = False`.
  - `_Kept.reason: str | None`. In `_listing`, a removed kept issue's line ends in
    ` | removed: <reason code>`. The note never appears.
  - `_insert(s, unit_id, found, threshold, *, ignored: Sequence[_Found] = (), now: datetime)`.
    Ignored findings are written with `removed=True`, `removed_reason="ignore_list"`,
    `removed_at=now`, and `edited_by=None`.
- Rules in `run_assessment`, after `_merge`:
  - A finding matches when its category is in `unit.ignore_categories` or its room is in
    `unit.ignore_rooms`.
  - A matching finding with severity `safety` or `system_level` stays in `found` with
    `kept_despite_ignore=True`. Every other match moves to `ignored`.
  - `_kept_issues` excludes rows with `removed_reason == "ignore_list"`. `_delete_replaceable`
    already deletes them (they are `source="assessor"` with `edited_by` null); add a test that
    pins this.
  - Ignored rows are capped to the room left after live findings:
    `MAX_ISSUE_ROWS_PER_UNIT - rows - len(found)`. Rows beyond the cap are logged and not stored.

- [ ] **Step 1: Write the failing tests**

```python
def test_ignored_category_is_stored_as_left_out(...):   # ignore_categories=["appliance"]
    issue = s.scalars(select(Issue)).one()
    assert issue.removed and issue.removed_reason == "ignore_list" and issue.edited_by is None

def test_safety_finding_on_the_ignore_list_stays_live(...):   # electrical, severity safety, ignore_categories=["electrical"]
    issue = s.scalars(select(Issue)).one()
    assert not issue.removed and issue.kept_despite_ignore

def test_unticking_brings_findings_back_on_the_next_run(...):
    # run 1 with ignore_rooms=["Bath 2"] -> 1 left-out row; clear the list; run 2 with the same answer
    rows = list(s.scalars(select(Issue)))
    assert len(rows) == 1 and not rows[0].removed and rows[0].removed_reason is None

def test_ignore_rows_are_not_listed_to_the_consolidator(...):
    assert "ignore_list" not in "\n".join(request_texts(fake))

def test_removal_reason_reaches_the_consolidator_but_not_the_note(...):
    # a person removed k1 with reason other, note "SECRET-NOTE"; re-run with two batches
    texts = "\n".join(request_texts(fake))
    assert "removed: other" in texts and "SECRET-NOTE" not in texts

def test_set_ignore_list_checks_values_and_stage(...):
    with pytest.raises(ValueError): set_ignore_list(s, u, actor_id=a, categories=["boats"], rooms=[])
    # unit in planned -> IssueEditBlocked
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/services/test_assessment.py -k "ignore or reason" -v`
Expected: FAIL

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/services tests/qa -v`
Expected: PASS

- [ ] **Step 5: Commit** with the message `feat: apply the unit's ignore list in code on every run`.

### Task 7: Removal reasons and a boxed photo on hand-added issues (services)

**Files:**
- Modify: `src/reno_agents/services/assessment.py` (`remove_issue`, `add_issue`)
- Modify: every existing caller of `remove_issue`, so each passes
  `reason=RemovalReason.NOT_AN_ISSUE`. Today they are `tests/qa/test_p3fix_caps.py` (lines 363
  and 508), `tests/qa/test_p3rc_aback_limits.py` (257, 287, 314) and
  `tests/qa/test_p3rc_fcore_limits.py` (272, 274). Re-grep for `remove_issue(` first.
- Test: `tests/services/test_assessment.py`

**Interfaces:**
- Consumes: `check_fractions` (Task 1) and `RemovalReason` (Task 3).
- Produces:
  - `remove_issue(s, issue_id, *, actor_id: str, reason: RemovalReason, note: str | None = None, now: datetime) -> None`.
    It raises `ValueError` when:
    - the reason is `ignore_list`;
    - the reason is `other` and the note is blank;
    - the note is longer than 200 characters after `_one_line`.
    It stores `removed_reason`, `removed_note` (only for `other`) and `removed_at`.
  - `add_issue(..., evidence=..., photo_box: Box | None = None) -> Issue`. With `photo_box`,
    `evidence` must be exactly one `before` photo of this unit, or it raises `ValueError`. The box
    is checked with `check_fractions` and stored on that evidence row; a box that fails the check
    raises `ValueError`.

- [ ] **Step 1: Write the failing tests**

```python
def test_remove_needs_a_valid_reason(...):
    with pytest.raises(ValueError): remove_issue(s, i, actor_id=a, reason=RemovalReason.IGNORE_LIST, now=t)
    with pytest.raises(ValueError): remove_issue(s, i, actor_id=a, reason=RemovalReason.OTHER, note="  ", now=t)
    with pytest.raises(ValueError): remove_issue(s, i, actor_id=a, reason=RemovalReason.OTHER, note="x" * 201, now=t)

def test_remove_stores_reason_note_and_time(...):
    remove_issue(s, i, actor_id=a, reason=RemovalReason.OTHER, note="Landlord's", now=t)
    assert (issue.removed_reason, issue.removed_note, issue.removed_at) == ("other", "Landlord's", t)

def test_note_is_dropped_for_other_reasons(...):   # reason duplicate, note "x" -> removed_note is None

def test_add_issue_with_a_boxed_photo(...):
    issue = add_issue(..., evidence=[(photo.id, None)], photo_box=(0.1, 0.2, 0.3, 0.4))
    assert s.scalars(select(IssueEvidence).where(IssueEvidence.issue_id == issue.id)).one().box_x2 == 0.3

@pytest.mark.parametrize("box", [(0.1, 0.2, 1.5, 0.4), (0.3, 0.2, 0.1, 0.4)])
def test_add_issue_refuses_a_bad_box(box): ...      # ValueError, no issue added

def test_box_needs_exactly_one_before_photo(...):  # no evidence, a video, or an after photo -> ValueError
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/services/test_assessment.py -k "remove or add_issue" -v`
Expected: FAIL

- [ ] **Step 3: Implement, and update the existing callers.**

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/services tests/qa -v`
Expected: PASS

- [ ] **Step 5: Commit** with the message `feat: removal reasons and boxed photos on hand-added issues`.

### Task 8: Issues page: Remove with a reason, Left out, ignore list

**Files:**
- Modify: `src/reno_agents/web/routes/issues.py` (`remove`, `_context`, `issues_page`; new
  `ignore` route)
- Modify: `src/reno_agents/web/templates/issues/_card.html` (the remove form),
  `src/reno_agents/web/templates/issues/page.html` (Left out and ignore form)
- Create: `src/reno_agents/web/templates/issues/_ignore_form.html`, shared with the upload page
- Modify: `src/reno_agents/web/routes/uploads.py` (`upload_page` context) and
  `src/reno_agents/web/templates/uploads/page.html` (include the form)
- Modify: `tests/web/access_rows_uploads.py`:
  - the remove row gets `data={"reason": "duplicate"}`;
  - add a row for `POST /units/{unit_id}/ignore` with `FIELD_OR_PM`, `ok={303}`, and params for
    an assessed unit.
- Test: `tests/web/test_issues.py`, `tests/web/test_uploads.py`

**Interfaces:**
- Consumes: `remove_issue`, `set_ignore_list`, `HUMAN_REASONS` and `IGNORE_STAGES` (Tasks 3, 6
  and 7).
- Produces:
  - `POST /units/{unit_id}/issues/{issue_id}/remove` keeps its path. Its form fields become `reason` (required)
    and `note` (`max_length=200`).
    - A missing or unknown reason, or `ignore_list`, gives 422. With HTMX, the 422 re-renders the
      card with the error and the `<details>` open.
    - `hx-confirm` goes. The radio choice is the confirmation.
    - The activity detail gains `reason`.
  - `POST /units/{unit_id}/ignore`:
    - form fields are repeated `category` and repeated `room` values;
    - roles are `REVIEWERS`;
    - it answers 303 to `return_path(request)`, or to the issues page when that is `/`;
    - it logs activity `ignore_list_changed` with the new lists.
  - Context keys:
    - `removal_reasons`: `[(value, label)]` in `HUMAN_REASONS` order, with the labels from the
      design §3;
    - `left_out`: removed issues, newest `removed_at` first, at most 200;
    - `ignore`: `{"categories", "rooms", "editable"}`.
  - **Left out section.** A `<details>` titled "Left out (n)". Each row shows the description,
    room, reason label, note, who removed it (the user's name, or "Ignore list" when
    `edited_by` is null), and `removed_at` through the app's existing date filter.
  - **Kept-for-safety tag.** A card with `kept_despite_ignore` shows the tag "On the ignore list,
    kept: safety".

- [ ] **Step 1: Write the failing tests**

```python
def test_remove_without_a_reason_is_refused(...):   # 422, issue still live (Review Focus 5)
def test_remove_with_reason_shows_in_left_out(...):  # reason duplicate -> page lists it under "Left out (1)" with "Duplicate"
def test_remove_other_needs_a_note(...):             # reason other, no note -> 422; with HTMX the card shows the error
def test_remove_rejects_ignore_list_reason(...):     # 422
def test_left_out_escapes_the_note(...):             # note "<b>x</b>" appears escaped
def test_ignore_form_saves_and_redirects(...):       # category=appliance&room=Bath 2 -> 303; unit lists updated
def test_ignore_form_refuses_unknown_values(...):    # category=boats -> 422, lists unchanged
def test_ignore_form_refused_when_planned(...):      # 409
def test_ignore_form_on_upload_page_only_for_reviewers_in_draft_or_assessed(...)
def test_safety_tag_on_card(...)                     # kept_despite_ignore=True -> tag text present
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/web/test_issues.py tests/web/test_uploads.py -k "remove or left_out or ignore or safety_tag" -v`
Expected: FAIL

- [ ] **Step 3: Implement.** The reason radios sit inside the existing remove form in
  "Edit or remove", each with a `<label>`. The note `<textarea maxlength="200">` sits under
  "Other", always visible.

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/web -v`
Expected: PASS, including `test_access_matrix.py` with the new row.

- [ ] **Step 5: Commit** with the message `feat: removal reasons, Left out and the ignore list on the issues page`.

### Task 9: Yellow boxes on cards and the evidence page; photo picker on Add issue

**Files:**
- Modify: `src/reno_agents/web/routes/issues.py` (`_context`: card thumbnails, photo list;
  `add`: photo and box fields)
- Modify: `src/reno_agents/web/routes/media.py` (`media_view`: `ev` query)
- Create: `src/reno_agents/web/templates/_box.html`, a macro
  `box_layer(rect)` that renders the SVG
- Modify:
  - `src/reno_agents/web/templates/issues/_card.html` (thumbnail);
  - `src/reno_agents/web/templates/issues/page.html` (photo picker);
  - `src/reno_agents/web/templates/media/view.html`.
- Create: `src/reno_agents/web/static/issue-box.js`
- Modify: `src/reno_agents/web/static/media.css` or `uploads.css` (`.boxed`, `.box-layer`,
  `.box-edge`, `.box-mark`, `.photo-pick`)
- Test: `tests/web/test_issues.py`, `tests/web/test_media_routes.py`,
  `tests/web/test_static_assets.py`

**Interfaces:**
- Consumes: `svg_rect` (Task 1), `add_issue(photo_box=...)` (Task 7), and the box columns
  (Task 3).
- Produces:
  - **The card's `thumb`:** `{"src", "href", "rect"}`, or `None`, for the issue's first evidence
    row with a box (by evidence id).
    - `src` is `/units/{u}/media/{m}/thumb` for a photo, or the frames route for the cached frame
      at `ts_s` for a video. There is no thumb if that frame is missing.
    - `href` is `evidence_url(...)` with `ev=<evidence id>` added.
  - **`GET /units/{unit_id}/media/{media_id}/view?ev=<id>`:** `ev` is a query string of at most
    64 characters.
    - The box is used only when the evidence row exists, its `media_id` is this media, its issue's
      `unit_id` is this unit, it has a box, and the user isn't `leasing_only`. Otherwise the page
      renders with no box.
    - For a video with a box, the page shows the frame image with the box, plus a "Play from
      here" link to the video at that second.
  - **Add issue form fields:** `photo_id` (optional) and `box_x1`, `box_y1`, `box_x2`, `box_y2`
    (optional strings).
    - All four box fields or none, or the answer is 422.
    - A box without `photo_id` gives 422. A `photo_id` from another unit gives 404.
    - The route parses each value as a finite float and passes `photo_box`.
  - **Photo picker context:** `photos` lists the unit's `before` photos, newest first, at most
    60, each with a thumbnail URL.
  - **`issue-box.js`:**
    - it runs on the Add issue form only, loaded with `defer`;
    - choosing a photo radio shows that thumbnail larger in a `.boxed` area;
    - a pointer drag draws the box and writes the four hidden fields as fractions to 4 decimal
      places;
    - a "Clear box" button empties them;
    - it is keyboard-reachable (the radios and Clear are native controls);
    - without the script, the photo is attached with no box.
  - The picker ends with an "Upload more photos" link to `/upload?unit_id=<unit id>`.

- [ ] **Step 1: Write the failing tests**

```python
def test_card_shows_a_boxed_thumbnail(...):       # evidence with box (0.25,0.25,0.5,0.5) -> '<rect' with x="250" y="250" width="250" height="250'
def test_card_without_a_box_has_no_thumbnail(...)
def test_evidence_page_draws_the_ev_box(...):      # ?ev=<id> -> one '<svg class="box-layer"'
@pytest.mark.parametrize("ev", ["<other unit's evidence id>", "<evidence on another media>", "nope", "x" * 64])
def test_evidence_page_ignores_a_foreign_ev(ev):   # 200, no '<svg class="box-layer"' (Review Focus 3)
def test_evidence_page_ev_too_long(...):            # "x" * 500 -> 422
def test_video_evidence_shows_the_frame_with_box(...)  # frame src and a "Play from here" link with #t=
def test_add_issue_with_photo_and_box(...):        # 303; evidence row has the box
@pytest.mark.parametrize("fields", [{"box_x1": "0.1", "box_y1": "0.1"},
                                    {"box_x1": "0.1", "box_y1": "0.1", "box_x2": "1.5", "box_y2": "0.4"},
                                    {"box_x1": "nan", "box_y1": "0.1", "box_x2": "0.2", "box_y2": "0.4"}])
def test_add_issue_refuses_bad_box_fields(fields):  # with photo_id -> 422, no issue (Review Focus 4)
def test_add_issue_box_without_photo_is_refused(...)   # 422
def test_add_issue_photo_from_another_unit_is_404(...)
def test_issue_box_js_is_served_and_has_no_inline_use(...)  # in test_static_assets style
```

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/web/test_issues.py tests/web/test_media_routes.py tests/web/test_static_assets.py -k "box or thumbnail or photo or ev" -v`
Expected: FAIL

- [ ] **Step 3: Implement.**
  - The SVG is `viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true"`, with two
    `<rect>`s: a dark edge, then yellow on top.
  - The CSS uses `vector-effect: non-scaling-stroke` so the line keeps its weight at any size.
  - The yellow and dark colours are tokens added to `app.css`.

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/web -v`
Expected: PASS

- [ ] **Step 5: Commit** with the message `feat: yellow issue boxes on cards and the evidence page, and a photo picker on Add issue`.

### Task 10: Full checks and a browser walk

**Files:** none new, unless the walk finds something.

- [ ] **Step 1: Run every check.**
  Run: `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest`
  Expected: all pass.

- [ ] **Step 2: Walk the flow in the browser** on a seeded local unit, at 360 px and at desktop
  width:
  1. tick "Appliances" in Not being renovated;
  2. load evidence rows with boxes (use a test-data script; no model call);
  3. check the thumbnail and the evidence-page box line up on a portrait and a landscape photo;
  4. remove one issue with "Other" and a note, and see it under Left out;
  5. add an issue with a photo and a dragged box, then open its evidence.
  The browser console must show no CSP errors.

- [ ] **Step 3: Hand over the paid check.** Tell the owner that the design's pre-ship check (one
  real unit through the app's Assessor on the configured model) needs their go-ahead, because it
  spends API credits. Don't run it without that go-ahead.
