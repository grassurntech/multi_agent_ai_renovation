"""Video probing, metadata stripping, frame timing and extraction.

Tests marked ``requires_ffmpeg`` run the real binaries (CI installs them). The others pin down
how ffmpeg/ffprobe are called (argument lists, timeouts, never a shell) without needing them.
"""

import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from reno_agents.media import MediaRejected
from reno_agents.media import video as video_mod
from reno_agents.media.video import (
    VideoInfo,
    extract_frames,
    frame_timestamps,
    probe,
    scene_change_times,
    strip_video_metadata,
)


class _Recorder:
    """Stands in for ``subprocess.run``; records each call and returns a canned result."""

    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), kwargs))
        if self.returncode != 0 and kwargs.get("check"):
            raise subprocess.CalledProcessError(self.returncode, args, self.stdout, self.stderr)
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, self.stderr)


def _assert_safe_call(args: list[str], kwargs: dict[str, Any]) -> None:
    assert isinstance(args, list) and all(isinstance(a, str) for a in args)
    assert kwargs.get("shell", False) is False
    assert kwargs.get("timeout") == 120


# --- probe -----------------------------------------------------------------------------------


def _ffprobe_json(streams: list[dict[str, Any]], duration: str | None = "3.000000") -> str:
    fmt: dict[str, Any] = {"format_name": "mov,mp4"}
    if duration is not None:
        fmt["duration"] = duration
    return json.dumps({"streams": streams, "format": fmt})


def test_probe_reads_duration_and_size(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder(
        stdout=_ffprobe_json(
            [{"codec_type": "audio"}, {"codec_type": "video", "width": 160, "height": 120}],
            duration="3.0333333333",
        )
    )
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    info = probe(tmp_path / "clip.mp4")
    assert info == VideoInfo(duration_s=Decimal("3.033333"), width=160, height=120)
    args, kwargs = rec.calls[0]
    _assert_safe_call(args, kwargs)
    assert args[0] == "ffprobe"
    # Paths are absolute, so a name starting with "-" can never be read as an option.
    assert args[-1] == str((tmp_path / "clip.mp4").resolve())


def test_probe_without_video_stream_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        video_mod.subprocess, "run", _Recorder(_ffprobe_json([{"codec_type": "audio"}]))
    )
    with pytest.raises(MediaRejected, match="no video stream"):
        probe(tmp_path / "a.mp4")


def test_probe_of_unreadable_file_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(video_mod.subprocess, "run", _Recorder(returncode=1, stderr="bad data"))
    with pytest.raises(MediaRejected, match="unreadable"):
        probe(tmp_path / "a.mp4")


def test_probe_timeout_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def slow(args: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(video_mod.subprocess, "run", slow)
    with pytest.raises(MediaRejected, match="timed out"):
        probe(tmp_path / "a.mp4")


def test_probe_rejects_absurd_duration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder(_ffprobe_json([{"codec_type": "video", "width": 2, "height": 2}], "1e13"))
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    with pytest.raises(MediaRejected, match="too long"):
        probe(tmp_path / "a.mp4")


def test_missing_ffmpeg_is_a_rejection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def absent(args: list[str], **kwargs: Any) -> None:
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(video_mod.subprocess, "run", absent)
    with pytest.raises(MediaRejected, match="ffmpeg"):
        probe(tmp_path / "a.mp4")


def test_output_is_decoded_leniently(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder(_ffprobe_json([{"codec_type": "video", "width": 2, "height": 2}]))
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    probe(tmp_path / "a.mp4")
    assert rec.calls[0][1].get("errors") == "replace"


def test_probe_missing_duration_is_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder(_ffprobe_json([{"codec_type": "video", "width": 2, "height": 2}], None))
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    assert probe(tmp_path / "a.mp4").duration_s == Decimal("0")


# --- strip_video_metadata --------------------------------------------------------------------


def test_strip_uses_planned_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder()
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    strip_video_metadata(tmp_path / "in.mov", tmp_path / "out.mov")
    args, kwargs = rec.calls[0]
    _assert_safe_call(args, kwargs)
    assert args[0] == "ffmpeg"
    joined = " ".join(args)
    for flags in (
        "-map_metadata -1",
        "-map_metadata:s:v -1",
        "-map_metadata:s:a -1",
        "-c copy",
        "-movflags +faststart",
        "-map 0:v -map 0:a?",  # only picture and sound: no subtitle/data/telemetry tracks
        "-sn",
        "-dn",
        "-map_chapters -1",
    ):
        assert flags in joined
    assert args[args.index("-i") + 1] == str((tmp_path / "in.mov").resolve())
    assert args[-1] == str((tmp_path / "out.mov").resolve())


def test_strip_failure_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(video_mod.subprocess, "run", _Recorder(returncode=1))
    with pytest.raises(MediaRejected, match="unreadable"):
        strip_video_metadata(tmp_path / "in.mp4", tmp_path / "out.mp4")


@pytest.mark.requires_ffmpeg
def test_probe_real_fixture(video_fixture: Path) -> None:
    info = probe(video_fixture)
    assert (info.width, info.height) == (160, 120)
    assert Decimal("2.9") <= info.duration_s <= Decimal("3.1")


@pytest.mark.requires_ffmpeg
def test_probe_real_audio_only_rejected(tmp_path: Path) -> None:
    audio = tmp_path / "tone.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc",
            "-t",
            "1",
            str(audio),
        ],
        check=True,
        timeout=120,
    )
    with pytest.raises(MediaRejected, match="no video stream"):
        probe(audio)


