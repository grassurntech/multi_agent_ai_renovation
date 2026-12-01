"""``active_reference``: the active upload of each kind, else the CSV named in settings."""

import hashlib
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import ReferenceUpload, User
from reno_agents.inventory.loader import MAX_ERRORS, load_inventory
from reno_agents.reference import Reference, load_reference
from reno_agents.services import reference_admin
from reno_agents.services.reference_admin import (
    activate_upload,
    active_reference,
    reference_history,
    upload_reference,
)

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "data" / "sample"
TODAY = date(2026, 12, 1)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    reference_admin.clear_cache()


def _count(ref: Reference) -> int:
    return len(ref.catalog.active(TODAY))


def _upload(s: Session, kind: str, content: str, *, active: bool = True) -> ReferenceUpload:
    row = ReferenceUpload(
        kind=kind, content=content, sha256=hashlib.sha256(content.encode()).hexdigest(),
        row_count=content.count("\n") - 1, active=active,
    )  # fmt: skip
    s.add(row)
    s.flush()
    return row


def _inventory_with_one_item_less() -> str:
    lines = (SAMPLE / "inventory.csv").read_text(encoding="utf-8").splitlines(keepends=True)
    return "".join(lines[:-1])


def test_no_uploads_reads_the_settings_csv(session: Session, settings: Settings) -> None:
    ref = active_reference(session, settings)
    expected = load_reference(settings)
    assert ref.labor == expected.labor
    assert _count(ref) == _count(expected)


def test_active_inventory_upload_replaces_the_csv(session: Session, settings: Settings) -> None:
    full = _count(load_reference(settings))
    _upload(session, "inventory", _inventory_with_one_item_less())
    ref = active_reference(session, settings)
    assert _count(ref) == full - 1
    assert ref.labor == load_reference(settings).labor  # labor still from the CSV


def test_inactive_upload_is_ignored(session: Session, settings: Settings) -> None:
    full = _count(load_reference(settings))
    _upload(session, "inventory", _inventory_with_one_item_less(), active=False)
    assert _count(active_reference(session, settings)) == full


def test_active_labor_upload_replaces_the_csv(session: Session, settings: Settings) -> None:
    text = (SAMPLE / "labor_rates.csv").read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    _upload(session, "labor", "".join(lines[:-1]))
    assert len(active_reference(session, settings).labor) == len(load_reference(settings).labor) - 1


