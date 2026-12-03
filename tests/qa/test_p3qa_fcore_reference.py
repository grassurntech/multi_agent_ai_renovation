"""P3 functional QA (core): reference uploads seen by a second process, rollback, and the CSV
fallback (Task 7).

Two session factories on one file database stand in for the web app and the worker.
"""

import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from reno_agents.config import Settings
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import User
from reno_agents.jobs.worker import WorkerContext
from reno_agents.media.store import LocalMediaStore
from reno_agents.notify.base import LogNotifier
from reno_agents.reference import load_reference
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


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    reference_admin.clear_cache()
    yield
    reference_admin.clear_cache()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        inventory_csv=SAMPLE / "inventory.csv",
        labor_csv=SAMPLE / "labor_rates.csv",
        tier_rules_path=REPO / "config" / "tier_rules.toml",
    )


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sessionmaker[Session], sessionmaker[Session]]]:
    url = f"sqlite:///{tmp_path / 'ref.sqlite3'}"
    web_engine, worker_engine = make_engine(url), make_engine(url)
    Base.metadata.create_all(web_engine)
    yield make_session_factory(web_engine), make_session_factory(worker_engine, lazy=True)
    web_engine.dispose()
    worker_engine.dispose()


def _admin(factory: sessionmaker[Session]) -> str:
    with factory() as s:
        u = User(email="admin@example.com", display_name="Admin", roles=["admin"])
        s.add(u)
        s.commit()
        return u.id


def _inventory(drop_last: int) -> str:
    lines = (SAMPLE / "inventory.csv").read_text(encoding="utf-8").splitlines(keepends=True)
    return "".join(lines[: len(lines) - drop_last])


def test_worker_sees_upload_and_rollback_without_restart(
    db: tuple[sessionmaker[Session], sessionmaker[Session]], settings: Settings, tmp_path: Path
) -> None:
    web, work = db
    admin_id = _admin(web)
    base = load_reference(settings)
    ctx = WorkerContext(
        settings=settings, store=LocalMediaStore(tmp_path / "m"), ref=base,
        notifier=LogNotifier(), today=lambda: TODAY,
    )  # fmt: skip
    full = len(base.catalog.active(TODAY))

    with web() as s:
        assert (
            upload_reference(
                s, "inventory", _inventory(1), actor_id=admin_id, settings=settings
            ).errors
            == []
        )
        s.commit()
    with work() as s:
        assert len(ctx.reference(s).catalog.active(TODAY)) == full - 1
    with web() as s:
        assert (
            upload_reference(
                s, "inventory", _inventory(2), actor_id=admin_id, settings=settings
            ).errors
            == []
        )
        s.commit()
    with work() as s:
        assert len(ctx.reference(s).catalog.active(TODAY)) == full - 2

    with web() as s:
        first = reference_history(s, "inventory")[-1]
        activate_upload(s, first.id, actor_id=admin_id, settings=settings)
        s.commit()
    with work() as s:
        assert len(ctx.reference(s).catalog.active(TODAY)) == full - 1
        assert ctx.reference(s).labor is base.labor  # labor still from the start-up reference


def test_uncommitted_upload_is_invisible_to_the_worker(
    db: tuple[sessionmaker[Session], sessionmaker[Session]], settings: Settings
) -> None:
    web, work = db
    admin_id = _admin(web)
    base = load_reference(settings)
    with web() as s:
        upload_reference(s, "inventory", _inventory(3), actor_id=admin_id, settings=settings)
        with work() as w:
            assert active_reference(w, settings, base=base) is base
        s.rollback()
    with web() as s:
        assert reference_history(s, "inventory") == []


def test_upload_and_history_need_valid_kind(
    db: tuple[sessionmaker[Session], sessionmaker[Session]], settings: Settings
) -> None:
    web, _ = db
    admin_id = _admin(web)
    with web() as s:
        with pytest.raises(ValueError, match="kind"):
            upload_reference(s, "tier_rules", "x", actor_id=admin_id, settings=settings)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="kind"):
            reference_history(s, "nope")  # type: ignore[arg-type]
        result = upload_reference(s, "labor", "", actor_id=admin_id, settings=settings)
        assert result.errors and reference_history(s, "labor") == []


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-FCORE-4: with both kinds uploaded, active_reference still loads the settings "
    "CSVs as the fallback and fails when they are absent (a fork that keeps prices only in the DB)",
)
def test_uploads_of_both_kinds_do_not_need_the_settings_csvs(
    db: tuple[sessionmaker[Session], sessionmaker[Session]], settings: Settings, tmp_path: Path
) -> None:
    web, _ = db
    admin_id = _admin(web)
    with web() as s:
        upload_reference(s, "inventory", _inventory(0), actor_id=admin_id, settings=settings)
        upload_reference(
            s, "labor", (SAMPLE / "labor_rates.csv").read_text(encoding="utf-8"),
            actor_id=admin_id, settings=settings,
        )  # fmt: skip
        s.commit()
    # The adopter guide says to keep real prices out of git and use the upload instead.
    no_csv = settings.model_copy(
        update={"inventory_csv": tmp_path / "gone.csv", "labor_csv": tmp_path / "gone2.csv"}
    )
    with web() as s:
        ref = active_reference(s, no_csv)
    assert len(ref.catalog.active(TODAY)) > 0 and ref.labor
