"""Media fixtures: a store in a temp folder, settings pointing at it, and fixture files."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.models import Media, Unit
from reno_agents.media.intake import ingest_file
from reno_agents.media.store import LocalMediaStore

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "media"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "make_test_media", REPO / "scripts" / "make_test_media.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _video(name: str, factory: pytest.TempPathFactory) -> Path:
    """A committed video fixture, else generated into a temp folder (needs ffmpeg)."""
    committed = FIXTURES / name
    if committed.exists():
        return committed
    path = factory.mktemp("video") / name
    _load_script().VIDEO_FIXTURES[name](path)
    return path


@pytest.fixture(scope="session")
def video_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """3 s, 160x120 MP4 with ISO6709 location tags."""
    return _video("video_gps.mp4", tmp_path_factory)


@pytest.fixture(scope="session")
def mov_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """3 s, 160x120 QuickTime MOV with a ``©xyz`` location atom."""
    return _video("video_gps.mov", tmp_path_factory)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(media_root=tmp_path / "media")


@pytest.fixture
def store(settings: Settings) -> LocalMediaStore:
    return LocalMediaStore(settings.media_root)


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def sample_photo(
    session: Session, store: LocalMediaStore, unit: Unit, settings: Settings
) -> Media:
    return ingest_file(
        session,
        store,
        unit_id=unit.id,
        filename="kitchen.jpg",
        data=fixture_bytes("photo_gps.jpg"),
        phase="before",
        room="Kitchen",
        uploader_id=None,
        settings=settings,
    )
