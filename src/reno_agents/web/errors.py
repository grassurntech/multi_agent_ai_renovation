"""Exceptions to HTTP status and error page.

| Raised | Status | Shown |
|---|---|---|
| ``PermissionError`` (raised by a service, no errno), HTTP 403 | 403 | a fixed message |
| ``LookupError`` (not ``KeyError``/``IndexError``), HTTP 404 | 404 | a fixed message (no ids) |
| ``InvalidTransition``, ``GuardFailed`` | 409 | the reason, escaped |
| ``IntegrityError`` at commit (two people acted at once) | 409 | a fixed "reload" message |
| ``ValueError`` (not a parsing one), a missing price or rate, form validation | 422 | the reason |
| database busy past its timeout (``OperationalError``, "locked") | 503 | "busy, try again" |
| anything else, including the built-ins excluded above | 500 | an error id; details logged |

Built-in exceptions are mapped only when a service raised them on purpose: an ``OSError``
``PermissionError`` from the media store, a ``KeyError`` bug or a ``UnicodeDecodeError`` (whose
text can quote input) is a 500, logged, not a friendly page.

HTMX requests get the message as a fragment (``errors/_fragment.html``), not a whole page.
A refused save of a plan line shows it inside the line's card instead of replacing the card.
``LoginRequired`` redirects to the login form (HTMX: 401 with ``HX-Redirect``).
"""

import json
import logging
import re
import secrets

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, RedirectResponse, Response

from reno_agents.calc.costing import MissingEstimate, MissingLaborRate, MissingPrice
from reno_agents.domain.lifecycle import GuardFailed, InvalidTransition
from reno_agents.web.deps import LoginRequired, login_redirect_target, return_path
from reno_agents.web.security import CsrfFailed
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
# The in-place save of one plan line; htmx swaps its answer over the line's card.
_LINE_SAVE = re.compile(r"/units/[^/]+/plan/lines/([0-9A-Za-z-]{1,64})")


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
        "reload_url": return_path(request),
    }
    if is_htmx(request):
        name = "errors/_fragment.html"
        if saved := _LINE_SAVE.fullmatch(request.url.path):
            # The card holds the line's "include" checkbox: if the error replaced the card, the
            # next submit would leave the line out. Put the message inside it instead.
            headers = {
                **(headers or {}),
                "HX-Retarget": f"#line-{saved.group(1)}",
                "HX-Reswap": "afterbegin",
            }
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
    if isinstance(exc, CsrfFailed):
        message = str(exc.detail)
    else:
        message = FIXED.get(status) or (exc.detail if isinstance(exc.detail, str) else "")
    return error_response(request, status, message, headers=dict(exc.headers or {}))


_NOT_A_SERVICE_VALUE_ERROR = (UnicodeError, json.JSONDecodeError, ValidationError)
_NOT_A_SERVICE_LOOKUP_ERROR = (KeyError, IndexError)


def _log_refusal(request: Request, status: int, exc: Exception) -> None:
    log.info("%d on %s %s: %s", status, request.method, request.url.path, type(exc).__name__)


async def _forbidden(request: Request, exc: Exception) -> Response:
    if isinstance(exc, OSError) and exc.errno is not None:  # file system, not a service rule
        return await _unexpected(request, exc)
    _log_refusal(request, 403, exc)
    return error_response(request, 403, FIXED[403])


async def _not_found(request: Request, exc: Exception) -> Response:
    if isinstance(exc, _NOT_A_SERVICE_LOOKUP_ERROR):
        return await _unexpected(request, exc)
    _log_refusal(request, 404, exc)
    return error_response(request, 404, FIXED[404])


async def _conflict(request: Request, exc: Exception) -> Response:
    _log_refusal(request, 409, exc)
    return error_response(request, 409, str(exc) or "Reload the page and try again.")


def _is_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if getattr(orig, "sqlstate", None) == "23505" or getattr(orig, "pgcode", None) == "23505":
        return True  # PostgreSQL unique_violation
    return "UNIQUE constraint failed" in str(orig)  # SQLite


async def _integrity(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, IntegrityError)
    if not _is_unique_violation(exc):  # NOT NULL / foreign key: a bug, not a race
        return await _unexpected(request, exc)
    _log_refusal(request, 409, exc)  # never the statement or its parameters
    return error_response(
        request, 409, "Someone else changed this at the same time. Reload and try again."
    )


async def _invalid(request: Request, exc: Exception) -> Response:
    if isinstance(exc, _NOT_A_SERVICE_VALUE_ERROR):
        return await _unexpected(request, exc)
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
    # The traceback goes to the log only. Engines hide statement parameters (make_engine), so a
    # database error doesn't log password hashes or typed text.
    log.error(
        "error id=%s on %s %s: %s",
        error_id,
        request.method,
        request.url.path,
        type(exc).__name__,
        exc_info=exc,
    )
    return error_response(
        request, 500, "The error was logged. Try again, or give an admin the error id.",
        error_id=error_id,
    )  # fmt: skip


def _is_lock_timeout(exc: OperationalError) -> bool:
    text = str(getattr(exc, "orig", exc)).lower()
    return "database is locked" in text or "database table is locked" in text


async def _operational(request: Request, exc: Exception) -> Response:
    """A write that waited out SQLite's busy timeout is "try again", not a bug (503)."""
    assert isinstance(exc, OperationalError)
    if not _is_lock_timeout(exc):
        return await _unexpected(request, exc)
    log.warning("503 on %s %s: the database stayed locked", request.method, request.url.path)
    return error_response(
        request,
        503,
        "The system is busy. Try again in a moment.",
        headers={"Retry-After": "5"},
    )


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(OperationalError, _operational)
    app.add_exception_handler(LoginRequired, _login_required)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation)
    app.add_exception_handler(PermissionError, _forbidden)
    app.add_exception_handler(LookupError, _not_found)
    app.add_exception_handler(InvalidTransition, _conflict)
    app.add_exception_handler(GuardFailed, _conflict)
    app.add_exception_handler(IntegrityError, _integrity)
    app.add_exception_handler(ValueError, _invalid)
    app.add_exception_handler(MissingEstimate, _invalid)
    app.add_exception_handler(MissingPrice, _invalid)
    app.add_exception_handler(MissingLaborRate, _invalid)
    app.add_exception_handler(Exception, _unexpected)