def test_cached_by_active_upload_ids(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = reference_admin.load_inventory

    def counting(text: str, *, currency: str):  # type: ignore[no-untyped-def]
        calls.append(text)
        return real(text, currency=currency)

    monkeypatch.setattr(reference_admin, "load_inventory", counting)
    first = _upload(session, "inventory", _inventory_with_one_item_less())
    a = active_reference(session, settings)
    b = active_reference(session, settings)
    assert a is b and len(calls) == 1  # parsed once while the same upload is active

    first.active = False
    session.flush()
    _upload(session, "inventory", (SAMPLE / "inventory.csv").read_text(encoding="utf-8"))
    c = active_reference(session, settings)
    assert c is not a and len(calls) == 2  # a new active upload takes effect without a restart


def test_base_reference_used_when_given(session: Session, settings: Settings) -> None:
    base = load_reference(settings)
    assert active_reference(session, settings, base=base) is base


def test_broken_upload_raises(session: Session, settings: Settings) -> None:
    from reno_agents.reference import ReferenceError

    _upload(session, "inventory", "not,a,valid,inventory\n1,2,3,4\n")
    with pytest.raises(ReferenceError):
        active_reference(session, settings)


def test_broken_upload_parsed_once_then_error_cached(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reno_agents.reference import ReferenceError

    calls: list[str] = []
    real = reference_admin.load_inventory

    def counting(text: str, *, currency: str):  # type: ignore[no-untyped-def]
        calls.append(text)
        return real(text, currency=currency)

    monkeypatch.setattr(reference_admin, "load_inventory", counting)
    _upload(session, "inventory", "not,a,valid,inventory\n1,2,3,4\n")
    for _ in range(3):
        with pytest.raises(ReferenceError):
            active_reference(session, settings)
    assert len(calls) == 1


def test_caches_are_bounded(session: Session, settings: Settings) -> None:
    content = (SAMPLE / "inventory.csv").read_text(encoding="utf-8")
    previous = None
    for i in range(reference_admin.CACHE_SIZE + 4):
        if previous is not None:
            previous.active = False
            session.flush()
        previous = _upload(session, "inventory", content + "\n" * (i % 2))
        active_reference(session, settings)
    assert len(reference_admin._catalogs) <= reference_admin.CACHE_SIZE
    assert len(reference_admin._combined) <= reference_admin.CACHE_SIZE


def test_each_raise_of_a_cached_error_is_a_fresh_exception(
    session: Session, settings: Settings
) -> None:
    from reno_agents.reference import ReferenceError

    _upload(session, "inventory", "not,a,valid,inventory\n1,2,3,4\n")
    seen = []
    for _ in range(2):
        with pytest.raises(ReferenceError) as exc:
            active_reference(session, settings)
        seen.append(exc.value)
    assert seen[0] is not seen[1]
    assert seen[0].errors == seen[1].errors


# --- The upload side (Task 7) ---------------------------------------------------------------
def _user(s: Session, email: str, roles: list[str], *, active: bool = True) -> User:
    u = User(email=email, display_name=email.split("@")[0], roles=roles, active=active)
    s.add(u)
    s.flush()
    return u


@pytest.fixture
def admin(session: Session) -> User:
    return _user(session, "admin@example.com", ["admin"])


def _inventory() -> str:
    return (SAMPLE / "inventory.csv").read_text(encoding="utf-8")


def _labor() -> str:
    return (SAMPLE / "labor_rates.csv").read_text(encoding="utf-8")


def _rows_in(text: str) -> int:
    return len(load_inventory(text, currency="USD").items)


def _active_rows(s: Session, kind: str) -> list[ReferenceUpload]:
    return list(
        s.scalars(
            select(ReferenceUpload).where(
                ReferenceUpload.kind == kind, ReferenceUpload.active.is_(True)
            )
        )
    )


def _all_rows(s: Session) -> list[ReferenceUpload]:
    return list(s.scalars(select(ReferenceUpload)))


def test_upload_replaces_active_and_worker_sees_it(
    session: Session, settings: Settings, admin: User
) -> None:
    base = load_reference(settings)  # what the worker loaded at start-up
    full = _count(base)
    assert active_reference(session, settings, base=base) is base

    first = upload_reference(
        session, "inventory", _inventory_with_one_item_less(), actor_id=admin.id, settings=settings
    )
    assert first.ok and len(first.items) == _rows_in(_inventory()) - 1
    assert _count(active_reference(session, settings, base=base)) == full - 1

    lines = _inventory().splitlines(keepends=True)
    second = upload_reference(
        session, "inventory", "".join(lines[:-2]), actor_id=admin.id, settings=settings
    )
    assert second.ok
    # The next read (no restart, no cache clear) sees the newest upload; one row is active.
    assert _count(active_reference(session, settings, base=base)) == full - 2
    active = _active_rows(session, "inventory")
    assert len(active) == 1 and active[0].row_count == _rows_in(_inventory()) - 2
    assert active[0].uploaded_by == admin.id
    assert active[0].sha256 == hashlib.sha256("".join(lines[:-2]).encode()).hexdigest()
    assert len(_all_rows(session)) == 2


def test_worker_context_sees_an_upload_without_restart(
    session: Session, settings: Settings, admin: User, tmp_path: Path
) -> None:
    from reno_agents.jobs.worker import WorkerContext
    from reno_agents.media.store import LocalMediaStore
    from reno_agents.notify.base import LogNotifier

    base = load_reference(settings)
    ctx = WorkerContext(
        settings=settings, store=LocalMediaStore(tmp_path), ref=base, notifier=LogNotifier(),
        today=lambda: TODAY,
    )  # fmt: skip
    assert ctx.reference(session) is base
    upload_reference(
        session, "inventory", _inventory_with_one_item_less(), actor_id=admin.id, settings=settings
    )
    assert _count(ctx.reference(session)) == _count(base) - 1


def test_nul_in_an_unchecked_column_refused(
    session: Session, settings: Settings, admin: User
) -> None:
    lines = _inventory().splitlines(keepends=True)
    lines[0] = lines[0].rstrip("\n") + ",notes\n"
    lines[1] = lines[1].rstrip("\n") + ",a\x00b\n"
    result = upload_reference(
        session, "inventory", "".join(lines), actor_id=admin.id, settings=settings
    )
    assert not result.ok and "NUL" in result.errors[0].message
    assert _all_rows(session) == []


def test_labor_upload_replaces_labor_only(
    session: Session, settings: Settings, admin: User
) -> None:
    lines = _labor().splitlines(keepends=True)
    result = upload_reference(
        session, "labor", "".join(lines[:-1]), actor_id=admin.id, settings=settings
    )
    assert result.ok
    ref = active_reference(session, settings)
    assert len(ref.labor) == len(load_reference(settings).labor) - 1
    assert _count(ref) == _count(load_reference(settings))


def test_bad_upload_changes_nothing_and_lists_rows(
    session: Session, settings: Settings, admin: User
) -> None:
    good = upload_reference(
        session, "inventory", _inventory_with_one_item_less(), actor_id=admin.id, settings=settings
    )
    assert good.ok
    before = active_reference(session, settings)

    lines = _inventory().splitlines(keepends=True)
    lines[1] = lines[1].replace("28.00", "twenty")
    lines[4] = lines[4].replace(",Y,", ",maybe,")
    bad = upload_reference(
        session, "inventory", "".join(lines), actor_id=admin.id, settings=settings
    )

    assert not bad.ok
    assert [(e.row, e.field) for e in bad.errors] == [(2, "unit_cost"), (5, "approved")]
    assert len(_all_rows(session)) == 1  # nothing stored
    assert active_reference(session, settings) is before


def test_bad_upload_errors_capped(session: Session, settings: Settings, admin: User) -> None:
    lines = _inventory().splitlines(keepends=True)
    row = lines[1].replace("28.00", "x").replace(",350,", ",y,")
    text = lines[0] + "".join(row.replace("PNT-001", f"BAD-{i}") for i in range(MAX_ERRORS + 50))
    bad = upload_reference(session, "inventory", text, actor_id=admin.id, settings=settings)
    assert not bad.ok and len(bad.errors) <= MAX_ERRORS
    assert _all_rows(session) == []


def test_header_only_upload_refused(session: Session, settings: Settings, admin: User) -> None:
    header = _inventory().splitlines(keepends=True)[0]
    result = upload_reference(session, "inventory", header, actor_id=admin.id, settings=settings)
    assert not result.ok and result.errors[0].row == 1
    assert _all_rows(session) == []


def test_oversized_upload_refused(session: Session, settings: Settings, admin: User) -> None:
    text = _inventory() + " " * reference_admin.MAX_UPLOAD_BYTES
    result = upload_reference(session, "inventory", text, actor_id=admin.id, settings=settings)
    assert not result.ok and "MB" in result.errors[0].message
    assert _all_rows(session) == []


def test_upload_with_wrong_currency_refused(
    session: Session, settings: Settings, admin: User
) -> None:
    eur = settings.model_copy(update={"currency": "EUR"})
    result = upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=eur)
    assert not result.ok and _all_rows(session) == []


def test_unknown_kind_refused(session: Session, settings: Settings, admin: User) -> None:
    with pytest.raises(ValueError):
        upload_reference(session, "tier_rules", "x", actor_id=admin.id, settings=settings)  # type: ignore[arg-type]


@pytest.mark.parametrize("who", ["pm", "inactive_admin", "unknown"])
def test_only_an_active_admin_can_upload_or_activate(
    session: Session, settings: Settings, admin: User, who: str
) -> None:
    actor_id = {
        "pm": lambda: _user(session, "pm@example.com", ["pm"]).id,
        "inactive_admin": lambda: _user(session, "old@example.com", ["admin"], active=False).id,
        "unknown": lambda: "no-such-user",
    }[who]()
    with pytest.raises(PermissionError):
        upload_reference(session, "inventory", _inventory(), actor_id=actor_id, settings=settings)
    assert _all_rows(session) == []

    upload_reference(
        session, "inventory", _inventory_with_one_item_less(), actor_id=admin.id, settings=settings
    )
    upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=settings)
    older = reference_history(session, "inventory")[-1]
    with pytest.raises(PermissionError):
        activate_upload(session, older.id, actor_id=actor_id, settings=settings)
    assert not older.active


