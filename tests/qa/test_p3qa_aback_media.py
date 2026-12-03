"""Phase 3 adversarial QA (backend): media stores, the orphan sweep, frame cache, ffmpeg args.

Attacks: storage-key traversal (``../``, absolute, encoded, NUL, backslash), symlinks inside
``media_root``, the sweep deleting files it must keep, a GCS copy cached while the object is
replaced, an unbounded GCS temp cache, cached frame rows whose files were swept, and ffmpeg
argument injection through file names (argument-list review: ffmpeg is not installed here).
"""

import io
import os
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from reno_agents.config import Settings
from reno_agents.db.base import new_id
from reno_agents.db.models import Media, MediaFrame, Unit
from reno_agents.media import adapter as adapter_mod
from reno_agents.media import video as video_mod
from reno_agents.media.gcs import GcsMediaStore, check_key
from reno_agents.media.store import LocalMediaStore
from reno_agents.services.media_sweep import SweepRefused, sweep_orphans

CANARY = b"CANARY-7f3a"
OLD = timedelta(hours=2)


@pytest.fixture(autouse=True)
def _no_reno_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("RENO_"):
            monkeypatch.delenv(name)


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="JPEG")
    return buf.getvalue()


# --- local store: keys never escape the root (held) ---------------------------------------------

TRAVERSAL_KEYS = [
    "../outside.txt",
    "a/../../outside.txt",
    "/etc/passwd",
    "//etc/passwd",
    ".",
    "",
    "a/..",
    "a\x00b",
]


@pytest.mark.parametrize("key", TRAVERSAL_KEYS)
def test_local_store_refuses_keys_outside_the_root(tmp_path: Path, key: str) -> None:
    root = tmp_path / "media"
    (tmp_path / "outside.txt").write_bytes(CANARY)
    store = LocalMediaStore(root)
    for op in (
        lambda: store.get(key),
        lambda: store.put(key, b"x"),
        lambda: store.delete(key),
        lambda: store.local_path(key),
    ):
        with pytest.raises(ValueError):
            op()
    assert (tmp_path / "outside.txt").read_bytes() == CANARY


@pytest.mark.parametrize("key", ["%2e%2e/outside.txt", "..%2foutside.txt", "a\\..\\..\\x"])
def test_encoded_or_backslash_keys_stay_inside_the_root(tmp_path: Path, key: str) -> None:
    root = tmp_path / "media"
    store = LocalMediaStore(root)
    store.put(key, b"x")
    assert store.local_path(key).resolve().is_relative_to(root.resolve())


def test_symlink_inside_root_cannot_reach_outside(tmp_path: Path) -> None:
    root = tmp_path / "media"
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "s.jpg").write_bytes(CANARY)
    root.mkdir()
    (root / "u").symlink_to(secret_dir, target_is_directory=True)
    (root / "f.jpg").symlink_to(secret_dir / "s.jpg")
    store = LocalMediaStore(root)
    for key in ("u/s.jpg", "f.jpg"):
        with pytest.raises(ValueError):
            store.get(key)
        with pytest.raises(ValueError):
            store.delete(key)
        with pytest.raises(ValueError):
            store.put(key, b"overwritten")
    assert (secret_dir / "s.jpg").read_bytes() == CANARY
    listed = {o.key for o in store.list_objects()}
    assert listed == set()  # links are never listed, so the sweep can't touch their targets


# --- the orphan sweep (held) ----------------------------------------------------------------


def _age(store: LocalMediaStore, key: str, by: timedelta) -> None:
    path = store.local_path(key)
    t = (datetime.now(UTC) - by).timestamp()
    os.utime(path, (t, t))


