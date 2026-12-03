"""A re-sent file at the file limit is a duplicate, even when its twin lands mid-upload."""

import io
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from qa_volume import repo_settings
from sqlalchemy import func, select

from reno_agents.db.base import Base, make_engine, make_session_factory
from reno_agents.db.models import Media, Unit
from reno_agents.media import MediaRejected, intake
from reno_agents.media.store import LocalMediaStore


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)
    yield


def _png(n: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (n, 40, 90)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize(("twin", "refused"), [(1, False), (2, True)], ids=["same", "different"])
def test_the_limit_reached_between_the_two_early_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, twin: int, refused: bool
) -> None:
    """Another upload takes the last slot after this one looked for its own bytes and before it
    counted. If it stored the same bytes, this one is a duplicate; if not, it is refused."""
    engine = make_engine(f"sqlite:///{tmp_path / 'u.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine, lazy=True)
    settings = repo_settings(media_root=tmp_path / "media", max_media_per_unit_phase=1)
    store = LocalMediaStore(settings.media_root)
    with factory() as s:
        unit = Unit(code="U-1", label="u")
        s.add(unit)
        s.commit()
        unit_id = unit.id

    def upload(data: bytes) -> Any:
        with factory() as s:
            got = intake.ingest_file(
                s, store, unit_id=unit_id, filename="f.png", data=data, phase="after",
                room="Kitchen", uploader_id=None, settings=settings,
            )  # fmt: skip
            s.commit()
            return got.id

    check = intake._check_can_add
    other: list[str] = []

    def check_after_the_other_upload(*args: Any, **kwargs: Any) -> None:
        if not kwargs["lock"] and not other:
            monkeypatch.setattr(intake, "_check_can_add", check)
            other.append(upload(_png(twin)))
        check(*args, **kwargs)

    monkeypatch.setattr(intake, "_check_can_add", check_after_the_other_upload)
    if refused:
        with pytest.raises(MediaRejected):
            upload(_png(1))
    else:
        assert upload(_png(1)) == other[0]
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Media)) == 1
    assert len([p for p in settings.media_root.rglob("*") if p.is_file()]) == 1
    engine.dispose()
