"""Job heartbeat (TD-006): a live handler keeps proving it is alive while it runs.

``with heartbeat(factory, job_id, every_s):`` starts a daemon thread that writes
``jobs.heartbeat_at = now`` every ``every_s`` seconds, in a session of its own, for as long as the
block runs. ``requeue_stale`` treats a running job as stale only when both ``locked_at`` and
``heartbeat_at`` are older than the limit, so a slow but live handler (a long model call, a long
video) is not re-run by another worker, while a dead worker's job is requeued once its beats stop.

Each beat is guarded on this claim (same ``attempts`` and ``locked_by``, still ``running``): it
never refreshes a claim that another worker took over, and the thread stops as soon as the claim
is gone. It also stops after ``max_s`` seconds (the worker passes ``RUNTIME_FACTOR`` × the stale
limit): a handler hung on a call with no timeout stops proving it is alive, and is requeued.
A failed beat (e.g. the SQLite write lock is busy) is logged and the next one tried; it never
disturbs the handler.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from sqlalchemy import CursorResult, Table, select, update
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.base import utcnow
from reno_agents.db.models import Job

log = logging.getLogger(__name__)

JOIN_TIMEOUT_S = 5.0
RUNTIME_FACTOR = 8  # a handler is beaten for at most this many stale limits (2 h at the default)

_jobs: Table = Job.__table__  # type: ignore[assignment]


@contextmanager
def heartbeat(
    factory: sessionmaker[Session],
    job_id: str,
    every_s: float,
    *,
    attempts: int | None = None,
    locked_by: str | None = None,
    max_s: float | None = None,
) -> Iterator[None]:
    """Beat for ``job_id`` every ``every_s`` seconds while the block runs.

    ``attempts`` and ``locked_by`` identify the claim to keep alive. The worker passes them from
    its claim; when omitted they are read from the job row on entry.
    """
    if every_s <= 0:
        raise ValueError(f"every_s must be positive, got {every_s}")
    if attempts is None:
        with factory() as s:
            row = s.execute(select(Job.attempts, Job.locked_by).where(Job.id == job_id)).first()
        if row is None:
            raise ValueError(f"job {job_id} not found")
        attempts, locked_by = row.attempts, row.locked_by

    stop = threading.Event()
    thread = threading.Thread(
        target=_beat,
        args=(factory, job_id, attempts, locked_by, every_s, stop, max_s),
        name=f"heartbeat-{job_id[:8]}",
        daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(JOIN_TIMEOUT_S)


def _beat(
    factory: sessionmaker[Session],
    job_id: str,
    attempts: int,
    locked_by: str | None,
    every_s: float,
    stop: threading.Event,
    max_s: float | None,
) -> None:
    deadline = None if max_s is None else time.monotonic() + max_s
    while not stop.wait(every_s):
        if deadline is not None and time.monotonic() >= deadline:
            log.warning("heartbeat for job id=%s stopped: it has run too long", job_id)
            return
        try:
            with factory() as s:
                result = s.execute(
                    update(_jobs)
                    .where(
                        _jobs.c.id == job_id,
                        _jobs.c.status == "running",
                        _jobs.c.attempts == attempts,
                        _jobs.c.locked_by == locked_by,
                    )
                    .values(heartbeat_at=utcnow())
                )
                s.commit()
        except Exception as exc:
            log.warning("heartbeat for job id=%s failed: %s", job_id, type(exc).__name__)
            continue
        if cast(CursorResult[Any], result).rowcount != 1:
            log.info("heartbeat for job id=%s stopped: the claim is gone", job_id)
            return
