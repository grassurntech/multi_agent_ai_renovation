"""Where media bytes live. Keys look like ``"{unit_id}/{media_id}.{ext}"``."""

import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, Protocol, runtime_checkable


class MediaStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...

    def put_file(self, key: str, path: Path) -> None:
        """Store the file at ``path`` under ``key`` without reading it into memory whole."""
        ...

    def get(self, key: str) -> bytes: ...

    def local_path(self, key: str) -> Path: ...

    def delete(self, key: str) -> None: ...


class StoredObject(NamedTuple):
    key: str
    modified: datetime  # timezone-aware UTC


@runtime_checkable
class ListableStore(Protocol):
    """A store that can list what it holds (the orphan sweep needs this)."""

    def list_objects(self) -> Iterator[StoredObject]: ...


class LocalMediaStore(MediaStore):
    """Files under one root folder (``settings.media_root``). Keys can never escape the root."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        if not key or Path(key).is_absolute():
            raise ValueError(f"invalid media key: {key!r}")
        path = (self.root / key).resolve()
        if path == self.root or not path.is_relative_to(self.root):
            raise ValueError(f"media key resolves outside the store: {key!r}")
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write to a temp file in the same folder, then rename: readers never see half a file.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            os.fchmod(fd, 0o644)  # mkstemp makes 0600; a web server may run as another user
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def put_file(self, key: str, path: Path) -> None:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as out, Path(path).open("rb") as src:
                shutil.copyfileobj(src, out, 1024 * 1024)  # 1 MB at a time
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def local_path(self, key: str) -> Path:
        return self._path(key)

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def list_objects(self) -> Iterator[StoredObject]:
        """Every regular file under the root (symlinks are never listed or followed)."""
        for dirpath, _dirs, files in os.walk(self.root):
            for name in files:
                path = Path(dirpath) / name
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    modified = datetime.fromtimestamp(st.st_mtime, UTC)
                    yield StoredObject(path.relative_to(self.root).as_posix(), modified)
