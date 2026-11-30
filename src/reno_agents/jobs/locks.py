"""Named locks with expiry in the ``locks`` table (e.g. one daily run per day).

Both functions commit: a lock must be visible to other workers at once. Write-first statements
(insert-or-nothing, then a conditional takeover update) keep acquisition atomic on SQLite and
PostgreSQL. Timestamps compare through the typed ``locks.expires_at`` column (``UtcDateTime``).
"""

from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Insert, Table, delete, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from reno_agents.db.base import utcnow
from reno_agents.db.models import Lock

_locks: Table = Lock.__table__  # type: ignore[assignment]


def try_acquire(
    s: Session, name: str, holder: str, ttl_s: int, now: datetime | None = None
) -> bool:
    """Take ``name`` for ``ttl_s`` seconds. True if acquired.

    Succeeds when the lock is free, expired (``expires_at <= now``), or already held by ``holder``
    (which extends it, so a retried job with the same holder can take it again).
    """
    if ttl_s <= 0:
        raise ValueError(f"ttl_s must be positive, got {ttl_s}")
    now = now or utcnow()
    expires = now + timedelta(seconds=ttl_s)
    dialect = s.get_bind().dialect.name
    ins: Insert
    if dialect == "sqlite":
        ins = sqlite.insert(_locks).on_conflict_do_nothing(index_elements=["name"])
    elif dialect == "postgresql":
        ins = postgresql.insert(_locks).on_conflict_do_nothing(index_elements=["name"])
    else:  # pragma: no cover - only SQLite and PostgreSQL are supported
        raise NotImplementedError(f"locks need SQLite or PostgreSQL, got {dialect}")
    result = s.execute(ins.values(name=name, holder=holder, expires_at=expires))
    if cast(CursorResult[Any], result).rowcount != 1:
        result = s.execute(
            update(_locks)
            .where(
                _locks.c.name == name,
                (_locks.c.expires_at <= now) | (_locks.c.holder == holder),
            )
            .values(holder=holder, expires_at=expires)
        )
    acquired = cast(CursorResult[Any], result).rowcount == 1
    s.commit()
    return acquired


def release(s: Session, name: str, holder: str) -> None:
    """Drop the lock if ``holder`` holds it; otherwise do nothing."""
    s.execute(delete(_locks).where(_locks.c.name == name, _locks.c.holder == holder))
    s.commit()
