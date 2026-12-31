"""apple.photos.exif and a folder dated by it."""
import io
import csv
import os
import struct
import time
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import exif
from apple.photos import recover_cache as cache_module
from apple.photos.folder_photos import folder_photos
from exif_files import jpeg_taken, png, tiff_with, video, xmp
from test_powerphotos import A, add_photos, mac, make_library, scratch_root  # noqa: F401

runner = CliRunner()


def unix(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def denver(monkeypatch, tmp_path):
    """A Mac in Denver, where the photos of September 2005 were taken in daylight saving time (UTC-6)."""
    monkeypatch.setenv("TZ", "America/Denver")
    time.tzset()
    monkeypatch.setenv(cache_module.FILE_VARIABLE, str(tmp_path / "cache" / "cache.sqlite"))
    yield
    monkeypatch.undo()
    time.tzset()


def test_the_capture_time_is_read_from_a_jpeg(tmp_path):
    path = jpeg_taken(tmp_path / "a.jpg", "2005:09:30 00:51:40", unix("2006-09-30 06:51:40"))
    assert exif.capture_time(path) == ("2005:09:30 00:51:40", "")


def test_the_offset_is_read_with_it_and_a_time_without_one_is_read_in_this_macs_zone():
    assert exif.utc_of("2005:09:30 00:51:40") == "2005-09-30 06:51:40"  # Denver in September: UTC-6
    assert exif.utc_of("2005:12:30 00:51:40") == "2005-12-30 07:51:40"  # and UTC-7 in winter
    assert exif.utc_of("2005:09:30 00:51:40", "+02:00") == "2005-09-29 22:51:40"
    assert exif.utc_of("2005:09:30 00:51:40", "-05:30") == "2005-09-30 06:21:40"
    assert exif.utc_of("0000:00:00 00:00:00") is None and exif.utc_of("not a time") is None


def test_the_offset_tag_is_read_when_the_file_has_one(tmp_path):
    path = jpeg_taken(tmp_path / "a.jpg", "2005:09:30 00:51:40", 0, offset="+02:00")
    assert exif.capture_time(path) == ("2005:09:30 00:51:40", "+02:00")


def test_a_tiff_based_file_and_a_heic_style_block_are_read_too(tmp_path):
    raw = tmp_path / "a.dng"
    raw.write_bytes(tiff_with("2010:01:02 03:04:05"))
    assert exif.capture_time(raw) == ("2010:01:02 03:04:05", "")
    heic = tmp_path / "a.heic"
    heic.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40 + b"\x00\x00\x00\x06Exif\x00\x00" + tiff_with("2012:05:06 07:08:09"))
    assert exif.capture_time(heic) == ("2012:05:06 07:08:09", "")


def test_a_file_with_no_capture_time_has_none(tmp_path):
    for name, content in (("plain.jpg", b"\xff\xd8\xff\xd9"), ("empty.jpg", b""), ("junk.jpg", b"Exif\x00\x00II*\x00\xff\xff\xff\xff")):
        (tmp_path / name).write_bytes(content)
        assert exif.capture_time(tmp_path / name) is None, name
    assert exif.capture_time(tmp_path / "missing.jpg") is None


def rows_of(result):
    return list(csv.DictReader(io.StringIO(result.stdout)))


