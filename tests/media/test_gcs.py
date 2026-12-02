"""``GcsMediaStore`` against an in-memory fake client, and ``make_store`` backend selection."""

import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from fake_gcs import FakeClient

from reno_agents.config import Settings
from reno_agents.media import factory
from reno_agents.media.gcs import GcsMediaStore
from reno_agents.media.store import LocalMediaStore, StoredObject

BUCKET = "example-media-bucket"  # placeholder: never a real bucket


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def gcs(client: FakeClient, tmp_path: Path) -> GcsMediaStore:
    return GcsMediaStore(BUCKET, client=client, cache_dir=tmp_path / "cache")


def test_gcs_store_put_get_delete_with_fake_client(gcs: GcsMediaStore, client: FakeClient) -> None:
    gcs.put("u1/m1.jpg", b"\xff\xd8\xffdata")
    assert client.bucket(BUCKET).objects["u1/m1.jpg"].data == b"\xff\xd8\xffdata"
    assert gcs.get("u1/m1.jpg") == b"\xff\xd8\xffdata"
    gcs.put("u1/m1.jpg", b"new")  # overwrite
    assert gcs.get("u1/m1.jpg") == b"new"
    gcs.delete("u1/m1.jpg")
    assert "u1/m1.jpg" not in client.bucket(BUCKET).objects


def test_gcs_get_of_missing_key_is_file_not_found(gcs: GcsMediaStore) -> None:
    """Same contract as the local store, so callers handle one exception type."""
    with pytest.raises(FileNotFoundError):
        gcs.get("u1/missing.jpg")
    with pytest.raises(FileNotFoundError):
        gcs.local_path("u1/missing.mp4")


def test_gcs_delete_of_missing_key_is_a_no_op(gcs: GcsMediaStore) -> None:
    gcs.delete("u1/never-stored.jpg")


def test_gcs_other_errors_are_not_hidden(client: FakeClient, tmp_path: Path) -> None:
    class Boom(Exception):
        code = 500

    class BrokenBlob:
        def delete(self) -> None:
            raise Boom("server error")

    class BrokenBucket:
        def blob(self, name: str) -> BrokenBlob:
            return BrokenBlob()

    class BrokenClient:
        def bucket(self, name: str) -> BrokenBucket:
            return BrokenBucket()

    store = GcsMediaStore(BUCKET, client=BrokenClient(), cache_dir=tmp_path)
    with pytest.raises(Boom):
        store.delete("u1/m.jpg")


@pytest.mark.parametrize(
    "key",
    ["../x", "a/../../x", "/etc/passwd", "", ".", "a//b", "a/./b", "a/..", "a\\b", "a\x00b",
     "a/\nb", "a/b\x7f"],
)  # fmt: skip
def test_gcs_key_traversal_rejected(gcs: GcsMediaStore, client: FakeClient, key: str) -> None:
    for call in (
        lambda: gcs.put(key, b"x"),
        lambda: gcs.get(key),
        lambda: gcs.local_path(key),
        lambda: gcs.delete(key),
    ):
        with pytest.raises(ValueError, match="invalid media key"):
            call()
    assert client.bucket(BUCKET).objects == {}


def test_gcs_local_path_downloads_once_and_keeps_suffix(
    gcs: GcsMediaStore, client: FakeClient, tmp_path: Path
) -> None:
    """ffmpeg needs a real file (and the container suffix picks its demuxer)."""
    gcs.put("u1/v1.mp4", b"video bytes")
    first = gcs.local_path("u1/v1.mp4")
    second = gcs.local_path("u1/v1.mp4")
    assert first == second and first.suffix == ".mp4"
    assert first.read_bytes() == b"video bytes"
    assert first.is_relative_to(tmp_path / "cache")
    assert client.bucket(BUCKET).downloads == 1


def test_gcs_put_and_delete_refresh_the_cached_copy(client: FakeClient, tmp_path: Path) -> None:
    gcs = GcsMediaStore(BUCKET, client=client, cache_dir=tmp_path, cache_grace_s=0)
    gcs.put("u1/v1.mov", b"one")
    path = gcs.local_path("u1/v1.mov")
    gcs.put("u1/v1.mov", b"two")
    assert gcs.local_path("u1/v1.mov").read_bytes() == b"two"  # never the stale copy
    gcs.delete("u1/v1.mov")
    with pytest.raises(FileNotFoundError):
        gcs.local_path("u1/v1.mov")
    assert not path.exists()  # replaced copies are removed once past the grace


