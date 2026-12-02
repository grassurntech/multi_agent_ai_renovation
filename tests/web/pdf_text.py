"""Read the text out of a PDF made by ``web/pdf.py`` (reportlab, standard fonts), for tests.

reportlab writes each page's content stream as ASCII85 + Flate. Text is drawn with ``(...) Tj``
operators in a WinAnsi (cp1252) string. This is a deliberately small reader: enough to check
what was drawn, not a general PDF parser.
"""

import base64
import re
import zlib

_STREAM = re.compile(rb"(?<!end)stream\r?\n(.*?)\r?\n?endstream", re.S)
_TJ = re.compile(rb"\(((?:\\.|[^\\()])*)\)\s*Tj")
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}


def _unescape(raw: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(raw):
        ch = raw[i : i + 1]
        if ch != b"\\":
            out += ch
            i += 1
            continue
        nxt = raw[i + 1 : i + 2]
        if nxt.isdigit():  # \ddd octal
            j = i + 1
            while j < len(raw) and j < i + 4 and raw[j : j + 1].isdigit():
                j += 1
            out.append(int(raw[i + 1 : j], 8))
            i = j
        else:
            out += _ESCAPES.get(nxt, nxt)
            i += 2
    return out.decode("cp1252")


def _decode(stream: bytes) -> bytes:
    data = stream.strip()
    if data.endswith(b"~>"):  # ASCII85, as reportlab writes it (no "<~" prefix)
        data = base64.a85decode(data[:-2])
    try:
        return zlib.decompress(data)
    except zlib.error:
        return data


def page_texts(pdf: bytes) -> list[list[str]]:
    """Per page, the drawn strings in drawing order."""
    pages: list[list[str]] = []
    for match in _STREAM.finditer(pdf):
        content = _decode(match.group(1))
        strings = [_unescape(m.group(1)) for m in _TJ.finditer(content)]
        if strings:
            pages.append(strings)
    return pages


def pdf_text(pdf: bytes) -> str:
    """All drawn text, one string per line."""
    return "\n".join(line for page in page_texts(pdf) for line in page)
