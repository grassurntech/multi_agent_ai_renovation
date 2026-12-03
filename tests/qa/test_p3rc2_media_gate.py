"""P3RC2: the shared batch bound (uploads and QA), attacked with room layouts and file sizes.

Videos need no ffmpeg here: the two ffmpeg calls intake makes are replaced by a file copy and a
fixed probe. Everything else (type detection, size limits, the upload gate, QA's pre-check and
planner) is the product's own code with the default limits. The model is a ``FakeLlm``.
"""

import contextlib
import json
import os
import shutil
import threading
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import FakeLlm
from qa_volume import qa_unit, repo_settings, room_photo
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from reno_agents.agents import qa as qa_agent
from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Media, Unit
from reno_agents.domain.errors import RunTooLarge
from reno_agents.media import MB, MediaRejected, intake
from reno_agents.media.intake import ingest_file, ingest_many
from reno_agents.media.store import LocalMediaStore
from reno_agents.reference import load_reference
from reno_agents.services import qa_review
from reno_agents.services.assessment import check_run_size
from reno_agents.services.qa_review import run_qa


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


@pytest.fixture
def no_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(intake, "strip_video_metadata", lambda src, dst: shutil.copyfile(src, dst))
    monkeypatch.setattr(
        intake, "probe", lambda path: SimpleNamespace(width=640, height=480, duration_s=Decimal(20))
    )


def _mp4(size: int, tag: int = 0) -> bytes:
    head = b"\x00\x00\x00\x18ftypisom" + tag.to_bytes(4, "big")
    return head + b"\0" * (size - len(head))


def _all_good(built: Any) -> str:
    return json.dumps(
        {
            "lines": [
                {"line_id": ln.id, "verdict": "done_as_specified", "note": ""} for ln in built.lines
            ],
            "photos": [
                {"issue_id": i.id, "resolved_as_planned": True, "note": ""} for i in built.issues
            ],
            "summary": "ok",
        }
    )


def test_a_unit_the_gate_accepted_is_not_refused_by_qa_when_rooms_have_no_rows(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_ffmpeg: None
) -> None:
    """Default limits (20 files, 15 MB per batch), native video, gemini QA model. 160 ordinary
    before photos of a room nobody raised an issue in, and one 14 MB after clip with no room."""
    # Changed with the fix: the byte-based upload bound this test compared against is gone; uploads
    # are limited by count only and the batch backstop (400) sits above anything they allow.
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="auto")
    settings = built.settings
    assert (settings.batch_max_items, settings.batch_max_mb, settings.max_batches_per_run) == (
        20,
        15,
        400,
    )
    photos = [(f"b{i}.jpg", room_photo(500 + i), "Bath 2") for i in range(160)]
    for chunk in (photos[:80], photos[80:]):  # at most 100 files per upload
        got = ingest_many(
            session, built.store, unit_id=built.unit.id, files=chunk, phase="before",
            uploader_id=None, settings=settings,
        )  # fmt: skip
        assert len(got.stored) == 80, got.rejected[:2]
    ingest_file(
        session, built.store, unit_id=built.unit.id, filename="walk.mp4", data=_mp4(14 * MB),
        phase="after", room=None, uploader_id=None, settings=settings,
    )  # fmt: skip
    session.flush()

    held = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    check_run_size([m for m in held if m.phase == "before"], settings)  # so is the assessor

    fake = FakeLlm([_all_good(built)] * 200)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    try:
        run_qa(session, built.store, built.unit.id, settings=settings, ref=load_reference(settings))
    except RunTooLarge as exc:
        pytest.fail(f"{len(held)} files were accepted at upload, QA refused: {exc}")


