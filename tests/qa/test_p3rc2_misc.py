"""P3RC2: the issue-row purge, a busy database during an upload, and the lock-timeout mapping."""

import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from qa_volume import repo_settings, room_photo
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Issue, IssueEvidence, Media, ScopeLine, Unit
from reno_agents.domain.enums import Severity, Tier
from reno_agents.media.intake import ingest_file
from reno_agents.media.store import LocalMediaStore
from reno_agents.services import assessment
from reno_agents.web.errors import _is_lock_timeout


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _issue(unit_id: str, n: int, *, removed: bool) -> Issue:
    return Issue(
        unit_id=unit_id, room="Kitchen", category="paint", description=f"issue {n}",
        severity=Severity.MINOR.value, confidence=0.9, source="assessor", removed=removed,
    )  # fmt: skip


def test_the_purge_keeps_live_rows_rows_with_scope_lines_and_other_units(
    tmp_path: Path,
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'purge.sqlite3'}")  # foreign keys on
    Base.metadata.create_all(engine)
    cap = assessment.MAX_ISSUE_ROWS_PER_UNIT
    with make_session_factory(engine)() as s:
        mine, other = Unit(code="U-A", label="a"), Unit(code="U-B", label="b")
        s.add_all([mine, other])
        s.flush()
        media = Media(
            unit_id=mine.id, phase="before", kind="photo", mime="image/jpeg", storage_key="k",
            sha256="0" * 64, bytes=1,
        )  # fmt: skip
        s.add(media)
        rows = [_issue(mine.id, n, removed=True) for n in range(cap)]
        theirs = [_issue(other.id, n, removed=True) for n in range(cap)]
        s.add_all(rows + theirs)
        s.flush()
        s.add_all(IssueEvidence(issue_id=i.id, media_id=media.id) for i in rows)
        oldest = sorted(rows, key=lambda i: (i.created_at, i.id))[:3]
        for i in oldest:  # the three first in line for deletion carry scope lines
            s.add(
                ScopeLine(
                    unit_id=mine.id,
                    issue_id=i.id,
                    tier=Tier.MEDIUM.value,
                    description="d",
                    task_code="L-PNT-WALL",
                    substitution_group="PAINT-INT-WALL",
                    primary_sku="PNT-002",
                    fallback_skus=[],
                    measured_qty=Decimal("1"),
                    qty_unit="sq_ft",
                    purchase_qty=1,
                    materials=Decimal("1"),
                    labor=Decimal("1"),
                    total=Decimal("2"),
                    procurement_needed=False,
                    flags=[],
                    included=True,
                    is_change_request=False,
                    status="proposed",
                )  # fmt: skip
            )
        s.commit()
        left = assessment._purge_removed(s, mine.id, 5)
        s.commit()
        assert left == cap - 5
        for i in oldest:
            assert s.get(Issue, i.id) is not None
        count = select(func.count()).select_from(Issue)
        assert s.scalar(count.where(Issue.unit_id == other.id)) == cap
        assert s.scalar(select(func.count()).select_from(IssueEvidence)) == cap - 5
        assert s.scalar(select(func.count()).select_from(Media)) == 1
        assert not s.connection().exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    engine.dispose()


def test_an_upload_that_times_out_on_the_write_lock_leaves_no_stored_file(
    tmp_path: Path,
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'busy.sqlite3'}", connect_args={"timeout": 0.2})
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine, lazy=True)
    settings = repo_settings(media_root=tmp_path / "media")
    store = LocalMediaStore(settings.media_root)
    with factory() as s:
        unit = Unit(code="U-BUSY", label="a")
        s.add(unit)
        s.commit()
        unit_id = unit.id
    blocker = engine.connect()
    blocker.begin()  # another writer holds the lock
    try:
        with factory() as s, pytest.raises(OperationalError) as caught:
            ingest_file(
                s, store, unit_id=unit_id, filename="a.jpg", data=room_photo(1, (32, 24)),
                phase="before", room="Kitchen", uploader_id=None, settings=settings,
            )  # fmt: skip
    finally:
        blocker.rollback()
        blocker.close()
        engine.dispose()
    assert _is_lock_timeout(caught.value)  # the web app answers 503 "try again"
    left = [p.name for p in Path(settings.media_root).rglob("*") if p.is_file()]
    assert not left, left


@pytest.mark.parametrize(
    ("message", "busy"),
    [
        ("database is locked", True),
        ("database table is locked: media", True),
        ("no such table: media", False),
        ("disk I/O error", False),
        ("attempt to write a readonly database", False),
        ("database or disk is full", False),
    ],
)
def test_only_lock_timeouts_become_busy(message: str, busy: bool) -> None:
    # The SQL text mentions a lock; only the driver's own message may count.
    exc = OperationalError("select 'database is locked'", {}, Exception(message))
    assert _is_lock_timeout(exc) is busy
