"""A streaming ``multipart/form-data`` reader for uploads.

Starlette's ``request.form()`` reads a whole body before the route sees it, so a 600 MB file
would be read in full before any limit applied. ``UploadReader`` takes the body chunk by chunk
(``feed``) and stops as soon as a file passes its limit:

- Each file is written to its own file in a private work folder, 1 MB at a time. Nothing is
  held in memory beyond the chunk being parsed.
- The type comes from the first bytes (``detect_mime``), never the file name. The limit for the
  file (``max_photo_mb`` or ``max_video_mb``) follows from it, and is checked on every chunk, so
  the reader stops at most one chunk past the limit (``StreamStop``, 413).
- A file of an unknown type is rejected as soon as its type is known. Its body is still read
  and thrown away, so the files after it in the same request are not lost, but never past
  ``max_photo_mb``.
- A file part after ``max_items_per_upload`` files, or with no ``phase`` chosen, stops the
  reader (``StreamStop``, 422) before that file is read.
- Small text fields are capped at 1 KB each. ``phase`` and ``room`` apply to every file after
  them until they are sent again, so a form can send one room per file.
- The file name is only ever shown (cleaned, one line, 80 characters). It never decides a path.
"""

import contextlib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header

from reno_agents.config import Settings
from reno_agents.media import MB
from reno_agents.media.intake import PHASES, detect_mime

FIELD_MAX_BYTES = 1024
HEADER_MAX_BYTES = 4096  # one header name or value of a part
MAX_PART_HEADERS = 8
MAX_FIELDS = 200  # text fields in one request (two per file is the most a form sends)
NAME_MAX_CHARS = 80
SNIFF_BYTES = 16
UNSUPPORTED = "unsupported file type (allowed: JPEG, PNG, HEIC, MP4, MOV)"


class StreamStop(Exception):
    """The reader stops here and the request gets ``status`` with ``message``."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def display_name(raw: bytes | str | None) -> str:
    """A file name safe to show: no path, no control or format characters, one line, short."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")
    last = text.replace("\\", "/").rsplit("/", 1)[-1]
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in last
        if unicodedata.category(ch)[0] != "C" or ch.isspace()
    )
    clean = " ".join(kept.split())[:NAME_MAX_CHARS]
    return clean or "file"


@dataclass
class Received:
    """One file part: where it was spooled, and why it was refused, if it was."""

    name: str
    phase: str
    room: str | None
    path: Path
    size: int = 0
    mime: str | None = None
    reject: tuple[int, str] | None = None  # (HTTP status, reason)
    not_read: bool = False  # never read: the request stopped before this file
    _head: bytearray = field(default_factory=bytearray, repr=False)
    _fh: BinaryIO | None = field(default=None, repr=False)


