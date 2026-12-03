"""P3RC3: the upload count limit: races, stray files, and what a full phase leaves behind."""

import io
import os
import sqlite3
import threading
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from qa_volume import qa_unit, repo_settings
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from reno_agents.db.base import LAZY, SQLITE_BEGIN, Base, make_engine, make_session_factory
from reno_agents.db.models import Media, Unit
from reno_agents.domain.lifecycle import GuardFailed
from reno_agents.media import MediaRejected
from reno_agents.media.intake import ingest_file
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.coordination import mark_work_complete


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _png(n: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (n % 256, (n // 256) % 256, 90)).save(buf, format="PNG")
    return buf.getvalue()


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def _db(tmp_path: Path, timeout: float = 30.0) -> tuple[Any, Any, str]:
    engine = make_engine(f"sqlite:///{tmp_path / 'u.sqlite3'}", connect_args={"timeout": timeout})
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        u = Unit(code="U-1", label="u")
        s.add(u)
        s.commit()
        return engine, factory, u.id


def _upload(factory: Any, store: Any, unit_id: str, data: bytes, settings: Any) -> None:
    with factory() as s:  # as web/routes/uploads._ingest does: a lazy transaction per file
        s.connection(execution_options={SQLITE_BEGIN: LAZY})
        ingest_file(
            s, store, unit_id=unit_id, filename="f.png", data=data, phase="after",
            room="Kitchen", uploader_id=None, settings=settings,
        )  # fmt: skip
        s.commit()


@pytest.mark.parametrize("attempt", range(5))
def test_a_storm_into_the_last_slots_keeps_the_cap_and_leaves_no_stray_file(
    tmp_path: Path, attempt: int
) -> None:
    engine, factory, unit_id = _db(tmp_path)
    settings = repo_settings(media_root=tmp_path / "media", max_media_per_unit_phase=3)
    store = LocalMediaStore(settings.media_root)
    payloads = [_png(i % 6) for i in range(24)]  # six different files, each sent four times
    gate = threading.Barrier(len(payloads))
    outcome: list[str] = []

    def go(data: bytes) -> None:
        gate.wait()
        try:
            _upload(factory, store, unit_id, data, settings)
            outcome.append("ok")
        except MediaRejected:
            outcome.append("refused")
        except Exception as exc:  # noqa: BLE001
            outcome.append(type(exc).__name__)

    threads = [threading.Thread(target=go, args=(d,)) for d in payloads]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    with factory() as s:
        rows = list(s.scalars(select(Media)))
    engine.dispose()
    assert set(outcome) <= {"ok", "refused"}, outcome
    assert len(rows) == 3
    assert outcome.count("ok") == 12  # every copy of the three stored files
    assert len(_files(settings.media_root)) == 3


def test_a_write_lock_that_never_comes_leaves_no_stray_file(tmp_path: Path) -> None:
    engine, factory, unit_id = _db(tmp_path, timeout=0.2)
    settings = repo_settings(media_root=tmp_path / "media")
    store = LocalMediaStore(settings.media_root)
    blocker = sqlite3.connect(tmp_path / "u.sqlite3", isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(OperationalError):
            _upload(factory, store, unit_id, _png(1), settings)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
        engine.dispose()
    assert _files(settings.media_root) == []


@pytest.mark.xfail(
    strict=True,
    reason="P3RC3-3: the per-phase count is shared by all rooms and media cannot be deleted: a "
    "full 'after' phase of one room leaves a unit that can never be marked complete",
)
def test_after_photos_of_one_room_cannot_use_up_every_other_rooms_evidence_slots(
    session: Session, tmp_path: Path
) -> None:
    """Default limit of 200. Two ordinary uploads of 100 after photos, all tagged one room."""
    built = qa_unit(session, tmp_path, 0)
    built.unit.stage, built.unit.completed_on = "in_progress", None
    session.flush()
    for i in range(200):
        ingest_file(
            session, built.store, unit_id=built.unit.id, filename=f"{i}.png", data=_png(i),
            phase="after", room="Exterior", uploader_id=None, settings=built.settings,
        )  # fmt: skip
    refused = []
    for n, issue in enumerate(built.issues):
        try:
            ingest_file(
                session, built.store, unit_id=built.unit.id, filename="r.png", data=_png(1000 + n),
                phase="after", room=issue.room, uploader_id=None, settings=built.settings,
            )  # fmt: skip
        except MediaRejected as exc:
            refused.append(exc.reason)
    try:
        mark_work_complete(session, built.unit.id, pm_id=built.unit.pm_user_id, today=date.today())
    except GuardFailed as exc:
        pytest.fail(f"{len(refused)} room photos refused; completion impossible: {exc}")


def test_tiny_labor_rows_are_undercounted_by_the_reference_upload_bound() -> None:
    """Measurement: the estimate adds ``category`` but the Planner prints ``trade``."""
    from reno_agents.services.reference_admin import PLANNER_REFERENCE_MAX_CHARS, _planner_chars

    rows: list[Any] = []
    while True:
        r = SimpleNamespace(
            task_code=f"T{len(rows)}", task_name="n", category="c", unit="each", trade="electrical"
        )
        if _planner_chars("labor", [*rows, r]) > PLANNER_REFERENCE_MAX_CHARS:
            break
        rows.append(r)
    actual = len(
        "\n".join(f"TASK {r.task_code} | {r.trade} | {r.unit} | {r.task_name}" for r in rows)
    )
    print(f"{len(rows)} labor rows pass the upload check; the Planner section is {actual} chars")
    assert actual > PLANNER_REFERENCE_MAX_CHARS
