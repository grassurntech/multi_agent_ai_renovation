"""``GcsMediaStore``: media bytes in a Google Cloud Storage bucket (``RENO_MEDIA_BACKEND=gcs``).

``google-cloud-storage`` comes with the optional ``gcs`` extra and is imported only when a store
is built without a client, so the app installs and imports without it. Credentials come from the
environment (Application Default Credentials), never from settings.

Use a bucket of its own: the orphan sweep deletes unreferenced objects shaped like media keys.
"""

import importlib
import os
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from reno_agents.media.store import MediaStore, StoredObject

CACHE_MAX_BYTES = 1024**3  # local copies kept for ffmpeg and Range reads; LRU past this size
CACHE_GRACE_S = 600.0  # a path handed out stays on disk at least this long
_STRIPES = 64

_EXTRA_MISSING = (
    "RENO_MEDIA_BACKEND=gcs needs the optional 'gcs' extra (google-cloud-storage): "
    "install it with `uv sync --extra gcs` or `pip install 'reno-agents[gcs]'`"
)


def _default_client() -> Any:
    try:
        storage = importlib.import_module("google.cloud.storage")
    except ImportError as exc:
        raise RuntimeError(_EXTRA_MISSING) from exc
    return storage.Client()


def check_key(key: str) -> str:
    """``key`` if it is a plain relative path of named segments; ``ValueError`` otherwise.

    Object names can hold anything, so this is stricter than the local store: no leading or
    doubled ``/``, no ``.``/``..`` segments, no backslashes and no control characters.
    """
    if (
        not isinstance(key, str)
        or not key
        or "\\" in key
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in key)
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        raise ValueError(f"invalid media key: {key!r}")
    return key


def _is_not_found(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 404


class GcsMediaStore(MediaStore):
    """Objects in one bucket, named by the media key.

    ``local_path`` downloads to a temp file (keeping the key's suffix, which picks ffmpeg's
    demuxer) and caches it per key for the life of this store (``make_store`` builds one per
    process). Callers get a path they may still be reading, so a copy is never deleted within
    ``cache_grace_s`` of being handed out: the size cap is soft, and least recently used copies
    older than the grace go first. One thread downloads a given key; others wait for its copy.
    ``put`` and ``delete`` stop serving the old copy at once and remove it after the grace.
    """

    def __init__(
        self,
        bucket: str,
        client: Any | None = None,
        *,
        cache_dir: Path | None = None,
        cache_max_bytes: int = CACHE_MAX_BYTES,
        cache_grace_s: float = CACHE_GRACE_S,
    ) -> None:
        self._bucket = (client if client is not None else _default_client()).bucket(bucket)
        if cache_dir is None:
            cache_dir = Path(tempfile.mkdtemp(prefix="reno-gcs-"))
        self._cache_dir = Path(cache_dir).resolve()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._cache_max = cache_max_bytes
        self._grace = cache_grace_s
        # key -> (path, size, last handed out at monotonic time)
        self._cache: OrderedDict[str, tuple[Path, int, float]] = OrderedDict()
        self._retired: list[tuple[Path, float]] = []
        self._lock = threading.Lock()
        self._download_locks = [threading.Lock() for _ in range(_STRIPES)]

    def put(self, key: str, data: bytes) -> None:
        self._bucket.blob(check_key(key)).upload_from_string(data)
        self._forget(key)

    def put_file(self, key: str, path: Path) -> None:
        # The client uploads from the file in chunks (resumable for big files).
        self._bucket.blob(check_key(key)).upload_from_filename(str(path))
        self._forget(key)

    def get(self, key: str) -> bytes:
        try:
            data: bytes = self._bucket.blob(check_key(key)).download_as_bytes()
        except Exception as exc:
            if _is_not_found(exc):
                raise FileNotFoundError(key) from exc
            raise
        return data

    def local_path(self, key: str) -> Path:
        check_key(key)
        cached = self._cached(key)  # a hit never waits behind another key's download
        if cached is not None:
            return cached
        with self._download_locks[hash(key) % _STRIPES]:
            cached = self._cached(key)  # another thread may have fetched it meanwhile
            if cached is not None:
                return cached
            fd, tmp = tempfile.mkstemp(dir=self._cache_dir, suffix=PurePosixPath(key).suffix)
            os.close(fd)
            path = Path(tmp)
            try:
                self._bucket.blob(key).download_to_filename(str(path))
            except Exception as exc:
                path.unlink(missing_ok=True)
                if _is_not_found(exc):
                    raise FileNotFoundError(key) from exc
                raise
            with self._lock:
                old = self._cache.pop(key, None)
                if old is not None:
                    self._retired.append((old[0], time.monotonic()))
                self._cache[key] = (path, path.stat().st_size, time.monotonic())
                self._evict(keep=key)
                self._purge_retired()
            return path

    def _cached(self, key: str) -> Path | None:
        with self._lock:
            hit = self._cache.get(key)
            if hit is None or not hit[0].exists():
                return None
            self._cache[key] = (hit[0], hit[1], time.monotonic())
            self._cache.move_to_end(key)
            return hit[0]

    def delete(self, key: str) -> None:
        try:
            self._bucket.blob(check_key(key)).delete()
        except Exception as exc:
            if not _is_not_found(exc):
                raise
        self._forget(key)

    def list_objects(self) -> Iterator[StoredObject]:
        """Every object in the bucket. One with no ``updated`` time counts as new (never swept)."""
        for blob in self._bucket.list_blobs():
            updated = blob.updated if isinstance(blob.updated, datetime) else datetime.now(UTC)
            yield StoredObject(blob.name, updated)

    def close(self) -> None:
        """Remove the local copies (e.g. at shutdown). Nothing may be reading them."""
        with self._lock:
            self._cache.clear()
            self._retired.clear()
        shutil.rmtree(self._cache_dir, ignore_errors=True)

    def _forget(self, key: str) -> None:
        with self._lock:
            old = self._cache.pop(key, None)
            if old is not None:
                self._retired.append((old[0], time.monotonic()))
            self._purge_retired()

    def _purge_retired(self) -> None:
        """Unlink replaced copies once past the grace (caller holds the lock)."""
        now = time.monotonic()
        still: list[tuple[Path, float]] = []
        for path, since in self._retired:
            if now - since >= self._grace:
                path.unlink(missing_ok=True)
            else:
                still.append((path, since))
        self._retired = still

    def _evict(self, *, keep: str) -> None:
        """Drop least recently used copies past the size cap, never a recent one or ``keep``."""
        now = time.monotonic()
        total = sum(size for _, size, _ in self._cache.values())
        for key in list(self._cache):
            if total <= self._cache_max:
                break
            path, size, handed_out = self._cache[key]
            if key == keep or now - handed_out < self._grace:
                continue
            del self._cache[key]
            path.unlink(missing_ok=True)
            total -= size