class UploadReader:
    def __init__(self, boundary: bytes, workdir: Path, settings: Settings) -> None:
        self.files: list[Received] = []
        self._workdir = workdir
        self._settings = settings
        self._phase = ""
        self._room: str | None = None
        self._fields = 0
        self._cur: Received | None = None
        self._in_part = False
        self._field_name = ""
        self._field_buf = bytearray()
        self._hname = b""
        self._hvalue = b""
        self._headers: dict[bytes, bytes] = {}
        self._parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": self._on_part_begin,
                "on_part_data": self._on_part_data,
                "on_part_end": self._on_part_end,
                "on_header_field": self._on_header_field,
                "on_header_value": self._on_header_value,
                "on_header_end": self._on_header_end,
                "on_headers_finished": self._on_headers_finished,
            },
            max_size=float("inf"),  # the router's body cap and the per-file limits apply
        )

    # -- the public API ---------------------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        """Parse the next chunk of the body. Raises ``StreamStop`` to end the request."""
        try:
            self._parser.write(chunk)
        except StreamStop:
            self.close()
            raise
        except FormParserError as exc:
            self.close()
            raise StreamStop(422, "the upload is malformed") from exc

    def finish(self) -> None:
        """The body has ended. A file still open was cut off."""
        with contextlib.suppress(FormParserError):  # a cut-off body is handled just below
            self._parser.finalize()
        cur = self._cur
        if self._in_part and cur is not None and cur.reject is None:
            self._reject(cur, 422, "the upload was cut off; send this file again")
        self.close()

    def close(self) -> None:
        """Close the open file, if any (the work folder's owner deletes the files)."""
        cur = self._cur
        if cur is not None and cur._fh is not None:
            cur._fh.close()
            cur._fh = None

    # -- parser callbacks -------------------------------------------------------------------

    def _on_part_begin(self) -> None:
        self._in_part = True
        self._cur = None
        self._headers = {}
        self._hname = self._hvalue = b""

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._hname += data[start:end]
        if len(self._hname) > HEADER_MAX_BYTES:
            raise StreamStop(422, "the upload is malformed")

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._hvalue += data[start:end]
        if len(self._hvalue) > HEADER_MAX_BYTES:
            raise StreamStop(422, "the upload is malformed")

    def _on_header_end(self) -> None:
        if len(self._headers) >= MAX_PART_HEADERS:
            raise StreamStop(422, "the upload is malformed")
        self._headers[self._hname.lower()] = self._hvalue
        self._hname = self._hvalue = b""

    def _on_headers_finished(self) -> None:
        _, options = parse_options_header(self._headers.get(b"content-disposition", b""))
        if b"filename" in options:
            self._begin_file(options[b"filename"])
            return
        self._fields += 1
        if self._fields > MAX_FIELDS:
            raise StreamStop(422, "too many form fields")
        self._field_name = options.get(b"name", b"").decode("utf-8", "replace")
        self._field_buf = bytearray()

    def _begin_file(self, raw_name: bytes) -> None:
        limit = self._settings.max_items_per_upload
        if len(self.files) >= limit:
            raise StreamStop(422, f"too many files: at most {limit} per upload")
        if self._phase not in PHASES:
            raise StreamStop(422, "choose a phase (before, progress or after) before the files")
        cur = Received(
            name=display_name(raw_name),
            phase=self._phase,
            room=self._room,
            path=self._workdir / f"file-{len(self.files)}.part",  # never from the upload's name
        )
        cur._fh = cur.path.open("wb", buffering=MB)  # buffered: writes reach disk 1 MB at a time
        self.files.append(cur)
        self._cur = cur

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        cur = self._cur
        if cur is None:  # a text field
            self._field_buf += data[start:end]
            if len(self._field_buf) > FIELD_MAX_BYTES:
                raise StreamStop(422, f"the form field {self._field_name!r} is too long")
            return
        chunk = data[start:end]
        cur.size += len(chunk)
        if cur.mime is None and cur.reject is None:
            cur._head += chunk[: SNIFF_BYTES - len(cur._head)]
            if len(cur._head) >= SNIFF_BYTES:
                self._sniff(cur)
        if cur._fh is not None and cur.reject is None:
            cur._fh.write(chunk)
        self._check_size(cur)

    def _sniff(self, cur: Received) -> None:
        cur.mime = detect_mime(bytes(cur._head))
        if cur.mime is None:
            self._reject(cur, 422, UNSUPPORTED)

    def _limit_mb(self, cur: Received) -> int:
        video = cur.mime is not None and cur.mime.startswith("video/")
        return self._settings.max_video_mb if video else self._settings.max_photo_mb

    def _check_size(self, cur: Received) -> None:
        limit = self._limit_mb(cur)  # a file of unknown type is held to the photo limit
        if cur.size > limit * MB:
            if cur.reject is None:  # keep "unsupported file type" for a file already refused
                self._reject(cur, 413, f"file too large (limit {limit} MB)")
            raise StreamStop(413, "")

    def _reject(self, cur: Received, status: int, reason: str) -> None:
        cur.reject = (status, reason)
        if cur._fh is not None:
            cur._fh.close()
            cur._fh = None
        cur.path.unlink(missing_ok=True)

    def _on_part_end(self) -> None:
        self._in_part = False
        cur = self._cur
        if cur is None:
            value = self._field_buf.decode("utf-8", "replace").strip()
            if self._field_name == "phase":
                self._phase = value
            elif self._field_name == "room":
                self._room = value or None
            return
        if cur._fh is not None:
            cur._fh.close()
            cur._fh = None
        if cur.reject is None and cur.mime is None:  # shorter than the sniff length
            if cur.size == 0:
                self._reject(cur, 422, "the file is empty")
            else:
                self._sniff(cur)
