"""Inventory and labor-rate reference data managed in the database (read side).

An admin upload (``reference_uploads``) replaces the CSV named in settings for its kind. Both the
web app and the worker read through ``active_reference``, so an upload takes effect on the next
request or job, without a restart. Task 7 adds the upload functions.
"""

import threading

from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import ReferenceUpload
from reno_agents.inventory.catalog import Catalog
from reno_agents.inventory.loader import load_inventory, load_labor_rates
from reno_agents.inventory.schema import LaborRate
from reno_agents.reference import Reference, ReferenceError, load_reference

KINDS = ("inventory", "labor")

_lock = threading.Lock()
# Parsed uploads by row id (rows are never edited), and the combined reference by
# (inventory upload id, labor upload id, base reference identity).
_catalogs: dict[str, Catalog] = {}
_labor: dict[str, dict[str, LaborRate]] = {}
_combined: dict[tuple[str | None, str | None, int], tuple[Reference, Reference]] = {}
_from_settings: dict[tuple[object, ...], Reference] = {}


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
        cached = _from_settings.get(key)
    if cached is None:
        cached = load_reference(settings)
        with _lock:
            _from_settings[key] = cached
    return cached


def _active_ids(s: Session) -> dict[str, str]:
    rows = s.execute(
        select(ReferenceUpload.kind, ReferenceUpload.id).where(ReferenceUpload.active.is_(True))
    ).all()
    return {kind: upload_id for kind, upload_id in rows if kind in KINDS}


def _catalog(s: Session, upload_id: str, currency: str) -> Catalog:
    with _lock:
        cached = _catalogs.get(upload_id)
    if cached is not None:
        return cached
    row = s.get(ReferenceUpload, upload_id)
    assert row is not None
    result = load_inventory(row.content, currency=currency)
    if result.errors:
        raise ReferenceError(result.errors, [])
    catalog = Catalog(result.items)
    with _lock:
        _catalogs[upload_id] = catalog
    return catalog


def _labor_rates(s: Session, upload_id: str, currency: str) -> dict[str, LaborRate]:
    with _lock:
        cached = _labor.get(upload_id)
    if cached is not None:
        return cached
    row = s.get(ReferenceUpload, upload_id)
    assert row is not None
    result = load_labor_rates(row.content, currency=currency)
    if result.errors:
        raise ReferenceError([], result.errors)
    rates = {rate.task_code: rate for rate in result.items}
    with _lock:
        _labor[upload_id] = rates
    return rates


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
        hit = _combined.get(key)
    if hit is not None and hit[1] is fallback:
        return hit[0]
    combined = Reference(
        catalog=_catalog(s, inv_id, settings.currency) if inv_id else fallback.catalog,
        labor=_labor_rates(s, labor_id, settings.currency) if labor_id else fallback.labor,
        tier_rules=fallback.tier_rules,
    )
    with _lock:
        _combined[key] = (combined, fallback)
    return combined
