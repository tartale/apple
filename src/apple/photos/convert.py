"""Videos Photos cannot read, converted to MP4 (H.264 video, AAC sound) so that they can be imported.

Photos reads what macOS's AVFoundation reads: QuickTime and MP4 files, and AVI ones, with H.264, HEVC, MPEG-4, Motion JPEG, ProRes
or DV video. An MPEG-1 or MPEG-2 file (a Video CD's, an old camera's, a DVD's .vob), or an AVI with another codec, it refuses as an
unrecognized format. Such a file is told by what ffmpeg finds in it, not by its name, and converted with ffmpeg into a scratch
folder: square pixels (a Video CD's are not), frames and sound timed afresh (an MPEG stream's own times can run apart), and the
original's metadata (a title, a comment) with the original's date as the video's creation date and the file's time, so Photos files it
where the original belongs, and a comment that says what it was converted from (`converted from vcd.mpeg (264,206 bytes)`). The original is
never changed. An MP4 or QuickTime video that is only named as an MPEG file (video.mpeg), which Photos refuses for its name, is rewrapped:
its video and sound copied into a .mp4 as they are, with the same date and comment, and nothing encoded again. ffmpeg is the one imageio-ffmpeg brings (IMAGEIO_FFMPEG_EXE names another), so nothing is to be installed by hand.
"""
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

CHECKED = (".avi", ".mpg", ".mpeg")  # the video files that can be in a format Photos cannot read; QuickTime and MP4 files it reads
READ_CONTAINERS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2", "avi"}  # in the format ffmpeg names
READ_CODECS = {"h264", "hevc", "mpeg4", "mjpeg", "prores", "dvvideo", "h263"}


class Failed(Exception):
    """ffmpeg could not convert the file: the message says why."""


def ffmpeg() -> str:
    """The ffmpeg program: imageio-ffmpeg's own, or the one IMAGEIO_FFMPEG_EXE names."""
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def may_need(path: Path) -> bool:
    """Whether the file is of a kind that can be in a format Photos cannot read (looked at no further than its name)."""
    return Path(path).suffix.lower() in CHECKED


CONVERT, REWRAP, UNREADABLE = "convert", "rewrap", "unreadable"
NAMED_BY_KIND = (".mpg", ".mpeg")  # an ending Photos goes by: it reads such a file as MPEG, whatever is in it


def needs_converting(path: Path) -> Optional[str]:
    """What the video needs for Photos to read it, as ffmpeg describes the file (`Input #0, mpeg, from ...` and `Stream #0:0: Video:
    mpeg1video, ...`): CONVERT when its container or its video codec is not one AVFoundation reads; REWRAP when they are, but its name
    ends as an MPEG file's (an MP4 named video.mpeg, as an Android phone sends one in Messages), which Photos takes for MPEG and
    refuses; UNREADABLE when ffmpeg cannot read it either; None when Photos reads it as it is."""
    if not may_need(path):
        return None
    report = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr  # with no output named, it describes the input
    container = re.search(r"^Input #0, ([^ ]+), from", report, re.MULTILINE)
    if not container:
        return UNREADABLE
    codecs = {codec for codec in re.findall(r"Stream #0:\d+\S*: Video: (\w+)", report) if codec != "none"}
    if not (set(container.group(1).split(",")) & READ_CONTAINERS) or not codecs <= READ_CODECS:
        return CONVERT
    return REWRAP if Path(path).suffix.lower() in NAMED_BY_KIND else None


def convert(path: Path, folder: Path, when: Optional[float] = None, rewrap: bool = False) -> Path:
    """An MP4 of the video in folder, named as it is with .mp4, dated when (unix seconds; the original's modification time without it).
    With rewrap its video and sound are copied as they are into the MP4, not encoded again: for a file Photos only took for another kind."""
    when = Path(path).stat().st_mtime if when is None else when
    target = folder / (Path(path).stem + ".mp4")
    number = 1
    while target.exists():
        number += 1
        target = folder / f"{Path(path).stem}-{number}.mp4"
    stamp = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    encode = ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"] if rewrap else [
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1,setpts=N/FRAME_RATE/TB", "-af", "asetpts=N/SR/TB",
        "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
    ]
    result = subprocess.run([
        ffmpeg(), "-nostdin", "-loglevel", "error", "-y", "-fflags", "+genpts", "-i", str(path), *encode,
        "-map_metadata", "0", "-movflags", "+faststart", "-metadata", f"creation_time={stamp}",
        "-metadata", f"comment={'rewrapped' if rewrap else 'converted'} from {Path(path).name} ({Path(path).stat().st_size:,} bytes)", str(target),
    ], capture_output=True, text=True)
    if result.returncode or not target.exists():
        target.unlink(missing_ok=True)
        raise Failed((result.stderr or "ffmpeg failed").strip().splitlines()[-1] if (result.stderr or "").strip() else "ffmpeg failed")
    os.utime(target, (when, when))
    return target
