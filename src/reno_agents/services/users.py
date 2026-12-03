"""User accounts: create, set password, set roles, deactivate, and authenticate with lockout.

Roles are the six from the design doc (§2); ``admin`` doesn't imply any other role. There is
always at least one active admin: the last one can't remove their own role or deactivate.
"""

import re
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import case, func, literal, or_, select, update
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.base import UtcDateTime
from reno_agents.db.models import User
from reno_agents.emailaddr import strict_address
from reno_agents.passwords import (
    check_password_rule,
    hash_password,
    needs_rehash,
    verify_password,
)

ROLES: tuple[str, ...] = (
    "field_inspector",
    "pm",
    "asset_manager",
    "qa_reviewer",
    "leasing",
    "admin",
)
ADMIN = "admin"
EMAIL_MAX = 254
NAME_MAX = 200

__all__ = [
    "ROLES",
    "authenticate",
    "create_user",
    "deactivate",
    "lookup_email",
    "normalize_email",
    "reactivate",
    "set_password",
    "set_roles",
    "verify_password",
]


_LOOKUP = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def lookup_email(email: str) -> str:
    """Trimmed and lowercased, for finding an existing account (sign-in, password reset).

    Looser than ``normalize_email`` on purpose: an account created before the strict rule keeps
    working, so a user or the last admin is never locked out by a rule about new addresses.
    """
    address = email.strip().lower()
    if len(address) > EMAIL_MAX or not _LOOKUP.fullmatch(address):
        raise ValueError("enter a valid email address")
    return address


def normalize_email(email: str) -> str:
    """Trimmed and lowercased; ``ValueError`` unless it is one plain address (``strict_address``:
    the same rule the outbox applies before it sends)."""
    try:
        return strict_address(email.strip().lower())  # lowercase first: look-alikes fold as before
    except ValueError:
        raise ValueError("enter a valid email address") from None


def _check_roles(roles: Sequence[str]) -> list[str]:
    unknown = sorted({r for r in roles if r not in ROLES})
    if unknown:
        raise ValueError(f"unknown role(s): {', '.join(repr(r) for r in unknown)}")
    return list(dict.fromkeys(roles))  # keep order, drop repeats


def _get(s: Session, user_id: str) -> User:
    user = s.get(User, user_id)
    if user is None:
        raise LookupError("no such user")
    return user


def _require_admin(s: Session, actor_id: str) -> User:
    actor = s.get(User, actor_id)
    if actor is None or not actor.active or ADMIN not in (actor.roles or []):
        raise PermissionError("only an active admin can change users")
    return actor


