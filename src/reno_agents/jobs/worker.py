"""The background worker: a handler registry, one-job steps, and the ``reno-worker`` loop.

Each tick (``run_once``) runs three steps, each failing on its own without stopping the next:

1. ``maybe_enqueue_daily``: the day's ``daily_run`` and ``sweep_media`` (only when
   ``WorkerContext.schedule`` is on, as in the production context);
2. ``send_outbox``: pending emails, sent after the commit that queued them;
3. requeue stale jobs, claim one and run its handler inside a ``heartbeat`` (TD-006).

Handlers live in ``reno_agents.services`` modules and register themselves with
``@register(kind)``. ``main()`` imports every module in that package (``load_handlers``), so a new
handler never needs an edit here. Importing this module registers nothing.

Logs carry job id, kind, attempt and status only: never payloads or exception messages (which can
quote payloads). The full error text is stored, truncated, on the job row.
"""

from __future__ import annotations

import importlib
import logging
import os
import pkgutil
import signal
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from types import FrameType
from typing import TYPE_CHECKING

from sqlalchemy import Engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings, SettingsError, get_settings
from reno_agents.db.base import make_engine, make_session_factory, utcnow
from reno_agents.db.models import Job
from reno_agents.domain.errors import RunTooLarge
from reno_agents.jobs.heartbeat import RUNTIME_FACTOR, heartbeat
from reno_agents.jobs.queue import ClaimLost, claim_next, complete, fail, requeue_stale
from reno_agents.jobs.schedule import maybe_enqueue_daily
from reno_agents.notify.base import LogNotifier, Notifier
from reno_agents.notify.outbox import OutboxPause, send_outbox
from reno_agents.timeutil import local_today

if TYPE_CHECKING:
    from reno_agents.media.store import MediaStore
    from reno_agents.reference import Reference

log = logging.getLogger(__name__)

SERVICES_PACKAGE = "reno_agents.services"
IDLE_SLEEP_S = 2.0
SQLITE_BUSY_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class WorkerContext:
    settings: Settings
    store: MediaStore
    ref: Reference  # loaded at start-up; used where no admin upload is active
    notifier: Notifier
    today: Callable[[], date]  # the company's local date (``timeutil.local_today``)
    # Enqueue the daily run each tick. Off by default so a test's worker never schedules model
    # work on its own; ``default_context`` (the real worker) turns it on.
    schedule: bool = False
    # Sits out the outbox step for a while after the mail server fails (this process only).
    outbox_pause: OutboxPause = field(default_factory=OutboxPause)

    def reference(self, s: Session) -> Reference:
        """The reference data in force now: an active admin upload wins over ``ref``.

        Handlers call this (not ``ref``) so an upload takes effect without a worker restart.
        """
        from reno_agents.services.reference_admin import active_reference

        return active_reference(s, self.settings, base=self.ref)


Handler = Callable[[Session, Job, WorkerContext], None]

HANDLERS: dict[str, Handler] = {}


def register(kind: str) -> Callable[[Handler], Handler]:
    """Decorator: make ``fn`` the handler for jobs of ``kind``. A second handler for it raises.

    A handler does its writes in the session it is given and never commits: the worker commits
    them together with marking the job done, or rolls them all back if the handler raises.

    On SQLite the first write (any flush, including autoflush before a query) takes the database
    write lock until that commit. So do slow work (model calls, media IO) before the first write,
    or under ``s.no_autoflush``; otherwise other workers and the app wait on the lock.
    """

    def decorate(fn: Handler) -> Handler:
        if kind in HANDLERS:
            raise ValueError(f"a handler for job kind {kind!r} is already registered")
        HANDLERS[kind] = fn
        return fn

    return decorate


def load_handlers(package: str = SERVICES_PACKAGE) -> list[str]:
    """Import every module of ``package`` so their ``@register`` calls run. Returns their names.

    A missing ``package`` is tolerated (returns ``[]``); any other import error propagates.
    """
    try:
        pkg = importlib.import_module(package)
    except ModuleNotFoundError as exc:
        if exc.name and (package == exc.name or package.startswith(exc.name + ".")):
            log.warning("handler package %s not found; no handlers loaded", package)
            return []
        raise
    names = sorted(info.name for info in pkgutil.iter_modules(pkg.__path__, package + "."))
    for name in names:
        importlib.import_module(name)
    return names


def make_worker_engine(url: str) -> Engine:
    """The worker's engine. On SQLite it waits up to 30 s for the write lock (default 5 s)."""
    if make_url(url).get_backend_name() == "sqlite":
        return make_engine(url, connect_args={"timeout": SQLITE_BUSY_TIMEOUT_S})
    return make_engine(url)


def default_context() -> WorkerContext:
    """The production context: real settings, the configured media store, reference data, SMTP
    when ``smtp_host`` is set (else the log notifier), the local date, and the daily schedule."""
    from reno_agents.media.factory import make_store
    from reno_agents.notify.smtp import SmtpNotifier
    from reno_agents.reference import load_reference

    settings = get_settings()
    notifier: Notifier = SmtpNotifier(settings) if settings.smtp_host else LogNotifier()
    return WorkerContext(
        settings=settings,
        store=make_store(settings),
        ref=load_reference(settings),
        notifier=notifier,
        today=partial(local_today, settings),
        schedule=True,
    )


