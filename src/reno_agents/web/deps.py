"""Route dependencies: the request's DB session, the signed-in user, roles, and unit scoping.

Unit-scoped ids are always looked up through the unit: ``owned`` returns 404 when an id names
something in another unit, the same as an id that doesn't exist, so ids don't leak.
"""

from collections.abc import Callable, Iterator
from typing import Any, TypeVar
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from reno_agents.db.models import (
    Issue,
    IssueEvidence,
    Media,
    MediaFrame,
    PoLine,
    PurchaseOrder,
    ScopeLine,
    Unit,
    User,
)
from reno_agents.services.users import ROLES

SESSION_USER = "uid"
SESSION_EPOCH = "epoch"
SESSION_NONCE = "nonce"

M = TypeVar("M")


class LoginRequired(Exception):
    """No valid session. Pages redirect to ``/login?next=``; HTMX requests get 401."""

    def __init__(self, next_path: str) -> None:
        super().__init__("sign-in required")
        self.next_path = next_path


def db(request: Request) -> Iterator[Session]:
    """One session per request: commits if the handler returns, rolls back if it raises."""
    factory = request.app.state.factory
    with factory() as s:
        try:
            yield s
        except BaseException:
            s.rollback()
            raise
        else:
            s.commit()


def _next_path(request: Request) -> str:
    path = request.url.path
    if request.url.query:
        path += "?" + request.url.query
    return path


def current_user(request: Request, s: Session = Depends(db)) -> User:
    """The signed-in user, re-read every request (roles and deactivation apply at once).

    The session must name an active user whose ``session_epoch`` still matches; a password change
    or deactivation bumps the epoch and so ends every existing session.
    """
    uid = request.session.get(SESSION_USER)
    epoch = request.session.get(SESSION_EPOCH)
    user = s.get(User, uid) if isinstance(uid, str) else None
    if user is None or not user.active or epoch != user.session_epoch:
        if uid is not None:
            request.session.clear()
        raise LoginRequired(_next_path(request))
    request.state.user = user
    return user


def has_role(user: User, role: str) -> bool:
    """Whether the user holds ``role``. ``admin`` doesn't imply any other role."""
    return isinstance(user.roles, list) and role in user.roles


def require_roles(*roles: str) -> Callable[..., User]:
    """A dependency: the signed-in user if they hold one of ``roles``, else 403."""
    unknown = [r for r in roles if r not in ROLES]
    if not roles or unknown:
        raise ValueError(f"require_roles needs known roles, got {roles!r}")

    def dependency(user: User = Depends(current_user)) -> User:
        if not any(has_role(user, r) for r in roles):
            raise HTTPException(status_code=403, detail="Your role can't do this")
        return user

    return dependency


def unit_for(unit_id: str, s: Session = Depends(db)) -> Unit:
    """The unit named in the path, else 404."""
    unit = s.get(Unit, unit_id)
    if unit is None:
        raise HTTPException(status_code=404, detail="Not found")
    return unit


def _unit_of(s: Session, obj: Any) -> str | None:
    """The unit an object belongs to, following one join where it has no ``unit_id``."""
    if isinstance(obj, PoLine):
        po = s.get(PurchaseOrder, obj.po_id)
        return po.unit_id if po else None
    if isinstance(obj, MediaFrame):
        media = s.get(Media, obj.media_id)
        return media.unit_id if media else None
    if isinstance(obj, IssueEvidence):
        issue = s.get(Issue, obj.issue_id)
        return issue.unit_id if issue else None
    unit_id = getattr(obj, "unit_id", None)
    if isinstance(unit_id, str):
        return unit_id
    line_id = getattr(obj, "scope_line_id", None)
    if isinstance(line_id, str):  # CostEntry
        line = s.get(ScopeLine, line_id)
        return line.unit_id if line else None
    return None


def owned(s: Session, model: type[M], obj_id: str, unit_id: str) -> M:
    """``model`` row ``obj_id`` if it belongs to ``unit_id``; 404 otherwise (missing or not)."""
    obj = s.get(model, obj_id)
    if obj is None or _unit_of(s, obj) != unit_id:
        raise HTTPException(status_code=404, detail="Not found")
    return obj


def login_redirect_target(next_path: str) -> str:
    return "/login?next=" + quote(next_path, safe="")