def test_sweep_keeps_referenced_young_and_foreign_files(session: Session, tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "media")
    unit = Unit(code="U-SW-1", label="sweep")
    session.add(unit)
    session.flush()
    media_id = new_id()
    kept = f"{unit.id}/{media_id}.jpg"
    frame_key = f"{unit.id}/frames/{media_id}/0123abcd/000010.jpg"
    session.add(
        Media(
            id=media_id, unit_id=unit.id, phase="before", room=None, kind="video",
            mime="video/mp4", storage_key=kept, sha256="0" * 64, bytes=3,
        )
    )  # fmt: skip
    session.flush()
    session.add(MediaFrame(media_id=media_id, ts_s=Decimal("1.0"), storage_key=frame_key))
    session.flush()
    orphan = f"{unit.id}/{new_id()}.jpg"
    young = f"{unit.id}/{new_id()}.png"
    foreign = f"{unit.id}/notes.txt"
    upper = f"{unit.id}/{new_id().upper()}.jpg"
    thumb = f"{unit.id}/thumbs/{media_id}-480.jpg"
    for key in (kept, frame_key, orphan, young, foreign, upper, thumb):
        store.put(key, b"x")
    for key in (kept, frame_key, orphan, foreign, upper, thumb):
        _age(store, key, OLD)
    deleted = sweep_orphans(session, store, now=datetime.now(UTC))
    assert deleted == [orphan]
    for key in (kept, frame_key, young, foreign, upper, thumb):
        assert store.local_path(key).exists(), key


def test_sweep_refuses_when_pointed_at_an_empty_database(session: Session, tmp_path: Path) -> None:
    store = LocalMediaStore(tmp_path / "media")
    unit_id = new_id()
    keys = [f"{unit_id}/{new_id()}.jpg" for _ in range(30)]
    for key in keys:
        store.put(key, b"x")
        _age(store, key, OLD)
    with pytest.raises(SweepRefused):
        sweep_orphans(session, store, now=datetime.now(UTC))
    assert all(store.local_path(k).exists() for k in keys)


# --- a fake GCS bucket ----------------------------------------------------------------------


class NotFound(Exception):
    code = 404


@dataclass
class Bucket:
    objects: dict[str, bytes] = field(default_factory=dict)
    # Set by a test: the next download pauses after reading the bytes, until released.
    pause_after_read: threading.Event | None = None
    paused: threading.Event = field(default_factory=threading.Event)

    def blob(self, name: str) -> "Blob":
        return Blob(self, name)

    def list_blobs(self) -> Iterator[Any]:
        return iter(())


@dataclass
class Blob:
    bucket: Bucket
    name: str

    def upload_from_string(self, data: bytes, content_type: str | None = None) -> None:
        self.bucket.objects[self.name] = bytes(data)

    def upload_from_filename(self, filename: str, content_type: str | None = None) -> None:
        self.bucket.objects[self.name] = Path(filename).read_bytes()

    def download_as_bytes(self) -> bytes:
        try:
            return self.bucket.objects[self.name]
        except KeyError:
            raise NotFound(self.name) from None

    def download_to_filename(self, filename: str) -> None:
        data = self.download_as_bytes()
        gate = self.bucket.pause_after_read
        if gate is not None:
            self.bucket.pause_after_read = None
            self.bucket.paused.set()
            gate.wait(5)
        Path(filename).write_bytes(data)

    def delete(self) -> None:
        self.bucket.objects.pop(self.name)


@dataclass
class Client:
    the_bucket: Bucket = field(default_factory=Bucket)

    def bucket(self, name: str) -> Bucket:
        return self.the_bucket


@pytest.mark.parametrize(
    "key",
    ["", "/a", "a//b", "a/./b", "a/../b", "..", "a\\b", "a\x00b", "a\nb", "a/", "a\x7fb"],
)
def test_gcs_refuses_unsafe_keys(tmp_path: Path, key: str) -> None:
    store = GcsMediaStore("b", Client(), cache_dir=tmp_path / "cache")
    for op in (
        lambda: store.put(key, b"x"),
        lambda: store.get(key),
        lambda: store.local_path(key),
        lambda: store.delete(key),
    ):
        with pytest.raises(ValueError):
            op()