def test_rollback_to_previous_upload(session: Session, settings: Settings, admin: User) -> None:
    full = _count(load_reference(settings))
    upload_reference(
        session, "inventory", _inventory_with_one_item_less(), actor_id=admin.id, settings=settings
    )
    upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=settings)
    assert _count(active_reference(session, settings)) == full

    history = reference_history(session, "inventory")
    rows = _rows_in(_inventory())
    assert [h.row_count for h in history] == [rows, rows - 1]  # newest first
    assert [h.active for h in history] == [True, False]

    activate_upload(session, history[1].id, actor_id=admin.id, settings=settings)
    assert _count(active_reference(session, settings)) == full - 1
    assert [h.active for h in reference_history(session, "inventory")] == [False, True]

    activate_upload(session, history[0].id, actor_id=admin.id, settings=settings)  # and forward
    assert _count(active_reference(session, settings)) == full


def test_activating_the_active_upload_is_a_no_op(
    session: Session, settings: Settings, admin: User
) -> None:
    upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=settings)
    (row,) = reference_history(session, "inventory")
    activate_upload(session, row.id, actor_id=admin.id, settings=settings)
    assert [r.id for r in _active_rows(session, "inventory")] == [row.id]


def test_activate_unknown_upload_is_lookup_error(
    session: Session, settings: Settings, admin: User
) -> None:
    with pytest.raises(LookupError):
        activate_upload(session, "no-such-upload", actor_id=admin.id, settings=settings)


