"""ffmpeg/ffprobe wrappers: probe, metadata stripping, scene changes and frame extraction.

Every call is ``subprocess.run`` with an argument list and a timeout, never a shell. Paths are
passed absolute, so a file name can never be read as an ffmpeg option.
"""

import json
import subprocess
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from reno_agents.media import MediaRejected

TIMEOUT_S = 120
MAX_DURATION_S = Decimal(24 * 3600)  # a site walkthrough is minutes; this only stops nonsense
_QUANT = Decimal("0.000001")


@dataclass(frozen=True)
class VideoInfo:
    duration_s: Decimal
    width: int
    height: int


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        raise MediaRejected("video processing unavailable: ffmpeg/ffprobe not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaRejected("video processing timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise MediaRejected("corrupt or unreadable video") from exc


def _abs(path: Path) -> str:
    return str(path.resolve())


def _duration(fmt: dict[str, Any], stream: dict[str, Any]) -> Decimal:
    for raw in (fmt.get("duration"), stream.get("duration")):
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            continue
        if value.is_finite() and value >= 0:
            return value.quantize(_QUANT)
    return Decimal("0")


def probe(path: Path) -> VideoInfo:
    """Duration and frame size of the first video stream; ``MediaRejected`` if there is none."""
    out = _run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         _abs(path)]
    ).stdout  # fmt: skip
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise MediaRejected("corrupt or unreadable video") from exc
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    if not streams:
        raise MediaRejected("no video stream found")
    stream = streams[0]
    duration = _duration(data.get("format", {}), stream)
    if duration > MAX_DURATION_S:
        raise MediaRejected("video too long (limit 24 hours)")
    return VideoInfo(
        duration_s=duration,
        width=int(stream.get("width", 0)),
        height=int(stream.get("height", 0)),
    )


def strip_video_metadata(src: Path, dst: Path) -> None:
    """Copy video and audio into ``dst`` with all container, stream and chapter metadata dropped."""
    _run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-i", _abs(src),
            # Keep picture and sound only: subtitle/data tracks can carry GPS telemetry.
            "-map", "0:v", "-map", "0:a?", "-sn", "-dn",
            "-map_metadata", "-1",
            "-map_metadata:s:v", "-1",
            "-map_metadata:s:a", "-1",
            "-map_chapters", "-1",
            "-c", "copy",
            "-movflags", "+faststart",
            _abs(dst),
        ]
    )  # fmt: skip
