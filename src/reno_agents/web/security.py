"""Passwords, CSRF and response headers for the web app.

CSRF: each session holds one random token. Every POST (and PUT/PATCH/DELETE) must send it back
as the form field ``csrf_token`` or the header ``X-CSRF-Token``; ``include_routes`` attaches
``csrf_protect`` to every router unless its module sets ``CSRF_EXEMPT = True`` (only the
bearer-token cron endpoint does). GET never changes state, so it's never checked.
"""

import hmac
import secrets
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import HTTPException, Request

from reno_agents.passwords import check_password_rule, hash_password, verify_password

__all__ = [
    "CSP",
    "SECURITY_HEADERS",
    "SecurityHeadersMiddleware",
    "check_csrf",
    "check_password_rule",
    "csrf_protect",
    "csrf_token",
    "hash_password",
    "verify_password",
]

CSRF_SESSION_KEY = "csrf"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

CSP = (
    "default-src 'self'; img-src 'self' data:; media-src 'self'; style-src 'self'; "
    "script-src 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
_HEADERS = [(k.lower().encode("ascii"), v.encode("ascii")) for k, v in SECURITY_HEADERS.items()]


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_token(request: Request) -> str:
    """The session's CSRF token, created on first use."""
    token = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or not token:
        token = new_csrf_token()
        request.session[CSRF_SESSION_KEY] = token
    return token


def csrf_matches(request: Request, sent: str | None) -> bool:
    """Whether ``sent`` is this session's token (constant-time)."""
    expected = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(expected, str) or not expected or not sent:
        return False
    return hmac.compare_digest(expected.encode(), sent.encode())


async def check_csrf(request: Request) -> None:
    """403 unless the request carries this session's CSRF token (header, else form field).

    The header is checked first, so an upload route that streams its own body (Task 9) can send
    the token as ``X-CSRF-Token`` and the body is never parsed here.
    """
    sent = request.headers.get(CSRF_HEADER)
    if sent is None:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()  # Starlette caches it for the route's own Form fields
            value = form.get(CSRF_FIELD)
            sent = value if isinstance(value, str) else None
    if not csrf_matches(request, sent):
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF token")


async def csrf_protect(request: Request) -> None:
    """Router dependency: ``check_csrf`` for state-changing methods only."""
    if request.method in UNSAFE_METHODS:
        await check_csrf(request)


Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class SecurityHeadersMiddleware:
    """Adds the Global Constraints headers to every HTTP response (pages, static, errors).

    Non-static responses without their own ``Cache-Control`` also get ``no-store``, so a shared
    phone's back button doesn't show a signed-in page after logout.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_static = str(scope.get("path", "")).startswith("/static/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in _NAMES]
                headers.extend(_HEADERS)
                if not is_static and not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


_NAMES = frozenset(name for name, _ in _HEADERS)
