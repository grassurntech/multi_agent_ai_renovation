"""ffmpeg/ffprobe wrappers: probe, metadata stripping, scene changes and frame extraction.

Every call is ``subprocess.run`` with an argument list and a timeout, never a shell. Paths are
passed absolute, so a file name can never be read as an ffmpeg option. Every input is read with
``-protocol_whitelist file`` and a named demuxer (``-f mp4``/``-f mov``, from the file's suffix,
which intake and the stores set from the sniffed type), so a crafted file can't make ffmpeg probe
its way into another demuxer or open a network or concat reference (ADV2-M3, ADV2-L5).
"""

import json
import math
import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from reno_agents.media import MediaRejected

TIMEOUT_S = 120
MAX_FRAME_BUDGET_S = 600  # whole-video cap on frame extraction (scene pass + grabs), ADV2-L6
MAX_DURATION_S = Decimal(24 * 3600)  # a site walkthrough is minutes; this only stops nonsense
_QUANT = Decimal("0.000001")
# Demuxer per container suffix. Intake names temp files from the sniffed mime and storage keys
# keep that extension, so the suffix is ours, never the uploader's file name.
_FORMATS = {".mp4": "mp4", ".mov": "mov"}
# Still-image codecs keep per-frame EXIF (GPS) that ``-c copy`` would carry over (TD-018).
_IMAGE_CODECS = frozenset(
    {"mjpeg", "jpeg2000", "jpegls", "ljpeg", "png", "apng", "gif", "bmp", "tiff", "webp"}
)
# H.264 SEI NAL units (type 6) can hold user data (camera telemetry); drop them without re-encoding.
_H264_DROP_SEI = "filter_units=remove_types=6"


@dataclass(frozen=True)
class VideoInfo:
    duration_s: Decimal
    width: int  # as displayed: rotation already applied
    height: int
    codec: str = ""


def frame_budget_s(job_stale_after_s: float) -> float:
    """Seconds one video's frame extraction may take in all: ``min(600, stale window / 3)``."""
    return min(float(MAX_FRAME_BUDGET_S), job_stale_after_s / 3)


def _timeout(deadline: float | None) -> float:
    """The timeout for the next ffmpeg call: ``TIMEOUT_S``, cut to what's left before ``deadline``.

    Raises ``MediaRejected`` once the deadline has passed, so no further call starts.
    """
    if deadline is None:
        return TIMEOUT_S
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise MediaRejected("video processing timed out")
    return min(float(TIMEOUT_S), remaining)


def _run(args: list[str], timeout: float = TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise MediaRejected("video processing unavailable: ffmpeg/ffprobe not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaRejected("video processing timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise MediaRejected("corrupt or unreadable video") from exc


def _abs(path: Path) -> str:
    return str(path.resolve())


def _format(path: Path) -> str:
    fmt = _FORMATS.get(path.suffix.lower())
    if fmt is None:
        raise MediaRejected("unsupported video container")
    return fmt


def _input(path: Path) -> list[str]:
    """Input options and ``-i``: local files only, demuxer named, never guessed by probing."""
    return ["-protocol_whitelist", "file", "-f", _format(path), "-i", _abs(path)]


def _rotation(stream: dict[str, Any]) -> int:
    """The stream's display rotation in degrees (0, 90, 180 or 270); 0 if absent or unreadable.

    Newer ffprobe reports a display matrix in ``side_data_list``; older builds a ``rotate`` tag.
    """
    raw: object = None
    for side in stream.get("side_data_list") or []:
        if isinstance(side, dict) and "rotation" in side:
            raw = side["rotation"]
            break
    else:
        tags = stream.get("tags")
        if isinstance(tags, dict):
            raw = tags.get("rotate")
    try:
        value = float(str(raw))
    except ValueError:
        return 0
    if not math.isfinite(value):
        return 0
    return round(value / 90) * 90 % 360


def _duration(fmt: dict[str, Any], stream: dict[str, Any]) -> Decimal:
    for raw in (fmt.get("duration"), stream.get("duration")):
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            continue
        if value.is_finite() and value >= 0:
            return value.quantize(_QUANT)
    return Decimal("0")


def _is_attached_picture(stream: dict[str, Any]) -> bool:
    disposition = stream.get("disposition")
    return isinstance(disposition, dict) and disposition.get("attached_pic") == 1


def probe(path: Path) -> VideoInfo:
    """Duration, displayed size and codec of the first real video stream.

    Attached pictures (cover art, thumbnails) are skipped, as ``-map 0:V:0`` skips them. A 90° or
    270° display rotation swaps width and height (TD-009). ``MediaRejected`` if there's no video.
    """
    out = _run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         *_input(path)]
    ).stdout  # fmt: skip
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise MediaRejected("corrupt or unreadable video") from exc
    streams = [
        s
        for s in data.get("streams", [])
        if s.get("codec_type") == "video" and not _is_attached_picture(s)
    ]
    if not streams:
        raise MediaRejected("no video stream found")
    stream = streams[0]
    duration = _duration(data.get("format", {}), stream)
    if duration > MAX_DURATION_S:
        raise MediaRejected("video too long (limit 24 hours)")
    width, height = int(stream.get("width", 0)), int(stream.get("height", 0))
    if _rotation(stream) in (90, 270):
        width, height = height, width
    return VideoInfo(
        duration_s=duration,
        width=width,
        height=height,
        codec=str(stream.get("codec_name") or "").lower(),
    )


