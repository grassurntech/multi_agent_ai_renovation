"""Route dependencies: the request's DB session, the signed-in user, roles, and unit scoping.

Unit-scoped ids are always looked up through the unit: ``owned`` returns 404 when an id names
something in another unit, the same as an id that doesn't exist, so ids don't leak.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated, Any, TypeVar
from urllib.parse import quote, urlsplit

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from reno_agents.db.base import lazy_session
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
from reno_agents.services.access import can_see, is_worker
from reno_agents.services.users import ROLES

SESSION_USER = "uid"
SESSION_EPOCH = "epoch"
SESSION_NONCE = "nonce"

M = TypeVar("M")


@dataclass(frozen=True)
class UserView:
    """A plain copy of the signed-in user for templates and error pages.

    Kept on ``request.state.user``. It isn't an ORM object, so an error page rendered after the
    request's session rolled back (which expires every loaded row) can still show the header.
    """

    id: str
    email: str
    display_name: str
    roles: tuple[str, ...]


class LoginRequired(Exception):
    """No valid session. Pages redirect to ``/login?next=``; HTMX requests get 401."""

    def __init__(self, next_path: str) -> None:
        super().__init__("sign-in required")
        self.next_path = next_path


# POST routes that spend long on work that needs no lock before they write: a login runs scrypt
# (~0.14 s) for every attempt, unknown emails included, and an anonymous caller must not be able to
# hold the write lock with it. Their first write still takes the lock.
LAZY_POST_PATHS = frozenset({"/login"})


def db(request: Request) -> Iterator[Session]:
    """One session per request: commits if the handler returns, rolls back if it raises.

    Always use it through ``DB`` (or ``DbSession``), never ``Depends(db)``: ``DB`` has
    ``scope="function"``, so the commit runs **before** the response is sent. A commit that
    fails (a unique clash, a lock) then becomes the error response instead of a lost write
    behind a "done" redirect. ``tests/web/test_deps.py`` checks every route.
    """
    factory = request.app.state.factory
    # A GET or HEAD only reads: its transaction starts lazily on SQLite, so a slow page never holds
    # the write lock (every other request starts with BEGIN IMMEDIATE, see db.base.make_engine).
    lazy = request.method in ("GET", "HEAD") or request.url.path in LAZY_POST_PATHS
    session = lazy_session(factory) if lazy else factory()
    with session as s:
        request.state.db_session = s  # for a dependency that must let go of the lock early
        try:
            yield s
        except BaseException:
            s.rollback()
            raise
        else:
            s.commit()


DB = Depends(db, scope="function")
DbSession = Annotated[Session, DB]


def _local_path(url: str | None) -> str | None:
    """The path and query of a URL on this site, else None."""
    if not url:
        return None
    parts = urlsplit(url)
    path = parts.path + ("?" + parts.query if parts.query else "")
    if not path.startswith("/") or path.startswith(("//", "/\\")):
        return None
    if any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in path):
        return None
    return path


def return_path(request: Request) -> str:
    """Where to send the user back to: the page they were on, never a POST URL or a fragment.

    GET pages return themselves. HTMX requests return the page that made them
    (``HX-Current-URL``); other requests (a POST) return the referring page, else ``/``.
    """
    if request.headers.get("HX-Request") == "true":
        return _local_path(request.headers.get("HX-Current-URL")) or "/"
    if request.method == "GET":
        return _local_path(str(request.url)) or "/"
    return _local_path(request.headers.get("referer")) or "/"


def current_user(request: Request, s: Session = DB) -> User:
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
        raise LoginRequired(return_path(request))
    request.state.user = UserView(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        roles=tuple(user.roles) if isinstance(user.roles, list) else (),
    )
    return user


def has_role(user: User | UserView, role: str) -> bool:
    """Whether the user holds ``role``. ``admin`` doesn't imply any other role."""
    return isinstance(user.roles, (list, tuple)) and role in user.roles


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


def unit_for(unit_id: str, user: User = Depends(current_user), s: Session = DB) -> Unit:
    """The unit named in the path, if this user may see it; else 404.

    Someone else's unit answers exactly like one that doesn't exist. Routes name their role
    dependency first, so a wrong role is refused (403) before any unit is looked up.
    """
    unit = s.get(Unit, unit_id)
    if unit is None or not can_see(s, user, unit.id):
        raise HTTPException(status_code=404, detail="Not found")
    return unit


def require_worker(unit: Unit, user: User) -> None:
    """``PermissionError`` unless ``user`` is the unit's inspector or its PM."""
    if not is_worker(unit, user):
        raise PermissionError("only the unit's inspector or PM can do this")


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
