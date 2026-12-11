# Frontend

## Stack
- **FastAPI + Jinja2 + HTMX**, server-rendered, with **no JavaScript build step**.
- **htmx 2.0.x** is vendored at `web/static/vendor/htmx.min.js` (0BSD). Its version and SHA-256
  are in `static/vendor/README.md`, and a test checks the hash. Montserrat is vendored at
  `static/fonts/` (SIL OFL). No CDN, no external font, no analytics.
- Sessions use Starlette's signed-cookie `SessionMiddleware`. The `reno_session` cookie is
  HttpOnly and SameSite=Lax, and also Secure when `RENO_APP_ENV=prod`. It lasts
  `RENO_SESSION_MAX_AGE_S`.
- `uv run reno-web` serves the app on `$PORT` (default 8000): on `127.0.0.1` in dev and `0.0.0.0`
  in prod, unless `RENO_WEB_HOST` says otherwise. In dev without a real `RENO_SECRET_KEY`,
  restarting signs everyone out. `uv run reno-admin` creates the first admin or resets a password.

## Conventions
- **Layout.** `web/app.py` (`create_app`, `include_routes`) and `web/deps.py` are shared and
  owned by wave 0, along with `templates/base.html` and `static/app.css`. A screen adds:
  - its own module `web/routes/<area>.py`, defining `router`. `include_routes` finds it, so
    `app.py` is never edited;
  - its own `templates/<area>/` folder;
  - its own `static/<area>.css`, using only the `app.css` tokens;
  - its own `tests/web/access_rows_<area>.py`.
- **Rendering.** Build every page with `templating.render(request, "area/page.html", {...})`. It
  adds `user`, `csrf_token`, `nav` and `current_path` for `base.html`. Autoescape is on for every
  template: never use `|safe` (a test checks), never use inline `<script>`, `style=` or `on*=`.
  The CSP forbids them.
- **State changes are POST** and call a Phase 2 service. A route never writes `unit.stage` and
  never calls a model: model work is enqueued as a job. GET never changes state.
- **Autosaving forms** send back what the page last saw (the plan's `stage_seen`, `lines_seen`,
  `choices_seen`). The server writes only against those, and each save returns the next
  `choices_seen` as an out-of-band htmx swap.
- **Saving one part of a page** (a plan line's card):
  - hand back a new page token only if the page sent a current one; otherwise answer
    `HX-Refresh`, or the page's other, older values become saveable;
  - never let an error replace an element that holds a form field. `web/errors.py` retargets the
    app's own errors into the card (`HX-Retarget`), and `plan.js` stops any other;
  - put `autocomplete="off"` on forms a forced reload must not refill with old values;
  - swap in place only where the part can't move. In the plan's list, or grouped by room, a line
    save is a plain POST whose action ends `#line-<id>`, so errors come back to the line.
- **Sending while a save is in flight** (`plan.js`). A browser keeps only the last of two forms
  sent together, so hold **one** send until the save answers, switch every submit button off
  while it waits (and while a line saves in place), and drop it if the save fails. Holding each
  send separately let Submit overtake a Save and approve the old figures.
- **Page scripts** (`static/upload.js`, `static/plan.js`, `static/issue-box.js`,
  `static/ignore-guard.js`) are enhancements: the page works without them, except that drawing a box
  needs `issue-box.js`. There is no JavaScript test runner; Node harnesses in `tests/web/js/`
  cover the upload buttons, the ignore guard and what `plan.js` holds back while a tick saves, so
  check the rest in a browser (TD-032).
- **CSRF.** Every POST sends the session token, in one of three ways:
  - the `X-CSRF-Token` header. `base.html` adds it to every htmx request with `hx-headers`, and
    renders the token in `<meta name="csrf-token">` for scripts such as `upload.js`;
  - for an urlencoded form, the hidden field `csrf_token`;
  - for a **multipart** form, `?csrf_token=...` in the form's `action`. A multipart body is never
    parsed for the token, so an upload route can stream and size-check its own body.

  `include_routes` attaches the check to every router. Only a module that sets
  `CSRF_EXEMPT = True` is exempt, and the access matrix pins that list. A failed check is 403
  "This form has expired".
- **Body size.** Requests are capped at 1 MiB (413 while reading). A route that takes bigger
  bodies sets its own cap on its router: `router = APIRouter(max_body_size=...)`.
- **Dependencies** (`web/deps.py`):
  - `s: Session = DB` (or `s: DbSession`): one session per request. It commits when the handler
    returns, **before the response is sent**, and rolls back on an exception. Never write
    `Depends(db)`: that commits after the response, and a test fails on it. On SQLite a POST
    holds the write lock from the start, so keep slow work out of it; a POST that must do slow
    work before writing is listed in `deps.LAZY_POST_PATHS`.
  - `current_user`: re-reads the user and checks `active` and `session_epoch`. Templates get a
    plain `UserView` copy, so an error page still renders after a rollback. Logout bumps the
    epoch, which signs the user out everywhere.
  - `require_roles(...)`: `admin` doesn't imply the other roles.
  - `unit_for`: the unit if the user may see it, else 404. Acting needs the matching place on it
    (`require_worker` and `services/access.py`); pages offer only what would be accepted.
  - `owned(s, Model, id, unit_id)`: any unit-scoped id must belong to the unit, else 404.
- **Errors** (`web/errors.py`). Raise the service exception and let the handler map it:
  - `PermissionError` → 403;
  - `LookupError` → 404;
  - `InvalidTransition` / `GuardFailed`, or an `IntegrityError` at commit → 409;
  - `ValueError` / `MissingEstimate` → 422;
  - a database still locked after the busy timeout → 503.

  Built-in errors that aren't service rules are a logged 500, not a friendly page: an
  `OSError`-style `PermissionError`, `KeyError`/`IndexError`, or `UnicodeError`. Reasons are
  shown escaped. A 500 shows an error id only. `RenoApp` wraps the security headers around the
  whole stack, so 413s and 500s carry them too. HTMX swaps the error fragments in
  (`responseHandling` in `base.html`).
- **Forms.** Parse amounts with `forms.parse_money` and dates with `forms.parse_date`. Both are
  strict and give a plain message. The plan and budget amounts, and a change request's price and
  labor rate, use `forms.parse_amount`, which also accepts `$`, commas and spaces.
- **An empty form field arrives as the parameter's default**, so it looks like a missing one. A
  route that must tell them apart reads the form itself, in an async dependency listed **before**
  any database dependency (`routes/unit_dates.py`): read later, a body that never arrives holds
  the SQLite write lock.

## Testing
- `tests/web/conftest.py` gives:
  - `app` and `client` (in-memory SQLite);
  - `make_user(*roles)` and `login_as(*roles)`;
  - `csrf(client)`, which reads the token from `/login`.

  Web tests lower the scrypt cost so they stay fast.
- **Access matrix** (`tests/web/test_access_matrix.py`). Every served route needs a row, or the
  test fails. Each role signs in alone and must get the row's `ok` status if allowed, else 403.
  Anonymous users are redirected to `/login?next=`. Add rows in `tests/web/access_rows_<area>.py`
  as `ROWS: list[Row]` (types from `tests/web/access_matrix.py`, example `access_rows_auth.py`),
  with `params` to create the objects a path needs. A route that names a unit or its files must also
  answer 404 to someone with the role who is not on the unit.
- Test basenames must be unique across `tests/`, because test folders have no `__init__.py`.
