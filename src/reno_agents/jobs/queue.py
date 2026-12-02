"""A job queue in the ``jobs`` table, safe for several workers on SQLite or PostgreSQL.

Transactions: ``claim_next`` commits (a claim must be visible to other workers at once). The other
functions only write; the caller commits, so ``enqueue`` can join a service's transaction and
``complete`` can commit together with the handler's writes.

Every timestamp comparison goes through the typed ``jobs`` columns (``UtcDateTime``), the Core
equivalent of binding with ``utc_param``.
"""

from datetime import datetime, timedelta
from typing import Any, cast
from weakref import WeakKeyDictionary

from sqlalchemy import CursorResult, Table, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from reno_agents.db.base import utcnow
from reno_agents.db.models import Job

UNFINISHED = ("queued", "running")
MAX_ERROR_CHARS = 2000
BASE_BACKOFF_S = 60
MAX_BACKOFF_S = 60 * 60 * 24  # one day

_jobs: Table = Job.__table__  # type: ignore[assignment]

# The (attempts, locked_by) of each claim this process made, per Job instance. A rollback expires
# and reloads ORM attributes, which may by then show another worker's claim of the same job, so
# complete/fail guard on this snapshot instead. It is kept after complete/fail (their caller's
# commit can still fail) and replaced by the next claim; entries die with the instance.
_CLAIMS: WeakKeyDictionary[Job, tuple[int, str | None]] = WeakKeyDictionary()


class ClaimLost(RuntimeError):
    """The job is no longer held by this claim (it went stale and was requeued or re-claimed)."""


def _unfinished(s: Session, unit_id: str, kind: str) -> Job | None:
    """The unit's queued or running job of this kind, if any."""
    return s.scalars(
        select(Job)
        .where(Job.unit_id == unit_id, Job.kind == kind, Job.status.in_(UNFINISHED))
        .order_by(Job.created_at)
        .limit(1)
    ).first()


def enqueue(
    s: Session,
    kind: str,
    *,
    unit_id: str | None = None,
    payload: dict[str, Any] | None = None,
    max_attempts: int = 3,
) -> Job:
    """Add a queued job. A unit's unfinished job of the same kind is returned instead.

    The partial unique index ``uq_jobs_unit_id_kind_unfinished`` backs the check: if another writer
    inserts between the check and the insert, the insert fails inside a savepoint and that
    writer's job is returned.
    """
    if unit_id is not None and (existing := _unfinished(s, unit_id, kind)) is not None:
        return existing
    job = Job(kind=kind, unit_id=unit_id, payload=dict(payload or {}), max_attempts=max_attempts)
    if unit_id is None:
        s.add(job)
        s.flush()
        return job
    try:
        with s.begin_nested():
            s.add(job)
    except IntegrityError:
        winner = _unfinished(s, unit_id, kind)
        if winner is None:
            raise
        return winner
    return job


def claim_next(s: Session, worker_id: str, now: datetime) -> Job | None:
    """Atomically claim the oldest due queued job, commit, and return it (or ``None``).

    One ``UPDATE … WHERE id = (SELECT … LIMIT 1) AND status='queued' RETURNING id`` statement: on
    SQLite the write lock (one writer at a time) serialises it; on PostgreSQL the subquery adds
    ``FOR UPDATE SKIP LOCKED`` so concurrent workers skip each other's rows.
    """
    pick = (
        select(_jobs.c.id)
        .where(_jobs.c.status == "queued", _jobs.c.run_after <= now)
        .order_by(_jobs.c.created_at, _jobs.c.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    stmt = (
        update(_jobs)
        .where(_jobs.c.id == pick, _jobs.c.status == "queued")
        .values(
            status="running",
            locked_by=worker_id,
            locked_at=now,
            heartbeat_at=None,
            attempts=_jobs.c.attempts + 1,
        )
        .returning(_jobs.c.id)
    )
    job_id = s.execute(stmt).scalar_one_or_none()
    s.commit()
    if job_id is None:
        return None
    job = s.get(Job, job_id, populate_existing=True)
    if job is None:  # pragma: no cover - the row was just updated in this session
        return None
    _CLAIMS[job] = (job.attempts, job.locked_by)
    return job


def _finish_claim(s: Session, job: Job, **values: Any) -> None:
    """Write ``values`` only if this exact claim still holds the job, else raise ``ClaimLost``."""
    attempts, locked_by = _CLAIMS.get(job) or (job.attempts, job.locked_by)
    result = s.execute(
        update(_jobs)
        .where(
            _jobs.c.id == job.id,
            _jobs.c.status == "running",
            _jobs.c.attempts == attempts,
            _jobs.c.locked_by == locked_by,
        )
        .values(**values)
    )
    if cast(CursorResult[Any], result).rowcount != 1:
        raise ClaimLost(f"job {job.id} is no longer held by this claim")
    s.refresh(job)


def complete(s: Session, job: Job, now: datetime | None = None) -> None:
    """Mark a claimed job done. Raises ``ClaimLost`` if the claim went stale."""
    _finish_claim(
        s, job, status="done", finished_at=now or utcnow(), locked_by=None, locked_at=None
    )


def fail(s: Session, job: Job, error: str, now: datetime, *, retry: bool = True) -> None:
    """Record a failure: requeue with backoff ``60·2^(attempts-1)`` s (at most a day), or fail.

    ``retry=False`` fails the job at once (e.g. an unknown kind). Raises ``ClaimLost`` if the claim
    went stale.
    """
    error = error[:MAX_ERROR_CHARS]
    if retry and job.attempts < job.max_attempts:
        exponent = min(max(job.attempts - 1, 0), 32)  # 2**32 already exceeds the cap
        delay = timedelta(seconds=min(BASE_BACKOFF_S * 2**exponent, MAX_BACKOFF_S))
        _finish_claim(
            s,
            job,
            status="queued",
            run_after=now + delay,
            error=error,
            locked_by=None,
            locked_at=None,
        )
    else:
        _finish_claim(
            s, job, status="failed", error=error, finished_at=now, locked_by=None, locked_at=None
        )


def requeue_stale(s: Session, now: datetime, stale_after_s: int) -> int:
    """Requeue running jobs idle longer than ``stale_after_s``; at the attempt limit, fail them.

    A job is idle when both its claim (``locked_at``) and its last heartbeat (``heartbeat_at``,
    written while a live handler runs: ``jobs.heartbeat``) are older than the limit (TD-006).
    Two single-statement updates (no read first), so each stale job changes state once: after it,
    the job is no longer ``running`` and the next call leaves it alone. Returns the count.
    """
    cutoff = now - timedelta(seconds=stale_after_s)
    stale = (
        _jobs.c.status == "running",
        _jobs.c.locked_at < cutoff,
        or_(_jobs.c.heartbeat_at.is_(None), _jobs.c.heartbeat_at < cutoff),
    )
    failed = s.execute(
        update(_jobs)
        .where(*stale, _jobs.c.attempts >= _jobs.c.max_attempts)
        .values(
            status="failed",
            error="stale: worker stopped while running the job at its last attempt",
            finished_at=now,
            locked_by=None,
            locked_at=None,
        )
    )
    requeued = s.execute(
        update(_jobs)
        .where(*stale, _jobs.c.attempts < _jobs.c.max_attempts)
        .values(status="queued", run_after=now, locked_by=None, locked_at=None)
    )
    return cast(CursorResult[Any], failed).rowcount + cast(CursorResult[Any], requeued).rowcount