@pytest.mark.requires_ffmpeg
def test_strip_real_fixture_drops_location(video_fixture: Path, tmp_path: Path) -> None:
    out = tmp_path / "clean.mp4"
    strip_video_metadata(video_fixture, out)
    tags = _format_tags(out)
    assert "location" not in tags and "com.apple.quicktime.location.ISO6709" not in tags
    assert probe(out).width == 160


def _format_tags(path: Path) -> dict[str, str]:
    assert shutil.which("ffprobe")
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    tags: dict[str, str] = json.loads(out)["format"].get("tags", {})
    return tags


# --- frame timing ----------------------------------------------------------------------------


def test_frame_timestamps_interval_and_scene_merge() -> None:
    assert frame_timestamps(10.0, [4.2, 4.5], 3.0, 60) == [0.0, 3.0, 4.2, 6.0, 9.0]


def test_frame_timestamps_cap_keeps_first_and_spreads() -> None:
    ts = frame_timestamps(600.0, [], 3.0, 60)
    assert len(ts) == 60 and ts[0] == 0.0 and ts[-1] > 580
    assert ts == sorted(ts) and len(set(ts)) == 60


def test_zero_length_video_gives_single_frame() -> None:
    assert frame_timestamps(0.0, [], 3.0, 60) == [0.0]


def test_frame_timestamps_ignore_scenes_past_the_end_and_round() -> None:
    assert frame_timestamps(5.0, [1.26, 5.0, 7.5], 3.0, 60) == [0.0, 1.3, 3.0]


def test_frame_timestamps_single_frame_cap() -> None:
    assert frame_timestamps(30.0, [], 3.0, 1) == [0.0]


# --- scene changes and extraction (call shape, no ffmpeg needed) ------------------------------

_SHOWINFO = """\
[Parsed_showinfo_1 @ 0x1] n:   0 pts:  42000 pts_time:4.2     duration:  1000 fmt:yuv420p
[Parsed_showinfo_1 @ 0x1] n:   1 pts:  95000 pts_time:9.5     duration:  1000 fmt:yuv420p
frame=    2 fps=0.0 q=-0.0 Lsize=N/A time=00:00:10.00
"""


def test_scene_change_times_parses_showinfo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _Recorder(stderr=_SHOWINFO)
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    assert scene_change_times(tmp_path / "v.mp4", 0.4) == [4.2, 9.5]
    args, kwargs = rec.calls[0]
    _assert_safe_call(args, kwargs)
    assert args[0] == "ffmpeg"
    vf = args[args.index("-vf") + 1]
    assert vf == "select='gt(scene,0.4)',showinfo"
    assert args[args.index("-i") + 1] == str((tmp_path / "v.mp4").resolve())


def test_extract_frames_one_call_per_timestamp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        _assert_safe_call(args, kwargs)
        calls.append(args)
        Path(args[-1]).write_bytes(b"\xff\xd8\xff fake jpeg")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(video_mod.subprocess, "run", fake_run)
    out = extract_frames(tmp_path / "v.mp4", [0.0, 4.2], tmp_path / "frames", 640)
    assert [t for t, _ in out] == [0.0, 4.2]
    assert all(p.exists() and p.parent == (tmp_path / "frames").resolve() for _, p in out)
    assert len(calls) == 2
    assert calls[1][calls[1].index("-ss") + 1] == "4.200"
    assert "640" in calls[0][calls[0].index("-vf") + 1]


@pytest.mark.requires_ffmpeg
def test_extract_frames_real_fixture(video_fixture: Path, tmp_path: Path) -> None:
    from PIL import Image

    out = extract_frames(video_fixture, [0.0, 1.5], tmp_path, 80)
    assert [t for t, _ in out] == [0.0, 1.5]
    for _, path in out:
        img = Image.open(path)
        assert img.format == "JPEG" and max(img.size) == 80


@pytest.mark.requires_ffmpeg
def test_scene_change_times_real_flat_video_has_none(video_fixture: Path) -> None:
    assert scene_change_times(video_fixture, 0.4) == []


def test_frame_timestamps_never_round_past_the_end() -> None:
    assert frame_timestamps(10.07, [10.06], 3.0, 60) == [0.0, 3.0, 6.0, 9.0, 10.0]


def test_scene_change_times_reads_exponent_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _Recorder(stderr="[Parsed_showinfo_1] n: 0 pts: 1 pts_time:1e-05 duration: 1\n")
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    assert scene_change_times(tmp_path / "v.mp4", 0.4) == [1e-05]


def test_extract_frames_seeks_on_input_and_skips_failed_times(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args.index("-ss") < args.index("-i")  # fast input seek
        if args[args.index("-ss") + 1] == "9.900":
            raise subprocess.CalledProcessError(1, args)
        Path(args[-1]).write_bytes(b"\xff\xd8\xff")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(video_mod.subprocess, "run", fake_run)
    out = extract_frames(tmp_path / "v.mp4", [0.0, 9.9], tmp_path / "f", 640)
    assert [t for t, _ in out] == [0.0]
