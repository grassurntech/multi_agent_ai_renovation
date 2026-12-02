"""Video probing, metadata stripping, frame timing and extraction.

Tests marked ``requires_ffmpeg`` run the real binaries (CI installs them). The others pin down
how ffmpeg/ffprobe are called (argument lists, timeouts, never a shell) without needing them.
"""

import json
import shutil
import subprocess
import time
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
    strip_video_metadata(tmp_path / "in.mov", tmp_path / "out.mov", codec="mpeg4")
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
        "-map 0:V:0 -map 0:a:0?",  # one picture, one sound: no covers, subtitles or telemetry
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
        strip_video_metadata(tmp_path / "in.mp4", tmp_path / "out.mp4", codec="h264")


@pytest.mark.requires_ffmpeg
def test_probe_real_fixture(video_fixture: Path) -> None:
    info = probe(video_fixture)
    assert (info.width, info.height) == (160, 120)
    assert Decimal("2.9") <= info.duration_s <= Decimal("3.1")


@pytest.mark.requires_ffmpeg
def test_probe_real_audio_only_rejected(tmp_path: Path) -> None:
    audio = tmp_path / "tone.mp4"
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


# --- Phase 3 hardening (TD-009, TD-018, ADV2-M3/L5/L6) -----------------------------------------


def _head(args: list[str]) -> list[str]:
    """The options given before ``-i``: the input options."""
    return args[: args.index("-i")] if "-i" in args else args


def _probe_json(
    codec: str = "h264",
    *,
    width: int = 160,
    height: int = 120,
    extra: dict[str, Any] | None = None,
    first: list[dict[str, Any]] | None = None,
) -> str:
    stream: dict[str, Any] = {
        "codec_type": "video", "codec_name": codec, "width": width, "height": height,
    }  # fmt: skip
    stream.update(extra or {})
    return _ffprobe_json([*(first or []), stream])


def test_strip_args_map_first_video_and_audio_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _Recorder()
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    strip_video_metadata(tmp_path / "in.mp4", tmp_path / "out.mp4", codec="h264")
    assert len(rec.calls) == 1
    args, kwargs = rec.calls[0]
    _assert_safe_call(args, kwargs)
    maps = [args[i + 1] for i, a in enumerate(args) if a == "-map"]
    # Capital V skips attached pictures (cover art, thumbnails); only the first track of each.
    assert maps == ["0:V:0", "0:a:0?"]
    # H.264 SEI user data (type 6) can carry camera telemetry; it's dropped without re-encoding.
    assert args[args.index("-bsf:v") + 1] == "filter_units=remove_types=6"
    assert args.index("-bsf:v") > args.index("-i")


def test_strip_keeps_sei_filter_to_h264(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder()
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    strip_video_metadata(tmp_path / "in.mov", tmp_path / "out.mov", codec="hevc")
    assert "-bsf:v" not in rec.calls[0][0]


def test_strip_probes_the_source_when_codec_not_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _Recorder(stdout=_probe_json("h264"))
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    strip_video_metadata(tmp_path / "in.mp4", tmp_path / "out.mp4")
    assert [c[0][0] for c in rec.calls] == ["ffprobe", "ffmpeg"]
    assert rec.calls[0][0][-1] == str((tmp_path / "in.mp4").resolve())
    assert "filter_units=remove_types=6" in rec.calls[1][0]


@pytest.mark.parametrize("codec", ["mjpeg", "MJPEG", "png", "gif"])
def test_strip_refuses_image_codecs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, codec: str
) -> None:
    """MJPEG (and other still-image codecs) carry EXIF in every frame; ``-c copy`` would keep it."""
    rec = _Recorder(stdout=_probe_json(codec))
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    with pytest.raises(MediaRejected, match="unsupported video codec"):
        strip_video_metadata(tmp_path / "in.mov", tmp_path / "out.mov")
    assert [c[0][0] for c in rec.calls] == ["ffprobe"]  # nothing was copied


def test_strip_refuses_image_codec_named_by_caller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _Recorder()
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    with pytest.raises(MediaRejected, match="unsupported video codec"):
        strip_video_metadata(tmp_path / "in.mov", tmp_path / "out.mov", codec="mjpeg")
    assert rec.calls == []


