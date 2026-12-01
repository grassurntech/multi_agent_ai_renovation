"""Generate the tiny media fixtures in ``tests/fixtures/media``.

Every file is synthetic: flat colours, no people, no real places. Location tags are all ``0,0``.
The MP4 and MOV need ffmpeg; without it those are skipped with a message (the video tests
generate them on the fly when ffmpeg is present and the committed copies are missing).

Usage: ``uv run python scripts/make_test_media.py [out_dir]``
"""

import io
import shutil
import subprocess
import sys
from pathlib import Path

import pillow_heif
from PIL import ExifTags, Image

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "media"
ISO6709_ZERO = "+00.0000+000.0000/"


def _gps_exif() -> bytes:
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "ExampleCam"
    gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
    gps[ExifTags.GPS.GPSLatitudeRef] = "N"
    gps[ExifTags.GPS.GPSLatitude] = (0.0, 0.0, 0.0)
    gps[ExifTags.GPS.GPSLongitudeRef] = "E"
    gps[ExifTags.GPS.GPSLongitude] = (0.0, 0.0, 0.0)
    return exif.tobytes()


def _flat(size: tuple[int, int] = (64, 48)) -> Image.Image:
    return Image.new("RGB", size, (150, 140, 120))


def make_jpeg_gps(path: Path) -> None:
    _flat().save(path, format="JPEG", quality=90, exif=_gps_exif())


def make_heic_gps(path: Path) -> None:
    pillow_heif.register_heif_opener()
    _flat().save(path, format="HEIF", exif=_gps_exif())


def make_png_named_jpg(path: Path) -> None:
    _flat().save(path, format="PNG")


def make_truncated_jpeg(path: Path) -> None:
    buf = io.BytesIO()
    _flat().save(buf, format="JPEG", quality=90)
    data = buf.getvalue()
    path.write_bytes(data[: len(data) // 2])


def make_text_named_mp4(path: Path) -> None:
    path.write_text("not a video, just text\n", encoding="utf-8")


def make_mp4_location(path: Path) -> None:
    """3 s, 160x120, one flat colour (no scene changes), with ISO6709 location tags."""
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x8c8c78:s=160x120:d=3:r=10",
            "-c:v", "mpeg4", "-pix_fmt", "yuv420p",
            "-metadata", f"location={ISO6709_ZERO}",
            "-metadata", f"com.apple.quicktime.location.ISO6709={ISO6709_ZERO}",
            "-movflags", "use_metadata_tags",
            str(path.resolve()),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip


def make_mov_location(path: Path) -> None:
    """Like the MP4 but a QuickTime ``.mov`` with a classic ``©xyz`` location atom."""
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x8c8c78:s=160x120:d=3:r=10",
            "-c:v", "mpeg4", "-pix_fmt", "yuv420p",
            "-metadata", f"location={ISO6709_ZERO}",
            "-f", "mov",
            str(path.resolve()),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip


IMAGE_FIXTURES = {
    "photo_gps.jpg": make_jpeg_gps,
    "photo_gps.heic": make_heic_gps,
    "png_named.jpg": make_png_named_jpg,
    "truncated.jpg": make_truncated_jpeg,
    "text_named.mp4": make_text_named_mp4,
}
VIDEO_FIXTURES = {"video_gps.mp4": make_mp4_location, "video_gps.mov": make_mov_location}


def main(out_dir: Path = DEFAULT_OUT) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, make in IMAGE_FIXTURES.items():
        make(out_dir / name)
    for name, make_video in VIDEO_FIXTURES.items():
        if shutil.which("ffmpeg"):
            make_video(out_dir / name)
        else:
            print(f"ffmpeg not found: skipped {name}", file=sys.stderr)


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT)