def test_a_folder_file_is_dated_by_its_exif_time_not_its_modification_time(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2005-09-30 06:51:40", 100, "IMAG0044.JPG")])  # what Photos filed it under
    folder = tmp_path / "backup"
    jpeg_taken(folder / "IMAG0044.JPG", "2005:09:30 00:51:40", unix("2006-09-30 06:51:40"))  # the backup says a year later
    same = runner.invoke(app, ["photos", "diff", "Source", str(folder), "--fields", "date,size,name", "--diff-mode", "date-source=exif"])
    assert same.exit_code == 0 and "In both: 1." in same.output
    by_mtime = runner.invoke(app, ["photos", "diff", "Source", str(folder), "--fields", "date,size,name"])  # the modification time is the default
    assert by_mtime.exit_code == 1 and "Only in Source: 1. Only in " in by_mtime.output


def test_import_only_missing_does_not_import_a_file_the_library_has_under_its_exif_date(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2005-09-30 06:51:40", 100, "IMAG0044.JPG")])
    folder = tmp_path / "backup"
    jpeg_taken(folder / "IMAG0044.JPG", "2005:09:30 00:51:40", unix("2006-09-30 06:51:40"))
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run", "--diff-mode", "date-source=exif"])
    assert "Imported 0 of 0" in result.output
    again = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run"])
    assert "Imported 0 of 1" in again.output  # by the modification time alone it looks missing


def test_the_capture_time_is_cached_until_the_file_changes(mac, tmp_path, monkeypatch):
    add_photos(mac.libraries["Source"], [A])
    folder = tmp_path / "backup"
    path = jpeg_taken(folder / "a.jpg", "2005:09:30 00:51:40", unix("2006-09-30 06:51:40"))
    reads = []
    real = exif.capture_time
    monkeypatch.setattr(exif, "capture_time", lambda file: reads.append(str(file)) or real(file))
    options = ["photos", "diff", "Source", str(folder), "--fields", "date,size,name", "--diff-mode", "date-source=exif"]
    runner.invoke(app, options)
    runner.invoke(app, options)
    assert reads == [str(path)]  # the second run used the cache
    other = jpeg_taken(folder / "b.jpg", "2004:01:01 00:00:00", unix("2006-09-30 06:51:40") + 5)  # a new file: the folder is listed again
    runner.invoke(app, options)
    assert reads == [str(path), str(other)]  # only the new one is opened
    runner.invoke(app, [*options, "--refresh"])
    assert len(reads) == 4  # a refresh opens them all again


def test_a_video_and_a_file_with_no_exif_keep_their_modification_time(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-01 10:00:00", 100, "clip.mov"), ("2018-03-02 11:00:00", 100, "plain.jpg")])
    folder = tmp_path / "backup"
    for name, when in (("clip.mov", "2018-03-01 10:00:00"), ("plain.jpg", "2018-03-02 11:00:00")):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"x" * 100)
        os.utime(folder / name, (unix(when), unix(when)))
    result = runner.invoke(app, ["photos", "diff", "Source", str(folder), "--fields", "date,size,name", "--diff-mode", "date-source=exif"])
    assert result.exit_code == 0


def test_the_default_does_not_open_the_files(mac, tmp_path, monkeypatch):
    add_photos(mac.libraries["Source"], [A])
    folder = tmp_path / "backup"
    jpeg_taken(folder / "a.jpg", "2005:09:30 00:51:40", unix("2006-09-30 06:51:40"))
    reads = []
    monkeypatch.setattr(exif, "capture_time", lambda file: reads.append(str(file)))
    runner.invoke(app, ["photos", "diff", "Source", str(folder), "--fields", "date,size,name"])
    assert reads == []


def test_a_refresh_narrowed_by_name_opens_only_the_named_files_and_keeps_the_cache_of_the_others(mac, tmp_path, monkeypatch):
    add_photos(mac.libraries["Source"], [A])
    folder = tmp_path / "backup"
    first = jpeg_taken(folder / "a.jpg", "2005:09:30 00:51:40", unix("2006-09-30 06:51:40"))
    second = jpeg_taken(folder / "b.jpg", "2004:01:01 00:00:00", unix("2006-09-30 06:51:40") + 5)
    reads = []
    real = exif.capture_time
    monkeypatch.setattr(exif, "capture_time", lambda file: reads.append(str(file)) or real(file))
    options = ["photos", "diff", "Source", str(folder), "--fields", "date,size,name", "--diff-mode", "date-source=exif"]
    runner.invoke(app, options)
    assert sorted(reads) == [str(first), str(second)]
    del reads[:]
    runner.invoke(app, [*options, "--name", "a", "--refresh"])
    assert reads == [str(first)]  # the named file is opened again, the other is not
    del reads[:]
    runner.invoke(app, options)
    assert reads == []  # the other's capture time is still cached
    runner.invoke(app, [*options, "--name", "b"])  # without a refresh, only the named file would be opened, and it is cached
    assert reads == []


SECONDS_1904 = 2082844800  # from 1904, which a movie header counts from, to 1970


def test_a_video_is_dated_by_the_date_an_iphone_writes_or_else_by_its_header(tmp_path):
    header = int(unix("2018-06-01 20:00:00")) + SECONDS_1904
    cases = {
        "iphone.MOV": (video(header, "2018-06-01T14:00:00-0600"), ("2018:06:01 14:00:00", "-06:00")),
        "colon.mov": (video(header, "2018-06-01T14:00:00.250+05:30"), ("2018:06:01 14:00:00", "+05:30")),
        "zulu.mov": (video(header, "2018-06-01T14:00:00Z"), ("2018:06:01 14:00:00", "+00:00")),
        "unreadable-date.mov": (video(header, "last summer"), ("2018:06:01 20:00:00", "+00:00")),
        "camera.mp4": (video(header), ("2018:06:01 20:00:00", "+00:00")),
        "long.mp4": (video(header, version=1, wide=True), ("2018:06:01 20:00:00", "+00:00")),
        "never-set.mp4": (video(0), None),
        "wrong-epoch.mp4": (video(header - SECONDS_1904), None),
        "cut-off.mov": (video(header)[:5030], None),
        "junk.mov": (b"\0\0\0\2junk" * 9, None),
        "empty.mov": (b"", None),
        "old.avi": (b"RIFF\0\0\0\0AVI LIST", None),
    }
    for name, (content, expected) in cases.items():
        (tmp_path / name).write_bytes(content)
        assert exif.capture_time(tmp_path / name) == expected, name


def test_a_folder_dates_its_videos_by_their_own_metadata_when_asked_for(tmp_path):
    path = tmp_path / "in" / "clip.mov"
    path.parent.mkdir()
    path.write_bytes(video(0, "2018-12-31T22:00:00-0600"))
    os.utime(path, (unix("2024-05-05 00:00:00"),) * 2)
    dates = [[key[0] for key in folder_photos(tmp_path / "in", exif=exif_asked).visible] for exif_asked in (True, True, False)]  # the second from the cache
    assert dates == [["2019-01-01 04:00:00"], ["2019-01-01 04:00:00"], ["2024-05-05 00:00:00"]]


def test_a_png_is_dated_by_its_exif_or_else_its_xmp(tmp_path):
    exif_chunk = (b"eXIf", tiff_with("2018:06:01 14:00:00", offset="-06:00"))
    created = xmp('xmp:CreateDate="2017-01-02T03:04:05+01:00"/>')
    cases = {
        "screenshot.png": (png(exif_chunk), ("2018:06:01 14:00:00", "-06:00")),
        "both.png": (png(created, exif_chunk), ("2018:06:01 14:00:00", "-06:00")),
        "attribute.png": (png(created), ("2017:01:02 03:04:05", "+01:00")),
        "element.png": (png(xmp("><xmp:CreateDate>2017-01-02T03:04</xmp:CreateDate></rdf:Description>")), ("2017:01:02 03:04:00", "")),
        "compressed.png": (png(xmp('xmp:CreateDate="2017-01-02T03:04:05Z"/>', compressed=True)), ("2017:01:02 03:04:05", "+00:00")),
        "taken-first.png": (png(xmp('xmp:CreateDate="2020-01-01T00:00:00" photoshop:DateCreated="2016-01-01T00:00:00"/>')), ("2016:01:01 00:00:00", "")),
        "only-a-day.png": (png(xmp('photoshop:DateCreated="2016-01-01"/>')), None),
        "saved.png": (png((b"tEXt", b"Creation Time\x002018:06:01 14:00:00"), (b"tIME", struct.pack(">HBBBBB", 2018, 6, 1, 14, 0, 0))), None),
        "bare.png": (png(), None),
        "cut-off.png": (png(exif_chunk)[:-40], None),
        "damaged.png": (png((b"iTXt", b"XML:com.adobe.xmp\0\1\0\0\0not zlib")), None),
    }
    for name, (content, expected) in cases.items():
        (tmp_path / name).write_bytes(content)
        assert exif.capture_time(tmp_path / name) == expected, name


def test_a_file_an_earlier_version_found_no_date_in_is_read_again_once(tmp_path, monkeypatch):
    path = tmp_path / "in" / "a.png"
    path.parent.mkdir()
    path.write_bytes(png((b"eXIf", tiff_with("2018:06:01 14:00:00", offset="+00:00"))))
    (path.parent / "none.png").write_bytes(png())
    for file in path.parent.iterdir():
        os.utime(file, (unix("2024-05-05 00:00:00"),) * 2)
    key = cache_module.fingerprint("exif", str(path.parent.resolve()))
    cache_module.Cache().put(key, {str(file.resolve()): [int(file.stat().st_mtime), file.stat().st_size] for file in path.parent.iterdir()})
    assert ("2018-06-01 14:00:00", str(path.stat().st_size), "a.png") in folder_photos(path.parent, exif=True).visible
    monkeypatch.setattr(exif, "capture_time", lambda file: pytest.fail(f"{file} was opened again"))
    assert sorted(key[0] for key in folder_photos(path.parent, exif=True).visible) == ["2018-06-01 14:00:00", "2024-05-05 00:00:00"]


def test_a_video_with_no_picture_in_it_is_told_from_a_short_or_fragmented_one(tmp_path):
    from exif_files import box
    cases = {
        "failed.MOV": (video(0, media=10), True),  # what a recording that failed leaves: Photos refuses it
        "one-frame.MOV": (video(0, media=40000), False),  # a frame or two, but a picture
        "fragmented.mp4": (box(b"ftyp", b"isom") + box(b"moov", b"") + b"".join(box(b"moof", b"") + box(b"mdat", b"\0" * 3000) for _ in range(3)), False),  # says it lasts 0
        "nothing.mp4": (box(b"ftyp", b"isom") + box(b"moov", b""), True),
        "old.avi": (b"RIFF\0\0\0\0AVI LIST", False),
        "vcd.mpg": (b"\0\0\1\xba" + b"\0" * 100, False),
        "photo.jpg": (b"\xff\xd8\xff\xd9", False),
    }
    for name, (content, empty) in cases.items():
        (tmp_path / name).write_bytes(content)
        assert exif.is_empty_video(tmp_path / name) is empty, name
    assert exif.is_empty_video(tmp_path / "missing.mov") is False
