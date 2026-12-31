"""The time a photo or video says it was taken, read from the file's own metadata, which is the time Photos files it under.

A file's modification time is only what a copy or a backup kept, and for a photo whose camera clock was wrong, or whose date was
corrected later, it is not the time Photos gives the photo on import. EXIF holds the capture time as the camera's wall clock, with
no time zone (newer files also have an offset); Photos reads it in the time zone the Mac is in, so that is how it is read here.

Read: JPEG, HEIC and other files that carry an Exif block, and TIFF-based files (DNG and most raw formats) whose own header is
the TIFF header; PNG, whose `eXIf` chunk is such a block (a screenshot of an iPhone has one) and whose XMP can say when the picture was
made (its text entries and its modification stamp are not read: they are mostly when the file was saved); and QuickTime and MP4 videos (MOV, MP4, M4V, 3GP), whose `moov` box has the date an iPhone writes, with its offset
(`com.apple.quicktime.creationdate`), or else the movie header's creation time, in UTC. A file with no readable capture time (a GIF,
an AVI) has none, and its modification time stands in.
"""
import io
import os
import re
import struct
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Dict, Iterator, Optional, Tuple

from apple.photos import powerphotos as pp

READ_BYTES = 1 << 20  # the Exif block is at the start of the file, or just after its header in HEIC
EXIF_IFD, DATE_TIME, DATE_TIME_ORIGINAL, DATE_TIME_DIGITIZED = 0x8769, 0x0132, 0x9003, 0x9004
OFFSET_ORIGINAL, OFFSET_DIGITIZED = 0x9011, 0x9012
PNG = b"\x89PNG\r\n\x1a\n"
XMP_DATES = (b"exif:DateTimeOriginal", b"photoshop:DateCreated", b"xmp:CreateDate")  # the one to take first
EMPTY_VIDEO = 4096  # bytes of media data under which a video holds no picture: a recording that failed leaves a few; a real one has tens of KB
QUICKTIME_BOXES = (b"ftyp", b"wide", b"mdat", b"moov", b"free", b"skip")  # what a QuickTime or MP4 file can start with
QUICKTIME_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)  # what a movie header counts its seconds from
CREATION_DATE = b"com.apple.quicktime.creationdate"
SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}


def tiff_start(data: bytes) -> Optional[int]:
    """Where the TIFF header of the Exif block is: at the start for a TIFF-based file, after `Exif\\0\\0` in a JPEG or HEIC."""
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return 0
    at = data.find(b"Exif\x00\x00")
    while at != -1:
        if data[at + 6:at + 10] in (b"II*\x00", b"MM\x00*"):
            return at + 6
        at = data.find(b"Exif\x00\x00", at + 1)
    return None


def read_ifd(data: bytes, start: int, offset: int, order: str) -> Dict[int, Tuple[int, int, int]]:
    """tag -> (type, count, where its value is in data) for the entries of the IFD at offset (from start)."""
    entries: Dict[int, Tuple[int, int, int]] = {}
    at = start + offset
    try:
        (number,) = struct.unpack_from(order + "H", data, at)
        for index in range(min(number, 512)):
            tag, kind, count = struct.unpack_from(order + "HHI", data, at + 2 + 12 * index)
            value_at = at + 2 + 12 * index + 8
            if SIZES.get(kind, 1) * count > 4:
                (value_at,) = struct.unpack_from(order + "I", data, value_at)
                value_at += start
            entries[tag] = (kind, count, value_at)
    except struct.error:
        pass
    return entries


def text_of(data: bytes, entry: Optional[Tuple[int, int, int]]) -> str:
    if entry is None or entry[0] != 2:
        return ""
    return data[entry[2]:entry[2] + entry[1]].split(b"\x00")[0].decode("ascii", "replace").strip()