def _record_failure(s: Session, job: Job, error: str, now: datetime, *, retry: bool) -> None:
    job_id, kind = job.id, job.kind
    try:
        fail(s, job, error, now, retry=retry)
        s.commit()
    except ClaimLost:
        s.rollback()
        log.warning("job id=%s kind=%s claim lost before its failure was recorded", job_id, kind)
        return
    log.info(
        "job id=%s kind=%s status=%s attempt=%d/%d",
        job_id,
        kind,
        job.status,
        job.attempts,
        job.max_attempts,
    )


def run_once(
    factory: sessionmaker[Session],
    ctx: WorkerContext,
    worker_id: str,
    now: Callable[[], datetime] = utcnow,
) -> bool:
    """One tick: schedule, send the outbox, then requeue stale jobs, claim one and run it.

    Returns whether a job was claimed. A failure of the schedule or outbox step is logged and
    does not stop the claim (SMTP being down never stops jobs).

    The handler runs inside a ``heartbeat``. Its writes and the ``done`` mark commit together.
    If the handler raises, its writes roll back and the job is failed with backoff. An unknown
    kind fails without retry. If the claim went stale meanwhile (another worker re-claimed the
    job), everything rolls back.
    """
    if ctx.schedule:
        _step("schedule", lambda: _schedule(factory, ctx, now()))
    _step(
        "outbox",
        lambda: send_outbox(
            factory, ctx.notifier, now=now(), settings=ctx.settings, pause=ctx.outbox_pause
        ),
    )

    with factory() as s:
        stale = requeue_stale(s, now(), ctx.settings.job_stale_after_s)
        s.commit()
        if stale:
            log.warning("requeued or failed %d stale job(s)", stale)

        job = claim_next(s, worker_id, now())
        if job is None:
            return False
        job_id, kind = job.id, job.kind
        log.info(
            "job id=%s kind=%s claimed by %s attempt=%d/%d",
            job_id,
            kind,
            worker_id,
            job.attempts,
            job.max_attempts,
        )

        handler = HANDLERS.get(kind)
        if handler is None:
            _record_failure(s, job, f"no handler registered for kind {kind!r}", now(), retry=False)
            return True

        # Everything that may hold the write lock stays inside the heartbeat, so the beat thread
        # is never left waiting on a lock when the block exits.
        with heartbeat(
            factory,
            job_id,
            ctx.settings.job_heartbeat_s,
            attempts=job.attempts,
            locked_by=job.locked_by,
            max_s=ctx.settings.job_stale_after_s * RUNTIME_FACTOR,
        ):
            try:
                handler(s, job, ctx)
                complete(s, job, now())
                s.commit()
            except ClaimLost:
                s.rollback()
                log.warning("job id=%s kind=%s claim lost; its writes were discarded", job_id, kind)
                return True
            except Exception as exc:
                s.rollback()
                log.warning("job id=%s kind=%s raised %s", job_id, kind, type(exc).__name__)
                # A unit over a cost limit is refused the same way every time: fail it at once.
                _record_failure(
                    s,
                    job,
                    f"{type(exc).__name__}: {exc}",
                    now(),
                    retry=not isinstance(exc, RunTooLarge),
                )
                return True

        log.info("job id=%s kind=%s status=done", job_id, kind)
        return True


def _step(name: str, fn: Callable[[], object]) -> None:
    """Run one tick step; a failure is logged (type only) and the tick goes on."""
    try:
        fn()
    except Exception as exc:
        log.error("worker %s step failed: %s", name, type(exc).__name__)


def _schedule(factory: sessionmaker[Session], ctx: WorkerContext, at: datetime) -> None:
    with factory() as s:
        job = maybe_enqueue_daily(s, now=at, settings=ctx.settings)
        s.commit()
        if job is not None:
            log.info("job id=%s kind=%s scheduled", job.id, job.kind)


def serve(
    factory: sessionmaker[Session],
    ctx: WorkerContext,
    worker_id: str,
    *,
    stop: threading.Event,
    idle_sleep_s: float = IDLE_SLEEP_S,
) -> None:
    """Run jobs until ``stop`` is set, sleeping ``idle_sleep_s`` when idle or after an error."""
    while not stop.is_set():
        try:
            ran = run_once(factory, ctx, worker_id)
        except Exception as exc:
            log.error("worker step failed: %s", type(exc).__name__)
            ran = False
        if not ran:
            stop.wait(idle_sleep_s)


def main() -> None:
    """Entry point for ``reno-worker``. SIGTERM/SIGINT stop it after the current job."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = get_settings()
        database_url = settings.effective_database_url
    except SettingsError as exc:  # names and reasons only: a value can be a secret
        raise SystemExit(f"reno-worker: settings: {exc}") from None
    load_handlers()
    ctx = default_context()
    engine = make_worker_engine(database_url)
    # Lazy transactions: a job's session stays open across model calls, and must not hold
    # SQLite's write lock (the web app's writes would time out) while it only reads.
    factory = make_session_factory(engine, lazy=True)
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    stop = threading.Event()

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("signal %d received; stopping after the current job", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    log.info("worker %s started; job kinds: %s", worker_id, ", ".join(sorted(HANDLERS)) or "none")
    try:
        serve(factory, ctx, worker_id, stop=stop)
    finally:
        engine.dispose()
        log.info("worker %s stopped", worker_id)