def test_a_rooms_only_after_file_unreadable_from_the_start_is_not_judged_done(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new refusal fires only when a file vanishes between the two passes. The job retry
    that follows runs the sizing pass again, which skips the file: the same situation then goes
    through, and the room with no after evidence reaches the model with before photos only."""
    built = qa_unit(
        session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native", batch_max_items=2
    )
    media = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    for m in media:
        if m.phase == "after" and m.room == "Kitchen":
            built.store.delete(m.storage_key)
    fake = FakeLlm([_all_good(built)] * 20)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    try:
        report = run_qa(
            session,
            built.store,
            built.unit.id,
            settings=built.settings,
            ref=load_reference(built.settings),
        )
    except (ValueError, MediaRejected):
        return
    kitchen = next(
        ln for ln, i in zip(built.lines, built.issues, strict=True) if i.room == "Kitchen"
    )
    row = next(v for v in report.line_verdicts if v["line_id"] == kitchen.id)
    assert row["verdict"] != "done_as_specified", (report.result, row)


def test_a_rooms_after_file_vanishing_between_passes_is_noticed_at_default_limits(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = qa_unit(session, tmp_path, 12, qa_model="gemini-qa-test", video_mode="native")
    media = list(session.scalars(select(Media).where(Media.unit_id == built.unit.id)))
    gone = [m for m in media if m.phase == "after" and m.room == "Kitchen"]
    fake = FakeLlm([_all_good(built)] * 20)
    monkeypatch.setattr(qa_agent, "build_model", lambda name: fake)
    real = qa_review._media
    calls = {"n": 0}

    def wrapped(s: Session, st: Any, items: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == len(media) + 1:  # the first read after the sizing pass
            for m in gone:
                st.delete(m.storage_key)
        return real(s, st, items, **kw)

    monkeypatch.setattr(qa_review, "_media", wrapped)
    # Changed with the fix (it expected a ValueError): "noticed" now means code marks every line of
    # the room as not verifiable, which keeps the unit workable instead of failing the run.
    report = run_qa(
        session, built.store, built.unit.id, settings=built.settings,
        ref=load_reference(built.settings),
    )  # fmt: skip
    rooms = {i.id: i.room for i in built.issues}
    kitchen = {ln.id for ln in built.lines if rooms[ln.issue_id] == "Kitchen"}
    verdicts = {v["line_id"]: v["verdict"] for v in report.line_verdicts}
    assert kitchen and all(verdicts[i] == "not_verifiable" for i in kitchen), verdicts


def test_before_media_alone_cannot_use_up_the_room_needed_for_after_evidence(
    tmp_path: Path, session: Session, unit: Unit, no_ffmpeg: None
) -> None:
    """Default limits scaled down (3 batches of 1 MB). Three before clips, each over the batch
    size, are accepted. No after photo, however small, in any room, can then be added."""
    settings = repo_settings(batch_max_mb=1, max_batches_per_run=3, media_root=tmp_path / "m")
    store = LocalMediaStore(settings.media_root)
    for i in range(3):
        ingest_file(
            session, store, unit_id=unit.id, filename=f"b{i}.mp4", data=_mp4(MB + 100, i),
            phase="before", room="Kitchen", uploader_id=None, settings=settings,
        )  # fmt: skip
    refused: list[str] = []
    for room in ("Kitchen", "Bath 1", None):
        try:
            ingest_file(
                session, store, unit_id=unit.id, filename="a.jpg", data=room_photo(1, (32, 24)),
                phase="after", room=room, uploader_id=None, settings=settings,
            )  # fmt: skip
            return
        except MediaRejected as exc:
            refused.append(exc.reason)
    pytest.fail(f"no after photo can ever be added: {refused[0]}")


# --- concurrency on a real SQLite file ----------------------------------------------------------


def _file_db(tmp_path: Path, **overrides: Any) -> Any:
    eng = make_engine(f"sqlite:///{tmp_path / 'gate.sqlite3'}")
    Base.metadata.create_all(eng)
    factory = make_session_factory(eng, lazy=True)
    settings = repo_settings(media_root=tmp_path / "media", **overrides)
    store = LocalMediaStore(settings.media_root)
    with factory() as s:
        unit = Unit(code="U-RC2", label="a")
        s.add(unit)
        s.commit()
        return eng, factory, settings, store, unit.id


def _race(
    monkeypatch: pytest.MonkeyPatch,
    factory: Any,
    store: LocalMediaStore,
    settings: Any,
    unit_id: str,
    jobs: list[tuple[bytes, str, str | None]],
) -> list[str]:
    """Upload ``jobs`` (bytes, phase, room) together: all pass the unlocked check first."""
    barrier = threading.Barrier(len(jobs))
    real = intake._stored_key

    def together(*a: Any, **k: Any) -> Any:
        found = real(*a, **k)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=10)
        return found

    monkeypatch.setattr(intake, "_stored_key", together)
    results: list[str] = []

    def upload(data: bytes, phase: str, room: str | None) -> None:
        with factory() as s:
            try:
                ingest_file(
                    s, store, unit_id=unit_id, filename="r.jpg", data=data, phase=phase,
                    room=room, uploader_id=None, settings=settings,
                )  # fmt: skip
                s.commit()
                results.append("ok")
            except MediaRejected as exc:
                s.rollback()
                results.append(f"rejected: {exc.reason}")
            except Exception as exc:  # noqa: BLE001
                results.append(f"error: {type(exc).__name__}")

    threads = [threading.Thread(target=upload, args=j) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(90)
    return results


@pytest.mark.parametrize("attempt", range(5))
def test_racing_uploads_across_rooms_and_phases_cannot_pass_the_media_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attempt: int
) -> None:
    eng, factory, settings, store, unit_id = _file_db(tmp_path, max_media_per_unit_phase=3)
    rooms = ["Kitchen", "Bath 1", "Bath 2", "Living", "Entry", "Exterior", "Other", None]
    jobs = [
        (room_photo(i, (32 + i, 24)), ("before", "after")[i % 2], rooms[i % len(rooms)])
        for i in range(12)
    ]
    results = _race(monkeypatch, factory, store, settings, unit_id, jobs)
    with factory() as s:
        held = list(s.scalars(select(Media).where(Media.unit_id == unit_id)))
    eng.dispose()
    assert not [r for r in results if r.startswith("error")], results
    for phase in ("before", "after"):
        assert sum(m.phase == phase for m in held) == 3, results  # six tried, three fit
    files = [p for p in Path(settings.media_root).rglob("*") if p.is_file()]
    assert len(files) == len(held), "a refused upload left its stored file behind"


def test_the_same_file_sent_twice_at_once_into_the_last_slot_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, factory, settings, store, unit_id = _file_db(tmp_path, max_media_per_unit_phase=1)
    data = room_photo(7, (40, 30))
    results = _race(
        monkeypatch, factory, store, settings, unit_id, [(data, "before", "Kitchen")] * 2
    )
    with factory() as s:
        n = s.scalar(select(func.count()).select_from(Media))
    eng.dispose()
    assert n == 1
    assert results == ["ok", "ok"], results


# --- default limits, ordinary phone photos ------------------------------------------------------


def test_a_unit_with_phone_size_before_photos_can_still_take_after_photos(
    session: Session, unit: Unit
) -> None:
    """The real upload gate (``_check_can_add``) at default limits, 3.5 MB stored photos, six
    rooms. Only the stored sizes matter to the gate, so rows are added without files. (The model
    is sent a 1600 px copy of each, a small fraction of that.)"""
    settings = repo_settings()
    rooms = ["Kitchen", "Bath 1", "Bedroom 1", "Bedroom 2", "Living", "Entry"]
    size = int(3.5 * MB)

    def add(i: int, phase: str, room: str) -> bool:
        try:
            intake._check_can_add(session, unit.id, phase, settings, lock=False)
        except MediaRejected:
            return False
        session.add(
            Media(
                unit_id=unit.id, phase=phase, room=room, kind="photo", mime="image/jpeg",
                storage_key=f"k{phase}{i}", sha256=f"{phase}-{i}".rjust(64, "0"), bytes=size,
            )
        )  # fmt: skip
        session.flush()
        return True

    before = 0
    while before < 200 and add(before, "before", rooms[before % 6]):
        before += 1
    after = [add(i, "after", room) for i, room in enumerate(rooms)]
    assert all(after), f"{before} before photos accepted; after photos accepted per room: {after}"
