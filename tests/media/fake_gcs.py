"""An in-memory stand-in for the slice of ``google.cloud.storage`` that ``GcsMediaStore`` uses.

No network and no ``google-cloud-storage`` install needed. ``NotFound`` mimics the library's
exception (``code == 404``).
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path


class NotFound(Exception):
    code = 404


@dataclass
class FakeObject:
    data: bytes
    updated: datetime


@dataclass
class ListedBlob:
    name: str
    updated: datetime | None


@dataclass
class FakeBucket:
    name: str
    objects: dict[str, FakeObject] = field(default_factory=dict)
    downloads: int = 0

    def blob(self, name: str) -> "FakeBlob":
        return FakeBlob(self, name)

    def list_blobs(self) -> Iterator[ListedBlob]:
        for name, obj in sorted(self.objects.items()):
            yield ListedBlob(name=name, updated=obj.updated)


@dataclass
class FakeBlob:
    bucket: FakeBucket
    name: str

    def _obj(self) -> FakeObject:
        try:
            return self.bucket.objects[self.name]
        except KeyError:
            raise NotFound(f"404 {self.name}") from None

    def upload_from_string(self, data: bytes, content_type: str | None = None) -> None:
        self.bucket.objects[self.name] = FakeObject(bytes(data), datetime.now(UTC))

    def upload_from_filename(self, filename: str, content_type: str | None = None) -> None:
        self.bucket.objects[self.name] = FakeObject(Path(filename).read_bytes(), datetime.now(UTC))

    def download_as_bytes(self) -> bytes:
        return self._obj().data

    def download_to_filename(self, filename: str) -> None:
        data = self._obj().data
        self.bucket.downloads += 1
        Path(filename).write_bytes(data)

    def delete(self) -> None:
        self._obj()
        del self.bucket.objects[self.name]


@dataclass
class FakeClient:
    buckets: dict[str, FakeBucket] = field(default_factory=dict)

    def bucket(self, name: str) -> FakeBucket:
        return self.buckets.setdefault(name, FakeBucket(name))
