"""Exceptions to HTTP status and error page.

| Raised | Status | Shown |
|---|---|---|
| ``PermissionError``, HTTP 403 | 403 | a fixed message (no details) |
| ``LookupError``, HTTP 404 | 404 | a fixed message (no ids) |
| ``InvalidTransition``, ``GuardFailed`` | 409 | the reason, escaped |
| ``ValueError``, ``MissingEstimate``, form validation | 422 | the reason, escaped |
| anything else | 500 | an error id; the traceback goes to the log only |

HTMX requests get the message as a fragment (``errors/_fragment.html``), not a whole page.
``LoginRequired`` redirects to the login form (HTMX: 401 with ``HX-Redirect``).
"""

import logging
import secrets

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, RedirectResponse, Response

from reno_agents.calc.costing import MissingEstimate
from reno_agents.domain.lifecycle import GuardFailed, InvalidTransition
from reno_agents.web.deps import LoginRequired, login_redirect_target
from reno_agents.web.security import SECURITY_HEADERS
from reno_agents.web.templating import is_htmx, render

log = logging.getLogger(__name__)

TITLES = {
    400: "Bad request",
    401: "Sign in needed",
    403: "Not allowed",
    404: "Not found",
    405: "Not allowed",
    409: "This unit changed",
    413: "Too large",
    422: "Check what you entered",
    500: "Something went wrong",
}
FIXED = {
    403: "Your account can't do this. Ask an admin if you think it should.",
    404: "That page or item doesn't exist, or isn't part of this unit.",
    405: "That action isn't available here.",
}
_PAGES = {403: "errors/403.html", 404: "errors/404.html", 409: "errors/409.html"}


def error_response(
    request: Request,
    status: int,
    message: str,
    *,
    error_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> Response:
    """The error page (or HTMX fragment) for ``status`` with ``message`` shown escaped."""
    context = {
        "status": status,
        "title": TITLES.get(status, "Error"),
        "message": message,
        "error_id": error_id,
    }
    if is_htmx(request):
        name = "errors/_fragment.html"
    elif status >= 500:
        name = "errors/500.html"
    else:
        name = _PAGES.get(status, "errors/error.html")
    return render(request, name, context, status_code=status, headers=headers)


async def _login_required(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, LoginRequired)
    target = login_redirect_target(exc.next_path)
    if is_htmx(request):
        return Response(status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    status = exc.status_code
    if request.url.path == "/healthz":
        return JSONResponse({"ok": False}, status_code=status)
    message = FIXED.get(status) or (exc.detail if isinstance(exc.detail, str) else "")
    return error_response(request, status, message, headers=dict(exc.headers or {}))


async def _forbidden(request: Request, exc: Exception) -> Response:
    return error_response(request, 403, FIXED[403])


async def _not_found(request: Request, exc: Exception) -> Response:
    return error_response(request, 404, FIXED[404])


async def _conflict(request: Request, exc: Exception) -> Response:
    return error_response(request, 409, str(exc) or "Reload the page and try again.")


async def _invalid(request: Request, exc: Exception) -> Response:
    return error_response(request, 422, str(exc) or "Check the form and try again.")


async def _validation(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    fields = sorted(
        {str(err["loc"][-1]) for err in exc.errors() if err.get("loc") and len(err["loc"]) > 1}
    )
    message = "Check these fields: " + ", ".join(fields) if fields else "Check the form."
    return error_response(request, 422, message)


async def _unexpected(request: Request, exc: Exception) -> Response:
    error_id = secrets.token_hex(6)
    log.error(
        "error id=%s on %s %s: %s",
        error_id,
        request.method,
        request.url.path,
        type(exc).__name__,
        exc_info=exc,
    )
    # A 500 is sent by Starlette's outermost middleware, outside SecurityHeadersMiddleware, so
    # it carries the headers itself.
    return error_response(
        request, 500, "The error was logged. Try again, or give an admin the error id.",
        error_id=error_id, headers={**SECURITY_HEADERS, "Cache-Control": "no-store"},
    )  # fmt: skip


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(LoginRequired, _login_required)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation)
    app.add_exception_handler(PermissionError, _forbidden)
    app.add_exception_handler(LookupError, _not_found)
    app.add_exception_handler(InvalidTransition, _conflict)
    app.add_exception_handler(GuardFailed, _conflict)
    app.add_exception_handler(ValueError, _invalid)
    app.add_exception_handler(MissingEstimate, _invalid)
    app.add_exception_handler(Exception, _unexpected)