@pytest.mark.parametrize(("suffix", "fmt"), [(".mp4", "mp4"), (".mov", "mov"), (".MOV", "mov")])
def test_ffmpeg_inputs_pin_format_and_protocol(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, suffix: str, fmt: str
) -> None:
    """Every ffmpeg/ffprobe input is a local file read with a named demuxer (ADV2-M3, L5)."""
    rec = _Recorder(stdout=_probe_json("h264"), stderr=_SHOWINFO)
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    src = tmp_path / f"in{suffix}"
    probe(src)
    strip_video_metadata(src, tmp_path / f"out{suffix}")  # probes, then copies
    scene_change_times(src, 0.4)

    def fake_write(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        rec.calls.append((list(args), kwargs))
        Path(args[-1]).write_bytes(b"\xff\xd8\xff")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(video_mod.subprocess, "run", fake_write)
    extract_frames(src, [0.0], tmp_path / "frames", 64)

    assert [c[0][0] for c in rec.calls] == ["ffprobe", "ffprobe", "ffmpeg", "ffmpeg", "ffmpeg"]
    for args, _ in rec.calls:
        head = _head(args)
        assert head[head.index("-protocol_whitelist") + 1] == "file", args
        assert head[head.index("-f") + 1] == fmt, args
        assert args[args.index("-i") + 1] == str(src.resolve())
    strip_args = rec.calls[2][0]
    out_opts = strip_args[strip_args.index("-i") :]
    assert out_opts[out_opts.index("-f") + 1] == fmt  # the output container is named too


def test_unknown_container_suffix_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rec = _Recorder(stdout=_probe_json())
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    with pytest.raises(MediaRejected, match="container"):
        probe(tmp_path / "clip.mkv")
    assert rec.calls == []


@pytest.mark.parametrize(
    ("extra", "size"),
    [
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]}, (120, 160)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 90.0}]}, (120, 160)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 180}]}, (160, 120)),
        ({"side_data_list": [{"side_data_type": "Display Matrix", "rotation": "x"}]}, (160, 120)),
        ({"tags": {"rotate": "270"}}, (120, 160)),
        ({"tags": {"rotate": "nan"}}, (160, 120)),
        ({}, (160, 120)),
    ],
)
def test_probe_applies_rotation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: dict[str, Any], size: tuple[int, int]
) -> None:
    """A phone held upright stores a landscape frame plus a 90° display rotation (TD-009)."""
    monkeypatch.setattr(video_mod.subprocess, "run", _Recorder(_probe_json(extra=extra)))
    info = probe(tmp_path / "clip.mp4")
    assert (info.width, info.height) == size


def test_probe_skips_attached_pictures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cover = {
        "codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 600,
        "disposition": {"attached_pic": 1},
    }  # fmt: skip
    monkeypatch.setattr(video_mod.subprocess, "run", _Recorder(_probe_json(first=[cover])))
    info = probe(tmp_path / "clip.mp4")
    assert (info.codec, info.width, info.height) == ("h264", 160, 120)


def test_probe_with_only_a_cover_picture_has_no_video(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cover = {"codec_type": "video", "codec_name": "png", "disposition": {"attached_pic": 1}}
    monkeypatch.setattr(video_mod.subprocess, "run", _Recorder(_ffprobe_json([cover])))
    with pytest.raises(MediaRejected, match="no video stream"):
        probe(tmp_path / "clip.mp4")


def test_frame_budget_is_capped() -> None:
    assert video_mod.frame_budget_s(900) == 300
    assert video_mod.frame_budget_s(3600) == 600  # never more than 10 minutes
    assert video_mod.frame_budget_s(30) == 10


def test_frame_budget_stops_extraction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A slow grab can't run past the budget: extraction stops with the frames it has (ADV2-L6)."""
    timeouts: list[float] = []

    def slow_grab(path: Path, ts: float, scale: str, dst: Path, *, timeout: float) -> None:
        timeouts.append(timeout)
        time.sleep(0.05)
        dst.write_bytes(b"\xff\xd8\xff")

    monkeypatch.setattr(video_mod, "_grab_frame", slow_grab)
    deadline = time.monotonic() + 0.12
    out = extract_frames(
        tmp_path / "v.mp4", [float(i) for i in range(20)], tmp_path / "f", 64, deadline=deadline
    )
    assert 1 <= len(out) <= 4
    assert len(timeouts) == len(out)
    assert all(0 < t <= 0.12 for t in timeouts)  # each grab is cut off at the deadline


def test_frame_grab_timeout_never_exceeds_the_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    timeouts: list[float] = []

    def grab(path: Path, ts: float, scale: str, dst: Path, *, timeout: float) -> None:
        timeouts.append(timeout)
        dst.write_bytes(b"\xff\xd8\xff")

    monkeypatch.setattr(video_mod, "_grab_frame", grab)
    extract_frames(tmp_path / "v.mp4", [0.0], tmp_path / "f", 64, deadline=time.monotonic() + 1e6)
    extract_frames(tmp_path / "v.mp4", [0.0], tmp_path / "g", 64)
    assert timeouts == [video_mod.TIMEOUT_S, video_mod.TIMEOUT_S]


def test_scene_pass_honours_the_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rec = _Recorder(stderr=_SHOWINFO)
    monkeypatch.setattr(video_mod.subprocess, "run", rec)
    scene_change_times(tmp_path / "v.mp4", 0.4, deadline=time.monotonic() + 5)
    assert 0 < rec.calls[0][1]["timeout"] <= 5
    with pytest.raises(MediaRejected, match="timed out"):
        scene_change_times(tmp_path / "v.mp4", 0.4, deadline=time.monotonic() - 1)
    assert len(rec.calls) == 1  # no ffmpeg started once the budget is spent


# --- real ffmpeg (CI) --------------------------------------------------------------------------


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=120)