def strip_video_metadata(src: Path, dst: Path, *, codec: str | None = None) -> None:
    """Copy the first video and first audio stream into ``dst`` with all metadata dropped.

    ``codec`` is the source's video codec; when not given, ``src`` is probed for it. Still-image
    codecs (MJPEG and the like) are refused, since their frames carry EXIF that a stream copy
    keeps. For H.264, SEI user data is filtered out (TD-018).
    """
    if codec is None:
        codec = probe(src).codec
    codec = codec.lower()
    if codec in _IMAGE_CODECS:
        raise MediaRejected("unsupported video codec")
    bsf = ["-bsf:v", _H264_DROP_SEI] if codec == "h264" else []
    _run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            *_input(src),
            # One picture and one sound track. "V" (not "v") skips attached pictures such as
            # cover art, whose JPEG keeps its EXIF; subtitle/data tracks can carry GPS telemetry.
            "-map", "0:V:0", "-map", "0:a:0?", "-sn", "-dn",
            "-map_metadata", "-1",
            "-map_metadata:s:v", "-1",
            "-map_metadata:s:a", "-1",
            "-map_chapters", "-1",
            "-c", "copy",
            *bsf,
            "-movflags", "+faststart",
            "-f", _format(dst),
            _abs(dst),
        ]
    )  # fmt: skip


_PTS_TIME = re.compile(r"pts_time:\s*(\S+)")  # showinfo prints %g, so exponents can occur
_MIN_GAP_S = 1.0


def scene_change_times(
    path: Path, threshold: float, *, deadline: float | None = None
) -> list[float]:
    """Times (s) where ffmpeg's scene score exceeds ``threshold``, from ``showinfo`` output.

    ``deadline`` (a ``time.monotonic()`` value) cuts the ffmpeg run off when it's reached.
    """
    timeout = _timeout(deadline)
    proc = _run(
        [
            "ffmpeg", "-nostdin", "-hide_banner",
            *_input(path),
            "-vf", f"select='gt(scene,{threshold})',showinfo",
            "-an", "-f", "null", "-",
        ],
        timeout=timeout,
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
    path: Path,
    timestamps: Sequence[float],
    out_dir: Path,
    max_px: int,
    *,
    deadline: float | None = None,
) -> list[tuple[float, Path]]:
    """One JPEG per timestamp, long edge at most ``max_px`` (never upscaled).

    A timestamp ffmpeg yields no picture for (past the last frame, or a decode error there) is
    left out; the caller decides what to do if none are left. Once ``deadline`` (a
    ``time.monotonic()`` value) passes, extraction stops with the frames it has, and a grab in
    progress is cut off at it (ADV2-L6).
    """
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = f"scale=w='min(iw,{max_px})':h='min(ih,{max_px})':force_original_aspect_ratio=decrease"
    frames: list[tuple[float, Path]] = []
    for idx, ts in enumerate(timestamps):
        dst = out_dir / f"frame_{idx:03d}.jpg"
        try:
            timeout = _timeout(deadline)
        except MediaRejected:
            break
        try:
            _grab_frame(path, ts, scale, dst, timeout=timeout)
        except MediaRejected:
            continue
        if dst.exists() and dst.stat().st_size > 0:
            frames.append((ts, dst))
    return frames


def _grab_frame(path: Path, ts: float, scale: str, dst: Path, *, timeout: float) -> None:
    _run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-ss", f"{ts:.3f}",  # before -i: a fast, accurate input seek
            *_input(path),
            "-frames:v", "1",
            "-vf", scale,
            "-map_metadata", "-1",
            "-q:v", "3",
            str(dst),
        ],
        timeout=timeout,
    )  # fmt: skip
