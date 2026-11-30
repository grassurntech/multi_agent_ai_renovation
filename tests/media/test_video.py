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
from reno_agents.media.video import VideoInfo, probe, strip_video_metadata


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
    monkeypatch.setattr(video_mod.subprocess, "run", _Recorder(_ffprobe_json([{"codec_type": "audio"}])))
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
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "anullsrc", "-t", "1",
         str(audio)],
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
