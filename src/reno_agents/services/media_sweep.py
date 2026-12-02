"""The ``sweep_media`` job: delete stored files that no ``media``/``media_frames`` row names.

Files are written before their row commits, so a rolled-back upload or frame cache leaves its
file behind (TD-009). This deletes such orphans once they are older than ``ORPHAN_MIN_AGE``,
which leaves time for a transaction still in flight (a job that holds its frames or uploads
uncommitted for longer than that could lose them: handlers commit when they finish). Frame keys
carry a per-extraction folder, so a rolled-back run's files are never reused by a later one.
Task 5's scheduler enqueues it daily.

Only keys shaped like ours are ever touched (``{unit}/{media}.{ext}``,
``{unit}/frames/{media}/{run}/{n}.jpg`` and the local store's ``.tmp-`` leftovers), so a folder
or bucket that also holds other files keeps them.

It refuses to run when it would delete most of what it sees (see ``SweepRefused``): that
looks like the wrong or an empty database, not a pile of orphans.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.db.models import Job, Media, MediaFrame
from reno_agents.jobs.worker import WorkerContext, register
from reno_agents.media.store import ListableStore, MediaStore

log = logging.getLogger(__name__)

ORPHAN_MIN_AGE: Final = timedelta(hours=1)

_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OUR_KEY: Final = re.compile(
    rf"{_ID}/(?:{_ID}\.(?:jpg|png|mp4|mov)"
    rf"|frames/{_ID}/[0-9a-f]{{8}}/(?:\d{{6}}\.jpg|\.tmp-[A-Za-z0-9_]+)"
    rf"|\.tmp-[A-Za-z0-9_]+)"
)
_PRIMARY: Final = re.compile(rf"{_ID}/{_ID}\.(?:jpg|png|mp4|mov)")
# Safety guard, counted over primary media files only (frames pile up from failed runs and must
# stay cleanable): more unreferenced ones than this AND more than half of them means "something is
# wrong with the database the sweep was pointed at", not "lots of orphans".
GUARD_MIN_FILES: Final = 20
GUARD_MAX_SHARE: Final = 0.5


class SweepRefused(RuntimeError):
    """The sweep found too many unreferenced files to trust the database it read."""


def sweep_orphans(
    s: Session, store: MediaStore, *, now: datetime, min_age: timedelta = ORPHAN_MIN_AGE
) -> list[str]:
    """Delete our unreferenced files older than ``min_age``; returns the deleted keys.

    Only reads the database, so it holds no write lock while it talks to the store.
    """
    if not isinstance(store, ListableStore):
        log.warning("media sweep skipped: %s cannot list its files", type(store).__name__)
        return []
    referenced = set(s.scalars(select(Media.storage_key)))
    referenced.update(s.scalars(select(MediaFrame.storage_key)))
    ours = 0
    primary = 0
    primary_orphans = 0
    orphans: list[str] = []
    for obj in store.list_objects():
        if not _OUR_KEY.fullmatch(obj.key):
            continue
        ours += 1
        is_primary = _PRIMARY.fullmatch(obj.key) is not None
        primary += is_primary
        if obj.key not in referenced and now - obj.modified >= min_age:
            orphans.append(obj.key)
            primary_orphans += is_primary
    if primary_orphans > GUARD_MIN_FILES and primary_orphans > GUARD_MAX_SHARE * primary:
        raise SweepRefused(
            f"media sweep refused: {primary_orphans} of {primary} stored media files are "
            "unreferenced, which looks like the wrong database; nothing was deleted"
        )
    for key in orphans:
        store.delete(key)
        log.debug("media sweep deleted %s", key)
    log.info("media sweep deleted %d orphaned file(s) of %d", len(orphans), ours)
    return orphans


@register("sweep_media")
def sweep_media(s: Session, job: Job, ctx: WorkerContext) -> None:
    """Worker handler: sweep ``ctx.store``. The worker commits; this never writes."""
    sweep_orphans(s, ctx.store, now=datetime.now(UTC))