def _gps_jpeg(path: Path) -> None:
    from PIL import ExifTags, Image

    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "ExampleCam"
    gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
    gps[ExifTags.GPS.GPSLatitudeRef] = "N"
    gps[ExifTags.GPS.GPSLatitude] = (0.0, 0.0, 0.0)
    Image.new("RGB", (64, 64), (120, 130, 140)).save(path, format="JPEG", exif=exif.tobytes())


@pytest.mark.requires_ffmpeg
def test_strip_removes_cover_art_gps(tmp_path: Path) -> None:
    """An MP4 with a cover picture whose JPEG carries GPS EXIF: only the real video survives."""
    cover = tmp_path / "cover.jpg"
    _gps_jpeg(cover)
    src = tmp_path / "with_cover.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=0x8c8c78:s=160x120:d=1:r=10",
        "-i", str(cover),
        "-map", "0:v", "-map", "1:v",
        "-c:v:0", "mpeg4", "-pix_fmt:v:0", "yuv420p",
        "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
        str(src),
    )  # fmt: skip
    assert b"ExampleCam" in src.read_bytes()  # the fixture really carries the cover's EXIF

    out = tmp_path / "clean.mp4"
    strip_video_metadata(src, out)
    data = out.read_bytes()
    assert b"ExampleCam" not in data and b"Exif\x00\x00" not in data
    streams = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out)],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout  # fmt: skip
    )["streams"]
    assert [s["codec_type"] for s in streams] == ["video"]
    assert streams[0]["codec_name"] == "mpeg4"


@pytest.mark.requires_ffmpeg
def test_mjpeg_video_refused(tmp_path: Path) -> None:
    src = tmp_path / "mjpeg.mov"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=0x8c8c78:s=160x120:d=1:r=10",
        "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-f", "mov", str(src),
    )  # fmt: skip
    with pytest.raises(MediaRejected, match="unsupported video codec"):
        strip_video_metadata(src, tmp_path / "out.mov")
    assert not (tmp_path / "out.mov").exists()


@pytest.mark.requires_ffmpeg
def test_portrait_video_dimensions_rotated(video_fixture: Path, tmp_path: Path) -> None:
    rotated = tmp_path / "portrait.mp4"
    try:  # ffmpeg 6+: a display-matrix input option
        _ffmpeg("-display_rotation", "90", "-i", str(video_fixture), "-c", "copy", str(rotated))
    except subprocess.CalledProcessError:  # older builds: the legacy rotate tag
        _ffmpeg("-i", str(video_fixture), "-c", "copy", "-metadata:s:v:0", "rotate=90",
                str(rotated))  # fmt: skip
    info = probe(rotated)
    assert (info.width, info.height) == (120, 160)
    clean = tmp_path / "clean.mp4"
    strip_video_metadata(rotated, clean)  # the rotation is display data, not metadata: it stays
    assert (probe(clean).width, probe(clean).height) == (120, 160)


def _has_encoder(name: str) -> bool:
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=60
    ).stdout
    return f" {name} " in out


@pytest.mark.requires_ffmpeg
def test_strip_drops_h264_sei_and_output_still_decodes(tmp_path: Path) -> None:
    """x264 writes a user-data SEI (its settings string); the filter must remove it, not break."""
    if not _has_encoder("libx264"):
        pytest.skip("this ffmpeg has no libx264")
    src = tmp_path / "h264.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=0x8c8c78:s=160x120:d=1:r=10",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
    )  # fmt: skip
    assert b"x264 - core" in src.read_bytes()  # the fixture really carries the SEI
    assert probe(src).codec == "h264"

    out = tmp_path / "clean.mp4"
    strip_video_metadata(src, out)
    assert b"x264 - core" not in out.read_bytes()
    assert probe(out).codec == "h264"
    subprocess.run(  # decodes end to end
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-f", "null", "-"],
        check=True, timeout=120,
    )  # fmt: skip
