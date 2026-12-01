"""Helpers for the upload tests: multipart bodies, photos, and a raw ASGI call that streams.

``asgi_post`` calls the app with a body fed in chunks and counts how many bytes the app pulled,
which a ``TestClient`` can't show (it hands the whole body over at once).
"""

import asyncio
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

BOUNDARY = "reno-test-boundary"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
MOV_HEAD = b"\x00\x00\x00\x14ftypqt  "
MB = 1024 * 1024


def jpeg(color: int = 0, size: tuple[int, int] = (64, 48)) -> bytes:
    """A small valid JPEG; each ``color`` gives different bytes."""
    img = Image.new("RGB", size, (color % 256, (color * 7) % 256, (color * 13) % 256))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def field(name: str, value: str) -> bytes:
    return (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
    ).encode()


def file_part_head(filename: str, name: str = "file") -> bytes:
    return (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"; '
        f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
    ).encode("utf-8", "surrogateescape")


def body(*parts: bytes) -> bytes:
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


def file_part(filename: str, data: bytes) -> bytes:
    return file_part_head(filename) + data + b"\r\n"


def upload_body(
    files: list[tuple[str, bytes]], *, phase: str = "before", room: str = "Kitchen"
) -> bytes:
    parts = [field("phase", phase), field("room", room)]
    parts += [file_part(name, data) for name, data in files]
    return body(*parts)


def post_upload(
    client: TestClient,
    unit_id: str,
    files: list[tuple[str, bytes]],
    *,
    csrf: str,
    phase: str = "before",
    room: str = "Kitchen",
    htmx: bool = True,
) -> Any:
    headers = {"Content-Type": CONTENT_TYPE, "X-CSRF-Token": csrf}
    if htmx:
        headers["HX-Request"] = "true"
    return client.post(
        f"/units/{unit_id}/media",
        content=upload_body(files, phase=phase, room=room),
        headers=headers,
    )


@dataclass
class AsgiResult:
    status: int
    headers: dict[str, str]
    body: bytes
    pulled: int  # request body bytes the app asked for

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


def asgi_post(
    app: FastAPI,
    client: TestClient,
    path: str,
    chunks: Iterable[bytes | None],
    *,
    csrf: str,
    query: str = "",
    extra_headers: dict[str, str] | None = None,
) -> AsgiResult:
    """POST ``chunks`` (``None`` = the client disconnects there) and report what the app read."""
    cookie = "; ".join(f"{k}={v}" for k, v in client.cookies.items())
    headers = {
        "host": "testserver",
        "content-type": CONTENT_TYPE,
        "x-csrf-token": csrf,
        "hx-request": "true",
        "cookie": cookie,
        **(extra_headers or {}),
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "state": {},
    }
    source = iter(chunks)
    pulled = 0
    pending: list[bytes | None] = []
    finished = False
    status = 0
    out_headers: dict[str, str] = {}
    out_body = bytearray()

    def next_chunk() -> bytes | None:
        try:
            return next(source)
        except StopIteration:
            return b""

    async def receive() -> dict[str, Any]:
        nonlocal pulled, finished
        if finished:
            await asyncio.sleep(0)
            return {"type": "http.disconnect"}
        chunk = pending.pop(0) if pending else next_chunk()
        if chunk is None:
            finished = True
            return {"type": "http.disconnect"}
        pulled += len(chunk)
        nxt = next_chunk()
        if nxt == b"":  # the source is exhausted: this was the last chunk
            finished = True
            return {"type": "http.request", "body": chunk, "more_body": False}
        pending.append(nxt)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            for k, v in message["headers"]:
                out_headers[k.decode().lower()] = v.decode()
        elif message["type"] == "http.response.body":
            out_body.extend(message.get("body", b""))

    asyncio.run(app(scope, receive, send))  # type: ignore[arg-type]
    return AsgiResult(status, out_headers, bytes(out_body), pulled)


def stream_file_body(
    head: bytes,
    size: int,
    *,
    chunk: int = 256 * 1024,
    fields: bytes = b"",
    filename: str = "big.bin",
) -> Iterator[bytes]:
    """A multipart body with one file of ``size`` bytes starting with ``head``, in chunks."""
    prelude = fields or (field("phase", "before") + field("room", "Kitchen"))
    yield prelude + file_part_head(filename) + head
    remaining = size - len(head)
    block = b"\x01" * chunk
    while remaining > 0:
        n = min(chunk, remaining)
        yield block[:n]
        remaining -= n
    yield f"\r\n--{BOUNDARY}--\r\n".encode()
