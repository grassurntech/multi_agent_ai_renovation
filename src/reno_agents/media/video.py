"""ffmpeg/ffprobe wrappers: probe, metadata stripping, scene changes and frame extraction.

Every call is ``subprocess.run`` with an argument list and a timeout, never a shell. Paths are
passed absolute, so a file name can never be read as an ffmpeg option.
"""

import json
import math
import re
import subprocess
from collections.abc import Sequence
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


_PTS_TIME = re.compile(r"pts_time:\s*(\S+)")  # showinfo prints %g, so exponents can occur
_MIN_GAP_S = 1.0


def scene_change_times(path: Path, threshold: float) -> list[float]:
    """Times (s) where ffmpeg's scene score exceeds ``threshold``, from ``showinfo`` output."""
    proc = _run(
        [
            "ffmpeg", "-nostdin", "-hide_banner",
            "-i", _abs(path),
            "-vf", f"select='gt(scene,{threshold})',showinfo",
            "-an", "-f", "null", "-",
        ]
    )  # fmt: skip
    times: list[float] = []
    for match in _PTS_TIME.finditer(proc.stderr):
        try:
            value = float(match.group(1))
        except ValueError:
            continue
        if math.isfinite(value):
            times.append(value)
    return times


def frame_timestamps(
    duration_s: float, scene_times: Sequence[float], interval_s: float, max_frames: int
) -> list[float]:
    """When to grab frames: every ``interval_s`` plus scene changes, spaced >= 1 s, capped.

    A zero-length clip still gets the frame at 0.0.
    """
    times: list[float] = []
    i = 0
    while i * interval_s < duration_s:
        times.append(i * interval_s)
        i += 1
    times.extend(t for t in scene_times if 0 <= t < duration_s)
    kept: list[float] = []
    for t in sorted(times):
        if not kept or t - kept[-1] >= _MIN_GAP_S - 1e-9:
            kept.append(t)
    if not kept:
        kept = [0.0]
    max_frames = max(max_frames, 1)
    if len(kept) > max_frames:
        if max_frames == 1:
            kept = kept[:1]
        else:
            n = len(kept)
            kept = [kept[(k * (n - 1)) // (max_frames - 1)] for k in range(max_frames)]
    # Rounding must never move a frame past the end of the clip (10.06 of a 10.07 s clip).
    return sorted(
        r if r <= max(duration_s, 0.0) else math.floor(t * 10) / 10
        for t, r in ((t, round(t, 1)) for t in kept)
    )


def extract_frames(
    path: Path, timestamps: Sequence[float], out_dir: Path, max_px: int
) -> list[tuple[float, Path]]:
    """One JPEG per timestamp, long edge at most ``max_px`` (never upscaled).

    A timestamp ffmpeg yields no picture for (past the last frame, or a decode error there) is
    left out; the caller decides what to do if none are left.
    """
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = f"scale=w='min(iw,{max_px})':h='min(ih,{max_px})':force_original_aspect_ratio=decrease"
    frames: list[tuple[float, Path]] = []
    for idx, ts in enumerate(timestamps):
        dst = out_dir / f"frame_{idx:03d}.jpg"
        try:
            _grab_frame(path, ts, scale, dst)
        except MediaRejected:
            continue
        if dst.exists() and dst.stat().st_size > 0:
            frames.append((ts, dst))
    return frames


def _grab_frame(path: Path, ts: float, scale: str, dst: Path) -> None:
    _run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-ss", f"{ts:.3f}",  # before -i: a fast, accurate input seek
            "-i", _abs(path),
            "-frames:v", "1",
            "-vf", scale,
            "-map_metadata", "-1",
            "-q:v", "3",
            str(dst),
        ]
    )  # fmt: skip