def test_gcs_cache_files_stay_in_the_cache_dir(tmp_path: Path) -> None:
    client = Client()
    store = GcsMediaStore("b", client, cache_dir=tmp_path / "cache")
    key = "u/" + "x" * 50 + ".mp4;rm -rf ~"
    check_key(key)
    store.put(key, b"data")
    path = store.local_path(key)
    assert path.resolve().is_relative_to((tmp_path / "cache").resolve())
    assert path.read_bytes() == b"data"


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-7: a GCS copy downloaded while the object is replaced is cached after "
    "put() forgot the key, so the old bytes are served for the life of the process",
)
def test_gcs_put_during_download_never_leaves_stale_copy(tmp_path: Path) -> None:
    client = Client()
    store = GcsMediaStore("b", client, cache_dir=tmp_path / "cache")
    key = "u/thumbs/m-480.jpg"
    store.put(key, b"old")
    release = threading.Event()
    client.the_bucket.pause_after_read = release
    reader = threading.Thread(target=store.local_path, args=(key,))
    reader.start()
    assert client.the_bucket.paused.wait(5)
    store.put(key, b"new")  # e.g. a re-generated thumbnail
    release.set()
    reader.join(5)
    assert store.local_path(key).read_bytes() == b"new"


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-7: the GCS temp cache has no hard bound: within the 600 s grace every "
    "downloaded copy is kept, whatever cache_max_bytes says (disk exhaustion)",
)
def test_gcs_cache_respects_its_size_cap(tmp_path: Path) -> None:
    client = Client()
    store = GcsMediaStore("b", client, cache_dir=tmp_path / "cache", cache_max_bytes=10_000)
    for i in range(20):
        client.the_bucket.objects[f"u/{i}.mp4"] = b"v" * 2_000
        store.local_path(f"u/{i}.mp4")
    on_disk = sum(p.stat().st_size for p in (tmp_path / "cache").iterdir())
    assert on_disk <= 10_000 * 2  # soft is fine; 4x over the cap is not


# --- frame cache vs the sweep ---------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="P3QA-ABACK-8: cached media_frames rows whose files are gone (swept while the "
    "extracting job ran > 1 h) are trusted forever: every later model job fails",
)
def test_frames_whose_files_were_swept_are_rebuilt(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalMediaStore(tmp_path / "media")
    unit = Unit(code="U-FR-1", label="frames")
    session.add(unit)
    session.flush()
    media_id = new_id()
    key = f"{unit.id}/{media_id}.mp4"
    store.put(key, b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)
    session.add(
        Media(
            id=media_id, unit_id=unit.id, phase="before", room="Kitchen", kind="video",
            mime="video/mp4", storage_key=key, sha256="1" * 64, bytes=80,
            duration_s=Decimal("6"),
        )
    )  # fmt: skip
    session.flush()
    # Rows committed by the job, files deleted by the sweep meanwhile.
    for n in (0, 30):
        session.add(
            MediaFrame(
                media_id=media_id,
                ts_s=Decimal(n) / 10,
                storage_key=f"{unit.id}/frames/{media_id}/deadbeef/{n:06d}.jpg",
            )
        )
    session.flush()

    def fake_extract(path: Path, times: Any, out: Path, max_px: int, deadline: Any) -> Any:
        frame = out / "f.jpg"
        frame.write_bytes(_jpeg())
        return [(0.0, frame)]

    monkeypatch.setattr(adapter_mod, "scene_change_times", lambda *a, **kw: [])
    monkeypatch.setattr(adapter_mod, "extract_frames", fake_extract)
    settings = Settings(video_mode="frames")
    m = session.get(Media, media_id)
    assert m is not None
    parts, refs = adapter_mod.media_parts(session, store, [m], model="m", settings=settings)
    assert refs


# --- ffmpeg argument lists (review; no ffmpeg needed) -------------------------------------------


@pytest.mark.parametrize("name", ["-i x.mp4", "-f lavfi.mp4", "a;rm -rf ~.mov", "file:..|x.mp4"])
def test_ffmpeg_never_sees_a_relative_or_option_like_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], timeout: float = 0) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

    monkeypatch.setattr(video_mod, "_run", fake_run)
    monkeypatch.chdir(tmp_path)
    src = Path(name)
    src.write_bytes(b"x")
    dst = Path("out-" + name)
    video_mod.strip_video_metadata(src, dst, codec="h264")
    video_mod.scene_change_times(src, 0.4)
    video_mod._grab_frame(src, 1.0, "scale=10:10", tmp_path / "f.jpg", timeout=1)
    for args in calls:
        assert args[0] == "ffmpeg"
        i = args.index("-i")
        assert args[i - 4 : i] == ["-protocol_whitelist", "file", "-f", args[i - 1]]
        assert args[i + 1].startswith("/")
        # Every other token naming one of our files is absolute too.
        for token in args:
            if name in token:
                assert token.startswith("/"), token