def iso_time(text: str) -> Optional[Tuple[str, str]]:
    """capture_time's form of a date as `2018-06-01T14:00:00-06:00`, whose seconds and offset (`Z`, `-0600`) can be left out; None
    for anything else, a date with no time included."""
    found = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)T(\d\d:\d\d)(:\d\d)?(?:\.\d+)?(?:(Z)|([+-]\d\d):?(\d\d))?", text.strip())
    if not found:
        return None
    year, month, day, clock, seconds, zulu, hours, minutes = found.groups()
    return f"{year}:{month}:{day} {clock}{seconds or ':00'}", "+00:00" if zulu else f"{hours}:{minutes}" if hours else ""


def xmp_time(packet: bytes) -> Optional[Tuple[str, str]]:
    """The date in an XMP packet, whose properties are written as attributes or as elements."""
    for name in XMP_DATES:
        for value in re.findall(re.escape(name) + rb"""(?:\s*=\s*["']|\s*>)([^"'<]*)""", packet):
            taken = iso_time(value.decode("ascii", "replace"))
            if taken:
                return taken
    return None


def png_time(path: Path) -> Optional[Tuple[str, str]]:
    """capture_time for a PNG: from its Exif, or else its XMP. The chunks are stepped through, as either can come after the picture."""
    from_xmp = None
    try:
        with open(path, "rb") as handle:
            end, at = os.fstat(handle.fileno()).st_size, len(PNG)
            while at + 12 <= end:
                handle.seek(at)
                size, kind = struct.unpack(">I4s", handle.read(8))
                if at + 12 + size > end:  # cut off
                    break
                if kind == b"eXIf" and size <= READ_BYTES:
                    taken = tiff_time(handle.read(size))
                    if taken:
                        return taken
                elif kind == b"iTXt" and size <= READ_BYTES:
                    keyword, _, rest = handle.read(size).partition(b"\0")
                    if keyword == b"XML:com.adobe.xmp" and len(rest) > 2:
                        text = rest[2:].split(b"\0", 2)[-1]  # after the language and the translated keyword
                        from_xmp = from_xmp or xmp_time(zlib.decompress(text) if rest[0] else text)
                at += size + 12
    except (OSError, struct.error, zlib.error):
        pass
    return from_xmp


def is_empty_video(path: Path) -> bool:
    """Whether a QuickTime or MP4 video holds no picture: less than EMPTY_VIDEO bytes in its media data (all of its mdat boxes, as a
    fragmented MP4 has several). Photos refuses such a file as an unrecognized format. Its length is not what tells: a real clip can
    be a frame or two long, and a fragmented MP4 says its length is 0. Any other file, an AVI or an MPEG one, is not empty."""
    if pp.media_of(Path(path).name) != "videos":
        return False
    try:
        with open(path, "rb") as handle:
            end = os.fstat(handle.fileno()).st_size
            if handle.read(8)[4:8] not in QUICKTIME_BOXES:
                return False
            return sum(stop - start for kind, start, stop in boxes(handle, 0, end) if kind == b"mdat") < EMPTY_VIDEO
    except (OSError, struct.error):
        return False


