"""The daily schedule, run by the worker on every tick (no APScheduler; plan decision).

``maybe_enqueue_daily`` enqueues the day's ``daily_run`` once the company's local time
(``settings.timezone``) reaches ``settings.daily_run_hour``, and ``sweep_media`` once per local
day. It is cheap (a few reads) and idempotent, so every worker can call it every tick. The
authenticated cron endpoint (Task 14) calls it too.

``daily_run`` is enqueued when, for the local date, there is no ``daily_summaries`` row, no
unfinished ``daily_run`` job (of any date), no ``daily_run`` for that date that finished within
``DAILY_RETRY_GAP_S`` and fewer than ``MAX_FAILED_DAILY_RUNS`` failed ones. So a run that was
refused its lock, or failed, is enqueued again later the same day (TD-015), without spinning a
new job every tick while another holder keeps the lock, and a bug can't spend model calls all day.

Two workers ticking at the same moment can both enqueue; the run's named lock and its summary row
make the second a no-op. Nothing here commits: the caller does.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import DailySummary, Job
from reno_agents.jobs.queue import UNFINISHED, enqueue
from reno_agents.timeutil import local_now

DAILY_KIND = "daily_run"
SWEEP_KIND = "sweep_media"
# A refused run waits for the other holder's lock (one hour at most), so retry four times an hour.
DAILY_RETRY_GAP_S = 15 * 60
# A run that fails for good (three attempts each) is tried again this many times a day, no more:
# a bug must not spend model calls all day.
MAX_FAILED_DAILY_RUNS = 3


def maybe_enqueue_daily(s: Session, *, now: datetime, settings: Settings) -> Job | None:
    """Enqueue today's ``daily_run`` (and ``sweep_media``) when due. Returns the new run job.

    ``now`` is timezone-aware; "today" and the hour are read in ``settings.timezone``. Returns
    ``None`` when it is too early, or the run is done, pending, or retried too recently.
    """
    local = local_now(settings, now=now)
    if local.hour < settings.daily_run_hour:
        return None
    run_date = local.date().isoformat()
    for_today = list(
        s.scalars(
            select(Job).where(
                Job.kind.in_((DAILY_KIND, SWEEP_KIND)),
                Job.payload["run_date"].as_string() == run_date,
            )
        )
    )

    if not any(j.kind == SWEEP_KIND for j in for_today):
        enqueue(s, SWEEP_KIND, payload={"run_date": run_date})

    if s.scalar(select(DailySummary.id).where(DailySummary.run_date == local.date())) is not None:
        return None
    if s.scalar(select(Job.id).where(Job.kind == DAILY_KIND, Job.status.in_(UNFINISHED)).limit(1)):
        return None
    if sum(1 for j in for_today if j.kind == DAILY_KIND and j.status == "failed") >= (
        MAX_FAILED_DAILY_RUNS
    ):
        return None
    retry_after = now - timedelta(seconds=DAILY_RETRY_GAP_S)
    if any(
        j.kind == DAILY_KIND and j.finished_at is not None and j.finished_at > retry_after
        for j in for_today
    ):
        return None
    return enqueue(s, DAILY_KIND, payload={"run_date": run_date})