def _other_active_admins(s: Session, user_id: str) -> int:
    # FOR UPDATE on **every** active user, in id order: two admins removing each other at once
    # queue on the same first row, so the second sees the first's change and the "never the last
    # active admin" rule holds on PostgreSQL. SQLite ignores FOR UPDATE; there ``make_engine``
    # starts the transaction with BEGIN IMMEDIATE (or this select takes the write lock in a lazy
    # session), so the second request waits for the first one's commit.
    # ``populate_existing`` refreshes rows already loaded (the actor) after a lock wait.
    users = s.scalars(
        select(User)
        .where(User.active.is_(True))
        .order_by(User.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return sum(
        1 for u in users if u.id != user_id and isinstance(u.roles, list) and ADMIN in u.roles
    )


def create_user(
    s: Session,
    *,
    email: str,
    display_name: str,
    roles: Sequence[str],
    password: str | None = None,
) -> User:
    """Add a user. Without a password the account exists but can't sign in yet."""
    address = normalize_email(email)
    name = display_name.strip()
    if not name or len(name) > NAME_MAX or any(ord(c) < 32 for c in name):
        raise ValueError(f"a name must be 1 to {NAME_MAX} characters on one line")
    checked = _check_roles(roles)
    exists = s.scalar(select(User.id).where(func.lower(User.email) == address))
    if exists is not None:
        raise ValueError(f"a user with email {address} already exists")
    user = User(
        email=address,
        display_name=name,
        roles=checked,
        password_hash=hash_password(password) if password is not None else None,
        active=True,
        failed_logins=0,
        session_epoch=0,
    )
    s.add(user)
    s.flush()
    return user


def set_password(s: Session, user_id: str, password: str) -> None:
    """Set a new password, clear any lockout, and end every session of the user."""
    check_password_rule(password)
    user = _get(s, user_id)
    user.password_hash = hash_password(password)
    user.failed_logins = 0
    user.locked_until = None
    user.session_epoch += 1
    s.flush()


def set_roles(s: Session, user_id: str, roles: Sequence[str], *, actor_id: str) -> None:
    """Replace the user's roles. Admin only; never removes the last active admin."""
    _require_admin(s, actor_id)
    checked = _check_roles(roles)
    user = _get(s, user_id)
    was_admin = user.active and ADMIN in (user.roles or [])
    if was_admin and ADMIN not in checked and _other_active_admins(s, user.id) == 0:
        raise ValueError("the last active admin can't remove their admin role")
    user.roles = checked
    s.flush()


def deactivate(s: Session, user_id: str, *, actor_id: str) -> None:
    """Deactivate a user and end their sessions. Admin only; never the last active admin."""
    _require_admin(s, actor_id)
    user = _get(s, user_id)
    if ADMIN in (user.roles or []) and user.active and _other_active_admins(s, user.id) == 0:
        raise ValueError("the last active admin can't be deactivated")
    user.active = False
    user.session_epoch += 1
    s.flush()


def reactivate(s: Session, user_id: str, *, actor_id: str) -> None:
    """Undo ``deactivate``. Admin only. The password and roles are as they were; the user signs
    in again (every old session already ended when they were deactivated)."""
    _require_admin(s, actor_id)
    user = _get(s, user_id)
    user.active = True
    user.session_epoch += 1  # a cookie from before the deactivation never revives
    s.flush()


def authenticate(
    s: Session, email: str, password: str, *, now: datetime, settings: Settings
) -> User | None:
    """The user if the password is right and the account is active and not locked, else None.

    Every path runs exactly one password verification (a dummy hash when there's no usable
    account), so response time doesn't reveal which accounts exist. After
    ``login_max_failures`` wrong passwords the account locks for ``login_lockout_s``.
    """
    try:
        address = lookup_email(email)
    except ValueError:
        verify_password(password, None)
        return None
    user = s.scalar(select(User).where(func.lower(User.email) == address))
    reserved = False
    if user is not None and user.active:
        reserved = _reserve_attempt(s, user, now, settings)
        # Commit now, before the password check: on SQLite the UPDATE took the write lock, and
        # scrypt (~0.1 s) must not run under it, or anyone who knows one address could queue
        # every other writer with wrong passwords. The reservation stands either way.
        s.commit()
    if user is None or not user.active or not reserved:
        verify_password(password, None)
        return None
    if verify_password(password, user.password_hash):
        # The reservation changed the row behind the ORM's back, so reset it explicitly.
        s.execute(
            update(User)
            .where(User.id == user.id)
            .values(failed_logins=0, locked_until=None)
            .execution_options(synchronize_session=False)
        )
        s.refresh(user, ["failed_logins", "locked_until"])
        if needs_rehash(user.password_hash):
            # Only over the hash that was just verified: a password reset that landed while it was
            # being checked must not be overwritten with the old password's new hash.
            s.execute(
                update(User)
                .where(User.id == user.id, User.password_hash == user.password_hash)
                .values(password_hash=hash_password(password))
                .execution_options(synchronize_session=False)
            )
            s.refresh(user, ["password_hash"])
        s.flush()
        return user
    # A wrong password needs no further write: the reservation already counted it (and locked the
    # account if it was the last one).
    s.refresh(user, ["failed_logins", "locked_until"])
    return None


def _reserve_attempt(s: Session, user: User, now: datetime, settings: Settings) -> bool:
    """Count this attempt before checking the password, atomically.

    The row only changes while the account is unlocked and under the failure limit, so
    parallel guesses can't all slip in before the first failure locks it: at most
    ``login_max_failures`` attempts get a password check per window. Returns False when locked.

    The caller commits right after (``authenticate`` does), so the lock this UPDATE takes on SQLite
    is not held across the password hash.
    """
    # The reservation that uses up the last slot also locks the account, in the same statement,
    # and starts a fresh count: the reservation is committed on its own, so if anything later
    # fails (a busy database, a restart mid-hash) the account must still come unlocked by itself.
    last = User.failed_logins + 1 >= settings.login_max_failures
    result = s.execute(
        update(User)
        .where(
            User.id == user.id,
            or_(User.locked_until.is_(None), User.locked_until <= now),
        )
        .values(
            failed_logins=case((last, 0), else_=User.failed_logins + 1),
            locked_until=case(
                (last, literal(now + timedelta(seconds=settings.login_lockout_s), UtcDateTime())),
                else_=User.locked_until,  # an expired lock stays on record until a success
            ),
        )
        .execution_options(synchronize_session=False)
    )
    return bool(getattr(result, "rowcount", 0))