def test_gcs_a_handed_out_path_survives_replacement_within_the_grace(
    client: FakeClient, tmp_path: Path
) -> None:
    """A reader (ffmpeg, a Range response) may still be opening the path it was given."""
    gcs = GcsMediaStore(BUCKET, client=client, cache_dir=tmp_path, cache_grace_s=3600)
    gcs.put("u1/v1.mp4", b"one")
    path = gcs.local_path("u1/v1.mp4")
    gcs.put("u1/v1.mp4", b"two")
    gcs.delete("u1/v1.mp4")
    assert path.read_bytes() == b"one"


def test_gcs_cache_evicts_least_recently_used_past_the_grace(
    client: FakeClient, tmp_path: Path
) -> None:
    store = GcsMediaStore(
        BUCKET, client=client, cache_dir=tmp_path, cache_max_bytes=10, cache_grace_s=0
    )
    for name in ("a", "b", "c"):
        store.put(f"u/{name}.mp4", b"12345")  # 5 bytes each
    a = store.local_path("u/a.mp4")
    b = store.local_path("u/b.mp4")
    store.local_path("u/a.mp4")  # a is now the most recent
    c = store.local_path("u/c.mp4")  # 15 bytes > 10: b goes
    assert a.exists() and c.exists() and not b.exists()


def test_gcs_cache_never_evicts_a_recently_handed_out_path(
    client: FakeClient, tmp_path: Path
) -> None:
    """The size cap is soft: a copy handed out within the grace stays, even over the cap."""
    store = GcsMediaStore(
        BUCKET, client=client, cache_dir=tmp_path, cache_max_bytes=1, cache_grace_s=3600
    )
    for name in ("a", "b"):
        store.put(f"u/{name}.mp4", b"12345")
    a, b = store.local_path("u/a.mp4"), store.local_path("u/b.mp4")
    assert a.exists() and b.exists()


def test_gcs_concurrent_callers_share_one_download(client: FakeClient, tmp_path: Path) -> None:
    import threading

    store = GcsMediaStore(BUCKET, client=client, cache_dir=tmp_path)
    store.put("u1/v1.mp4", b"video bytes")
    paths: list[Path] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        paths.append(store.local_path("u1/v1.mp4"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(paths)) == 1 and paths[0].read_bytes() == b"video bytes"
    assert client.bucket(BUCKET).downloads == 1


def test_gcs_list_objects(gcs: GcsMediaStore) -> None:
    gcs.put("u1/m1.jpg", b"x")
    gcs.put("u1/frames/m2/000010.jpg", b"y")
    listed = list(gcs.list_objects())
    assert [o.key for o in listed] == ["u1/frames/m2/000010.jpg", "u1/m1.jpg"]
    assert all(isinstance(o, StoredObject) and isinstance(o.modified, datetime) for o in listed)
    assert all(o.modified.tzinfo is not None for o in listed)


def test_gcs_module_imports_google_lazily() -> None:
    """Installing the app without the ``gcs`` extra must not break importing it."""
    code = (
        "import sys; import reno_agents.media.gcs, reno_agents.media.factory; "
        "assert 'google.cloud.storage' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


# --- make_store ----------------------------------------------------------------------------


def test_make_store_local(tmp_path: Path) -> None:
    store = factory.make_store(Settings(media_root=tmp_path / "m"))
    assert isinstance(store, LocalMediaStore) and store.root == (tmp_path / "m").resolve()


def test_make_store_without_extra_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "google.cloud.storage", None)  # import now fails
    settings = Settings(media_backend="gcs", gcs_bucket=BUCKET)
    with pytest.raises(RuntimeError, match=r"gcs.*extra") as exc:
        factory.make_store(settings)
    assert "uv sync --extra gcs" in str(exc.value)


def test_make_store_gcs_uses_the_configured_bucket(
    monkeypatch: pytest.MonkeyPatch, client: FakeClient, tmp_path: Path
) -> None:
    from reno_agents.media import gcs as gcs_mod

    monkeypatch.setattr(gcs_mod, "_default_client", lambda: client)
    monkeypatch.setattr(gcs_mod.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "cache"))
    store = factory.make_store(Settings(media_backend="gcs", gcs_bucket=BUCKET))
    assert isinstance(store, GcsMediaStore)
    store.put("u/m.jpg", b"x")
    assert BUCKET in client.buckets and "u/m.jpg" in client.buckets[BUCKET].objects