def test_activate_refuses_an_upload_that_no_longer_loads(
    session: Session, settings: Settings, admin: User
) -> None:
    # The currency setting changed since the upload: activating it would break every read.
    upload_reference(
        session, "inventory", _inventory_with_one_item_less(), actor_id=admin.id, settings=settings
    )
    upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=settings)
    older = reference_history(session, "inventory")[-1]
    eur = settings.model_copy(update={"currency": "EUR"})
    with pytest.raises(ValueError):
        activate_upload(session, older.id, actor_id=admin.id, settings=eur)
    assert not older.active
    assert len(_active_rows(session, "inventory")) == 1


def test_history_is_per_kind(session: Session, settings: Settings, admin: User) -> None:
    upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=settings)
    upload_reference(session, "labor", _labor(), actor_id=admin.id, settings=settings)
    assert [h.kind for h in reference_history(session, "inventory")] == ["inventory"]
    assert [h.kind for h in reference_history(session, "labor")] == ["labor"]
    with pytest.raises(ValueError):
        reference_history(session, "other")  # type: ignore[arg-type]


def test_activate_across_kinds_keeps_one_active_each(
    session: Session, settings: Settings, admin: User
) -> None:
    upload_reference(session, "inventory", _inventory(), actor_id=admin.id, settings=settings)
    upload_reference(session, "labor", _labor(), actor_id=admin.id, settings=settings)
    upload_reference(session, "labor", _labor(), actor_id=admin.id, settings=settings)
    older_labor = reference_history(session, "labor")[-1]
    activate_upload(session, older_labor.id, actor_id=admin.id, settings=settings)
    assert len(_active_rows(session, "inventory")) == 1
    assert [r.id for r in _active_rows(session, "labor")] == [older_labor.id]
