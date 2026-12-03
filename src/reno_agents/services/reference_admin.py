"""Inventory and labor-rate reference data managed in the database.

An admin upload (``reference_uploads``) replaces the CSV named in settings for its kind. Both the
web app and the worker read through ``active_reference``, so an upload takes effect on the next
request or job, without a restart.

Write side: ``upload_reference`` stores a file only if it loads without a single row error, and
makes it the active one; ``activate_upload`` rolls back (or forward) to an earlier upload;
``reference_history`` lists them. An upload's content is never edited; only ``active`` changes.
"""

import hashlib
import logging
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeVar, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from reno_agents.config import Settings
from reno_agents.db.models import ReferenceUpload, User
from reno_agents.inventory.catalog import Catalog
from reno_agents.inventory.loader import load_inventory, load_labor_rates
from reno_agents.inventory.schema import LaborRate, LoadResult, RowError
from reno_agents.reference import Reference, ReferenceError, load_reference

Kind = Literal["inventory", "labor"]
KINDS: tuple[Kind, ...] = get_args(Kind)
CACHE_SIZE = 8  # entries per cache; old uploads fall out
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # the admin form's limit too (Task 11)
HISTORY_LIMIT = 50
ADMIN = "admin"

log = logging.getLogger(__name__)

K = TypeVar("K")
V = TypeVar("V")


class _Lru(OrderedDict[K, V]):
    def get_fresh(self, key: K) -> V | None:
        if key not in self:
            return None
        self.move_to_end(key)
        return self[key]

    def put(self, key: K, value: V) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > CACHE_SIZE:
            self.popitem(last=False)


@dataclass(frozen=True)
class _Broken:
    inventory_errors: tuple[RowError, ...]
    labor_errors: tuple[RowError, ...]

    def error(self) -> ReferenceError:
        return ReferenceError(list(self.inventory_errors), list(self.labor_errors))


_lock = threading.Lock()
# Parsed uploads by row id (rows are never edited). A broken upload's row errors are cached too,
# so it isn't re-parsed on every request; a fresh ReferenceError is raised each time (re-raising
# one cached exception would keep every caller's frames alive on its traceback). The combined
# reference is keyed by (inventory upload id, labor upload id, base reference identity).
_catalogs: _Lru[str, Catalog | _Broken] = _Lru()
_labor: _Lru[str, dict[str, LaborRate] | _Broken] = _Lru()
_combined: _Lru[tuple[str | None, str | None, int], tuple[Reference, Reference]] = _Lru()
_from_settings: _Lru[tuple[object, ...], Reference] = _Lru()


def clear_cache() -> None:
    """Forget every cached reference (tests, or after editing a CSV on disk)."""
    with _lock:
        _catalogs.clear()
        _labor.clear()
        _combined.clear()
        _from_settings.clear()


def _settings_reference(settings: Settings) -> Reference:
    key = (
        settings.resolve(settings.inventory_csv),
        settings.resolve(settings.labor_csv),
        settings.resolve(settings.tier_rules_path),
        settings.currency,
    )
    with _lock:
        cached = _from_settings.get_fresh(key)
    if cached is None:
        cached = load_reference(settings)
        with _lock:
            _from_settings.put(key, cached)
    return cached


def _active_ids(s: Session) -> dict[str, str]:
    rows = s.execute(
        select(ReferenceUpload.kind, ReferenceUpload.id).where(ReferenceUpload.active.is_(True))
    ).all()
    return {kind: upload_id for kind, upload_id in rows if kind in KINDS}


def _catalog(s: Session, upload_id: str, currency: str) -> Catalog:
    with _lock:
        cached = _catalogs.get_fresh(upload_id)
    if cached is None:
        row = s.get(ReferenceUpload, upload_id)
        assert row is not None
        result = load_inventory(row.content, currency=currency)
        cached = _Broken(tuple(result.errors), ()) if result.errors else Catalog(result.items)
        with _lock:
            _catalogs.put(upload_id, cached)
    if isinstance(cached, _Broken):
        raise cached.error()
    return cached


