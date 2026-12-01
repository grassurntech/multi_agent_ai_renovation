"""Sign in, sign out, and the health check."""

import secrets

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse, RedirectResponse, Response

from reno_agents.db.base import utcnow
from reno_agents.db.models import User
from reno_agents.passwords import MAX_CHARS
from reno_agents.services.users import EMAIL_MAX, authenticate
from reno_agents.web.deps import (
    DB,
    SESSION_EPOCH,
    SESSION_NONCE,
    SESSION_USER,
    LoginRequired,
    current_user,
)
from reno_agents.web.security import CSRF_SESSION_KEY, new_csrf_token
from reno_agents.web.templating import render

router = APIRouter()

LOGIN_ERROR = "Email or password is wrong, or the account is locked. Try again later."


def safe_next(target: str | None) -> str:
    """``target`` if it's a path on this site, else ``/``. Blocks open redirects."""
    if not target or not target.startswith("/") or target.startswith(("//", "/\\")):
        return "/"
    if any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in target):
        return "/"
    return target


def _signed_in_user(request: Request, s: Session) -> User | None:
    try:
        return current_user(request, s)
    except LoginRequired:
        return None


@router.api_route("/healthz", methods=["GET", "HEAD"])
def healthz() -> JSONResponse:
    return JSONResponse({"ok": True})


@router.api_route("/login", methods=["GET", "HEAD"])
def login_form(request: Request, next: str = "", s: Session = DB) -> Response:  # noqa: A002
    _signed_in_user(request, s)  # shows "signed in as" when there is a session
    return render(request, "auth/login.html", {"next": safe_next(next), "error": None})


@router.post("/login")
def login(
    request: Request,
    email: str = Form(max_length=EMAIL_MAX + 20),
    password: str = Form(max_length=MAX_CHARS * 4),
    next: str = Form(default="", max_length=2000),  # noqa: A002
    s: Session = DB,
) -> Response:
    settings = request.app.state.settings
    user = authenticate(s, email, password, now=utcnow(), settings=settings)
    if user is None:
        context = {"next": safe_next(next), "error": LOGIN_ERROR, "email": email[:EMAIL_MAX]}
        return render(request, "auth/login.html", context, status_code=401)
    # Switching account on this browser ends the previous user's sessions too, so a copy of
    # their cookie left on a shared device stops working.
    previous = request.session.get(SESSION_USER)
    if isinstance(previous, str) and previous != user.id:
        prev_user = s.get(User, previous)
        if prev_user is not None:
            prev_user.session_epoch += 1
    # Rebuild the session: nothing from the anonymous session carries over (fixation).
    request.session.clear()
    request.session.update(
        {
            SESSION_USER: user.id,
            SESSION_EPOCH: user.session_epoch,
            SESSION_NONCE: secrets.token_urlsafe(16),
            CSRF_SESSION_KEY: new_csrf_token(),
        }
    )
    return RedirectResponse(safe_next(next), status_code=303)


@router.post("/logout")
def logout(request: Request, user: User = Depends(current_user)) -> Response:
    """Sign out everywhere: bumping the epoch also ends copies of the cookie (a shared phone,
    a leaked cookie), which a signed cookie can't otherwise revoke."""
    user.session_epoch += 1
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
