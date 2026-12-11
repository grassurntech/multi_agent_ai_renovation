# Design

The web app uses the **Grassurn Tech design system** at its web-app scale. The tokens live in
[`src/reno_agents/web/static/app.css`](../src/reno_agents/web/static/app.css) (`:root`); this
page explains them. Branding is fixed (owner decision): a fork that wants its own brand edits
`app.css` and `templates/base.html`.

## Principles
- **Plain and calm.** Black header and footer, white page, gray-50 cards, no shadow at rest
  (except the unit page's buttons, below).
  Teal marks brand and status, not decoration.
- **Phone first.** Every page renders at 360 px with no horizontal scroll; the nav collapses to a
  menu below 768 px (a CSS checkbox toggle, no JavaScript). Touch targets are at least 44 px.
- **Accessible.** Every input has a `<label>`, every control is reachable by keyboard with a
  visible focus ring, and text contrast is at least 4.5:1.
- **Self-contained.** No external fonts, CDNs or analytics. Montserrat and htmx are vendored with
  their licences. No logo images: the header shows the text "GRASSURN TECH".

## Tokens (color, type, spacing)

| Group | Tokens |
|---|---|
| Brand | `--teal-deep #1C3B3A` (button edges), `--teal-dark #2D5C5A`, `--teal-mid #5B9490`, `--teal-light #7BB5B1`, `--black #0A0A0A`, `--pure-black #000000`, `--white #FFFFFF`, `--off-white #F5F7F7` |
| Neutrals | `--gray-50 #F9FAFB`, `--gray-100 #F3F4F6`, `--gray-200 #E5E7EB`, `--gray-400 #9CA3AF`, `--gray-500 #6B7280`, `--gray-600 #4B5563`, `--gray-700 #374151` |
| Status | `--danger`/`--danger-bg`, `--warn`/`--warn-bg`, `--ok`/`--ok-bg` (text meets 4.5:1 on its tint) |
| Type | Headings Montserrat 300/500/600 with `-0.025em` tracking; body is the system UI stack. H1 32/300, H2 24/300, H3 18/500, body 15 px, small 13 px |
| Shape | `--radius 8px`, `--radius-tag 4px`, `--radius-pill 9999px` |
| Depth, motion | No shadow at rest, `--shadow-md` on hover (unit page buttons are the exception, below); `--motion 0.2s cubic-bezier(0.4, 0, 0.2, 1)`; `prefers-reduced-motion` turns transitions off |
| Layout | Container at most 1280 px, gutters 16 / 24 / 48 px (below 768, below 1024, above) |

**Colour rules.** Never use the old emerald `#10B981` (a test checks). Teal text on white only at
18 px or larger (`#5B9490` on white is 3.5:1); smaller teal text and links use `--teal-dark`.

## Patterns
- **Buttons:** `.btn-primary` (black → `#374151`), `.btn-teal` (`#2D5C5A` → `#5B9490` with black text,
  because white on `#5B9490` is 3.4:1),
  `.btn-ghost` (outline), `.btn-ghost-dark` (on the black header); `.btn-sm`, `.btn-block`.
- **Section jump links:** `.jump-nav`, outlined pill buttons with a 44 px tap height.
- **Raised buttons (unit page, owner decision):** inside `.unit-page`, header actions are teal with a
  solid bottom edge and shadow (the one waiting on the user is black on a teal edge), section links
  (and a job's Retry) are white on a teal edge and squared off; all press flat on click, with a click
  area that reaches 6 px past the button so the slide drops no clicks. Tags and badges stay flat.
- **Needs a price:** an included line without a required estimate gets a `--danger` outline in CSS
  (`:has()`, no script); the total box links to each one, which is the accessible cue.
- **Evidence box:** `--box-mark` yellow over a `--box-edge` dark line, drawn as SVG over the image (`_box.html`), so no inline style is needed.
- **Status severity:** `.status-level` (cards) and `.status-chip` (tables) with
  `.status-on-track`, `.status-at-risk` or `.status-late`: always the word, colour on top.
- **Card:** `.card`, gray-50 with 24 px padding; `.card-link` adds the hover lift.
- **Forms:** `.field` wraps a `<label>` and `.input` (1 px `#E5E7EB`, focus ring
  `0 0 0 3px rgba(10,10,10,.08)`); `.field-error` for a field's message.
- **Tables:** `.data-table` inside `.table-wrap` (scrolls sideways on its own, never the page);
  `.num` cells right-align with tabular figures. The plan's list adds group heading rows, and puts
  each row's edit panel in a row beneath it, no wider than the screen.
- **View controls** (plan): radios and a select in a plain GET form with an **Apply** button, so
  they work without JavaScript.
- **Budget bar** (plan, `_budget_bar.html`): SVG with all geometry in attributes (the CSP allows no
  inline style). Segments High `--teal-deep`, Medium `--teal-mid`, Low `--teal-light`, all
  `--danger` once over the limit; a dashed mark for the unit budget, a solid one for the company
  limit. The same figures are written below it, so colour is never the only cue.
- **Tags and badges:** `.tag`, `.tag.teal`, `.tag.warn`, `.tag.danger`; stage badges are
  `.badge.stage-<stage value>` for every `Stage`.
- **Alerts:** `.alert` with `.alert-error`, `.alert-warn` (409 "this unit changed"), `.alert-ok`.
- **PDFs** (PO, QA report) use Helvetica, not Montserrat: reportlab can't embed the vendored WOFF2.
- **Error pages:** `errors/{403,404,409,500}.html` and `errors/error.html` extend `base.html`;
  HTMX requests get `errors/_fragment.html`.