def _labor_rates(s: Session, upload_id: str, currency: str) -> dict[str, LaborRate]:
    with _lock:
        cached = _labor.get_fresh(upload_id)
    if cached is None:
        row = s.get(ReferenceUpload, upload_id)
        assert row is not None
        result = load_labor_rates(row.content, currency=currency)
        cached = (
            _Broken((), tuple(result.errors))
            if result.errors
            else {rate.task_code: rate for rate in result.items}
        )
        with _lock:
            _labor.put(upload_id, cached)
    if isinstance(cached, _Broken):
        raise cached.error()
    return cached


def active_reference(s: Session, settings: Settings, *, base: Reference | None = None) -> Reference:
    """The reference data in force: the active upload of each kind, else the settings CSV.

    ``base`` is the reference to use where no upload is active (the worker passes the one it
    loaded at start-up); without it the settings CSVs are loaded once and cached. Tier rules
    always come from the base. Raises ``ReferenceError`` if an active upload doesn't parse.
    """
    fallback = base if base is not None else _settings_reference(settings)
    ids = _active_ids(s)
    inv_id, labor_id = ids.get("inventory"), ids.get("labor")
    if inv_id is None and labor_id is None:
        return fallback
    key = (inv_id, labor_id, id(fallback))
    with _lock:
        hit = _combined.get_fresh(key)
    if hit is not None and hit[1] is fallback:
        return hit[0]
    combined = Reference(
        catalog=_catalog(s, inv_id, settings.currency) if inv_id else fallback.catalog,
        labor=_labor_rates(s, labor_id, settings.currency) if labor_id else fallback.labor,
        tier_rules=fallback.tier_rules,
    )
    with _lock:
        _combined.put(key, (combined, fallback))
    return combined


# --- Write side -------------------------------------------------------------------------------
def _check_kind(kind: str) -> Kind:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    return kind


def _require_admin(s: Session, actor_id: str) -> None:
    actor = s.get(User, actor_id)
    if actor is None or not actor.active or ADMIN not in (actor.roles or []):
        raise PermissionError("only an active admin can change reference data")


def _load(kind: Kind, text: str, currency: str) -> LoadResult[Any]:
    if kind == "inventory":
        return load_inventory(text, currency=currency)
    return load_labor_rates(text, currency=currency)


def _refused(message: str) -> LoadResult[Any]:
    return LoadResult([], [RowError(1, None, message)])


def _validate(kind: Kind, text: str, currency: str) -> tuple[LoadResult[Any], bytes | None]:
    """The load result and the UTF-8 bytes; the bytes are ``None`` when the file is refused."""
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        return _refused("the file is not valid UTF-8 text"), None
    if len(data) > MAX_UPLOAD_BYTES:
        return _refused(f"the file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"), None
    if "\x00" in text:  # also outside the known columns, which are stored but not checked
        return _refused("the file contains a NUL character; save it again as CSV"), None
    result = _load(kind, text, currency)
    if result.errors:
        return result, None
    if not result.items:
        return _refused("the file has no rows; nothing would be left to plan with"), None
    size = _planner_chars(kind, result.items)
    if size > PLANNER_REFERENCE_MAX_CHARS:
        return _refused(
            f"the planner could not read this much reference data ({size:,} characters of "
            f"{'groups' if kind == 'inventory' else 'tasks'}; the limit is "
            f"{PLANNER_REFERENCE_MAX_CHARS:,}): remove rows or merge groups"
        ), None
    return result, data


# The Planner is sent every substitution group and labor task by name (agents/planner.py), next to
# up to 200 issues, in a request capped at PLANNER_MAX_CHARS. A reference file that alone takes more
# than this share would make every plan fail, so it is refused at upload instead.
PLANNER_REFERENCE_MAX_CHARS = 30_000  # per file: two files and 200 issues still fit