def boxes(handle: BinaryIO, start: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    """(type, where its content starts, where it ends) of each box from start to end; only the headers are read, so the video itself,
    which mostly comes before the metadata, is stepped over."""
    while start + 8 <= end:
        handle.seek(start)
        size, kind = struct.unpack(">I4s", handle.read(8))
        header = 8
        if size == 1:
            (size,) = struct.unpack(">Q", handle.read(8))
            header = 16
        elif size == 0:  # to the end of the file
            size = end - start
        if size < header:
            return
        yield kind, start + header, min(start + size, end)
        start += size


def creation_date(meta: bytes) -> str:
    """The value of com.apple.quicktime.creationdate in the content of a QuickTime `meta` box (its names in `keys`, each value in the
    `ilst` box numbered as its name is), or ""."""
    listed, number = io.BytesIO(meta), 0
    parts = {kind: (start, end) for kind, start, end in boxes(listed, 0, len(meta))}
    if b"keys" not in parts or b"ilst" not in parts:
        return ""
    at = parts[b"keys"][0] + 8  # after the version and the count
    while at + 8 <= parts[b"keys"][1]:
        (size,) = struct.unpack_from(">I", meta, at)
        if size < 8:
            return ""
        number += 1
        if meta[at + 8:at + size] == CREATION_DATE:
            break
        at += size
    else:
        return ""
    for kind, start, end in boxes(listed, *parts[b"ilst"]):
        if struct.unpack(">I", kind)[0] == number:
            for inner, value, stop in boxes(listed, start, end):
                if inner == b"data":
                    return meta[value + 8:stop].decode("utf-8", "replace").strip()
    return ""


def video_time(path: Path) -> Optional[Tuple[str, str]]:
    """capture_time for a QuickTime or MP4 video."""
    header = None
    try:
        with open(path, "rb") as handle:
            movie = next(((start, end) for kind, start, end in boxes(handle, 0, os.fstat(handle.fileno()).st_size) if kind == b"moov"), None)
            for kind, start, end in list(boxes(handle, *movie)) if movie else []:
                handle.seek(start)
                if kind == b"meta" and end - start <= READ_BYTES:
                    written = iso_time(creation_date(handle.read(end - start)))
                    if written:
                        return written
                elif kind == b"mvhd":
                    content = handle.read(12)
                    (header,) = struct.unpack_from(">Q" if content[:1] == b"\x01" else ">I", content, 4)
        taken = QUICKTIME_EPOCH + timedelta(seconds=header or 0)
    except (OSError, struct.error, OverflowError):
        return None
    # none was written (0), or it counts from another year than 1904: neither is when the video was taken
    return (taken.strftime("%Y:%m:%d %H:%M:%S"), "+00:00") if taken.year >= 1970 else None


def capture_time(path: Path) -> Optional[Tuple[str, str]]:
    """(the capture time as the file writes it, `YYYY:MM:DD HH:MM:SS`, and its UTC offset as `+HH:MM` or "" when it has none),
    or None when the file has no capture time we can read."""
    if pp.media_of(path.name) == "videos":
        return video_time(path)
    try:
        with open(path, "rb") as handle:
            data = handle.read(READ_BYTES)
    except OSError:
        return None
    return png_time(path) if data.startswith(PNG) else tiff_time(data)


def tiff_time(data: bytes) -> Optional[Tuple[str, str]]:
    """capture_time from the Exif block in data."""
    start = tiff_start(data)
    if start is None:
        return None
    order = "<" if data[start:start + 2] == b"II" else ">"
    try:
        (first,) = struct.unpack_from(order + "I", data, start + 4)
    except struct.error:
        return None
    main = read_ifd(data, start, first, order)
    inner = {}
    if EXIF_IFD in main:
        try:
            (pointer,) = struct.unpack_from(order + "I", data, main[EXIF_IFD][2])
            inner = read_ifd(data, start, pointer, order)
        except struct.error:
            pass
    for tag, offset_tag, where in ((DATE_TIME_ORIGINAL, OFFSET_ORIGINAL, inner), (DATE_TIME_DIGITIZED, OFFSET_DIGITIZED, inner), (DATE_TIME, None, main)):
        taken = text_of(data, where.get(tag))
        if taken and not taken.startswith("0000"):
            return taken, text_of(data, where.get(offset_tag)) if offset_tag else ""
    return None


def utc_of(taken: str, offset: str = "") -> Optional[str]:
    """The capture time as the databases keep it, `YYYY-MM-DD HH:MM:SS` in UTC: the offset says what zone the camera was in,
    and without one the time is read in this Mac's time zone (with its daylight saving on that date), as Photos reads it."""
    try:
        naive = datetime.strptime(taken, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    try:
        if offset:
            sign = -1 if offset.startswith("-") else 1
            hours, _, minutes = offset.lstrip("+-").partition(":")
            aware = naive.replace(tzinfo=timezone(sign * timedelta(hours=int(hours), minutes=int(minutes or 0))))
        else:
            aware = naive.astimezone()
    except (ValueError, OverflowError, OSError):
        return None
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
