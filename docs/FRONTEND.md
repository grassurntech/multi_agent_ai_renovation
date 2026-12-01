# Frontend

## Stack
- **FastAPI + Jinja2 + HTMX**, server-rendered, with **no JavaScript build step**.
- **htmx 2.0.x** is vendored at `web/static/vendor/htmx.min.js` (0BSD). Its version and SHA-256
  are in `static/vendor/README.md`, and a test checks the hash. Montserrat is vendored at
  `static/fonts/` (SIL OFL). No CDN, no external font, no analytics.
- Sessions use Starlette's signed-cookie `SessionMiddleware`. The `reno_session` cookie is
  HttpOnly and SameSite=Lax, and also Secure when `RENO_APP_ENV=prod`. It lasts
  `RENO_SESSION_MAX_AGE_S`.
- `uv run reno-web` serves the app on `0.0.0.0:$PORT` (default 8000). `uv run reno-admin`
  creates the first admin or resets a password.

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
- **CSRF.** Every POST sends the session token as the form field `csrf_token`, or as the
  `X-CSRF-Token` header. `base.html` puts the header on every htmx request with `hx-headers`,
  and it renders the token in `<meta name="csrf-token">`. `include_routes` attaches the check to
  every router; only a module that sets `CSRF_EXEMPT = True` (the bearer-token cron endpoint) is
  exempt. An upload route that streams its body should take the token from the header, which is
  checked before any form parsing.
- **Dependencies** (`web/deps.py`):
  - `db`: one session per request; commits on return, rolls back on an exception.
  - `current_user`: re-reads the user and checks `active` and `session_epoch`.
  - `require_roles(...)`: `admin` doesn't imply the other roles.
  - `unit_for`: the unit, or 404.
  - `owned(s, Model, id, unit_id)`: any unit-scoped id must belong to the unit, else 404.
- **Errors** (`web/errors.py`). Raise the service exception and let the handler map it:
  - `PermissionError` → 403;
  - `LookupError` → 404;
  - `InvalidTransition` / `GuardFailed` → 409;
  - `ValueError` / `MissingEstimate` → 422.

  Reasons are shown escaped. A 500 shows an error id only.
- **Forms.** Parse amounts with `forms.parse_money` and dates with `forms.parse_date`. Both are
  strict and give a plain message.

## Testing
- `tests/web/conftest.py` gives:
  - `app` and `client` (in-memory SQLite);
  - `make_user(*roles)` and `login_as(*roles)`;
  - `csrf(client)`, which reads the token from `/login`.

  Web tests lower the scrypt cost so they stay fast.
- **Access matrix** (`tests/web/test_access_matrix.py`). Every served route needs a row, or the
  test fails. Each role signs in alone and must get the row's `ok` status if allowed, else 403.
  Anonymous users are redirected to `/login?next=`. Add rows in `tests/web/access_rows_<area>.py`
  as `ROWS: list[Row]`, with `params` to create the objects a path needs.
- Test basenames must be unique across `tests/`, because test folders have no `__init__.py`.