def _planner_chars(kind: Kind, items: Sequence[Any]) -> int:
    """About how many characters these rows add to the Planner's request."""
    if kind == "inventory":
        groups = {i.substitution_group: i for i in items}
        return sum(
            len(g) + len(i.category) + len(i.subcategory) + len(i.coverage_unit) + 40
            for g, i in groups.items()
        )
    return sum(
        len(r.task_code) + len(r.task_name) + len(r.category) + len(r.unit) + 12 for r in items
    )


def _deactivate(s: Session, kind: Kind) -> None:
    for row in s.scalars(
        select(ReferenceUpload).where(
            ReferenceUpload.kind == kind, ReferenceUpload.active.is_(True)
        )
    ):
        row.active = False
    s.flush()  # before the new row is marked active: one active row per kind (partial index)


def upload_reference(
    s: Session, kind: Kind, text: str, *, actor_id: str, settings: Settings
) -> LoadResult[Any]:
    """Validate ``text`` with the loaders; if it loads cleanly, store it as the active upload.

    On success the previous active upload of ``kind`` is deactivated in the same transaction, and
    the next ``active_reference`` call (web or worker) sees the new data. On any row error nothing
    is stored and the result lists the errors (at most ``MAX_ERRORS``). Admin only
    (``PermissionError``); an unknown ``kind`` is a ``ValueError``. Two admins uploading at once:
    one commit fails on the one-active-per-kind index (``IntegrityError``, a 409 in the web app).
    """
    kind = _check_kind(kind)
    _require_admin(s, actor_id)
    result, data = _validate(kind, text, settings.currency)
    if data is None:
        return result
    _deactivate(s, kind)
    row = ReferenceUpload(
        kind=kind,
        content=text,
        sha256=hashlib.sha256(data).hexdigest(),
        row_count=len(result.items),
        uploaded_by=actor_id,
        active=True,
    )
    s.add(row)
    s.flush()
    log.info("reference upload %s (%s, %d rows) by user %s", row.id, kind, row.row_count, actor_id)
    return result


def reference_history(
    s: Session, kind: Kind, *, limit: int = HISTORY_LIMIT
) -> list[ReferenceUpload]:
    """Uploads of ``kind``, newest first (at most ``limit``).

    ``content`` is deferred: read it only while the session is open. No role check here (the
    plan's signature has no actor); the admin route checks the role.
    """
    kind = _check_kind(kind)
    return list(
        s.scalars(
            select(ReferenceUpload)
            .options(defer(ReferenceUpload.content))
            .where(ReferenceUpload.kind == kind)
            .order_by(ReferenceUpload.created_at.desc(), ReferenceUpload.id.desc())
            .limit(limit)
        )
    )


def activate_upload(s: Session, upload_id: str, *, actor_id: str, settings: Settings) -> None:
    """Make an earlier upload the active one of its kind (a rollback, or forward again).

    Admin only (``PermissionError``); an unknown id is a ``LookupError``. The upload is loaded
    again with the current settings first: if it no longer loads (say the currency changed), it
    is not activated (``ValueError``), because an active upload that doesn't load breaks every
    read. Activating the active upload does nothing.
    """
    _require_admin(s, actor_id)
    row = s.get(ReferenceUpload, upload_id)
    if row is None or row.kind not in KINDS:
        raise LookupError("no such upload")
    if row.active:
        return
    kind = _check_kind(row.kind)
    result, data = _validate(kind, row.content, settings.currency)
    if data is None:
        raise ValueError(
            f"this upload no longer loads with the current settings ({len(result.errors)} "
            "row errors); upload a corrected file instead"
        )
    _deactivate(s, kind)
    row.active = True
    s.flush()
    # No activated_by column (migration 0003 is fixed); the log is the record for now.
    log.info("reference upload %s (%s) activated by user %s", row.id, kind, actor_id)
