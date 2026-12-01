"""``active_reference``: the active upload of each kind, else the CSV named in settings."""

import hashlib
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import ReferenceUpload
from reno_agents.reference import Reference, load_reference
from reno_agents.services import reference_admin
from reno_agents.services.reference_admin import active_reference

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
