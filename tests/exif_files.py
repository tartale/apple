"""Files with the capture time in their EXIF block, as a camera writes it."""
import os
import struct
import zlib
from pathlib import Path


def tiff_with(taken: str, offset: str = "", tag: int = 0x9003) -> bytes:
    """A little-endian TIFF block whose Exif IFD has the capture time (and its UTC offset when given)."""
    text = taken.encode() + b"\x00"
    offset_text = offset.encode() + b"\x00" if offset else b""
    entries = 1 + (1 if offset else 0)
    ifd0_at, exif_at = 8, 8 + 2 + 12 + 4
    data_at = exif_at + 2 + 12 * entries + 4
    blob = struct.pack("<2sHI", b"II", 42, ifd0_at)
    blob += struct.pack("<H", 1) + struct.pack("<HHII", 0x8769, 4, 1, exif_at) + struct.pack("<I", 0)
    blob += struct.pack("<H", entries) + struct.pack("<HHII", tag, 2, len(text), data_at)
    if offset:
        blob += struct.pack("<HHII", {0x9003: 0x9011, 0x9004: 0x9012}[tag], 2, len(offset_text), data_at + len(text))
    blob += struct.pack("<I", 0) + text + offset_text
    return blob


def jpeg_taken(path: Path, taken: str, mtime: float, offset: str = "", size: int = 100) -> Path:
    """A JPEG whose EXIF says it was taken at `taken` (YYYY:MM:DD HH:MM:SS), padded to the size, with this modification time."""
    body = b"Exif\x00\x00" + tiff_with(taken, offset)
    data = b"\xff\xd8" + b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body + b"\xff\xd9"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data + b"\x00" * max(size - len(data), 0))
    os.utime(path, (mtime, mtime))
    return path


def box(kind: bytes, content: bytes, wide: bool = False) -> bytes:
    """A box of a QuickTime or MP4 file; wide writes its size in 64 bits, as a file does for a large one."""
    return struct.pack(">I4sQ", 1, kind, len(content) + 16) + content if wide else struct.pack(">I4s", len(content) + 8, kind) + content


def video(created: int = 0, date: str = "", version: int = 0, wide: bool = False, media: int = 5000) -> bytes:
    """A video whose movie header was created that many seconds after 1904, with the date an iPhone writes, after the video itself."""
    header = struct.pack(">B3xQQ", 1, created, created) if version else struct.pack(">B3xII", 0, created, created)
    names = [b"com.apple.quicktime.make", b"com.apple.quicktime.creationdate"]
    values = [b"Apple", date.encode()]
    keys = box(b"keys", struct.pack(">II", 0, len(names)) + b"".join(box(b"mdta", name) for name in names))
    listed = box(b"ilst", b"".join(box(struct.pack(">I", number), box(b"data", struct.pack(">II", 1, 0) + value)) for number, value in enumerate(values, 1)))
    meta = box(b"meta", box(b"hdlr", b"\0" * 24) + keys + listed) if date else b""
    return box(b"ftyp", b"qt  \0\0\0\0qt  ") + box(b"mdat", b"\0" * media, wide) + box(b"moov", box(b"mvhd", header + b"\0" * 80) + box(b"trak", b"\0" * 40) + meta)


def png(*chunks) -> bytes:
    """A one-pixel PNG with these (type, content) chunks after its picture."""
    parts = [(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)), (b"IDAT", zlib.compress(b"\0\0")), *chunks, (b"IEND", b"")]
    return b"\x89PNG\r\n\x1a\n" + b"".join(struct.pack(">I", len(content)) + kind + content + struct.pack(">I", zlib.crc32(kind + content)) for kind, content in parts)


def xmp(properties: str, compressed: bool = False) -> tuple:
    """The chunk of a PNG that holds an XMP packet with these attributes."""
    packet = f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" {properties}</rdf:RDF></x:xmpmeta>'.encode()
    return b"iTXt", b"XML:com.adobe.xmp\0" + bytes([compressed, 0]) + b"\0\0" + (zlib.compress(packet) if compressed else packet)
