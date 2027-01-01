"""`redate`: the date of a set of a library's photos, from their backup files' times or moved to a given date, set through Photos."""
import calendar
import os
import time

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import powerphotos as pp
from apple.photos import recover as recover_module
from test_powerphotos import add_photos, mac, make_library, no_waiting, scratch_root  # noqa: F401

runner = CliRunner()
RESET = "2003-01-01"  # what a camera whose clock was reset says


def unix(text: str) -> int:
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def camera(mac, monkeypatch, tmp_path):
    """Source holds a trip a camera with its clock reset dated 2003-01-01 (and a photo of another day), and a backup that kept each
    file's time as it was taken; Photos sets dates in Source's database."""
    add_photos(mac.libraries["Source"], [
        (f"{RESET} 09:00:00", 100, "trip 001.jpg"), (f"{RESET} 09:05:00", 200, "trip 002.jpg"), (f"{RESET} 10:00:00", 300, "trip 003.jpg"),
        ("2006-05-05 12:00:00", 400, "other.jpg"),
    ])
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "copy").mkdir()
    for name, size, when in (("trip 001.jpg", 100, "2006-10-14 09:00:00"), ("trip 002_AbCdEfGhIjKlMnOpQrStUvWxYz01.jpg", 200, "2006-10-14 09:05:00"),
                             ("copy/trip 001.jpg", 100, f"{RESET} 09:00:00")):  # a copy that took the camera's date: passed over
        path = backup / name
        path.write_bytes(b"x" * size)
        os.utime(path, (unix(when), unix(when)))
    monkeypatch.setenv("FAKE_PHOTOS_LIBRARY", str(mac.libraries["Source"]))
    monkeypatch.setattr(recover_module, "OPEN_WAIT_SECONDS", 0)
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda *args: True)
    monkeypatch.setenv("FAKE_LSOF", f"{mac.libraries['Source']}/database/Photos.sqlite")  # Photos has it open
    return backup


def redate(*args):
    return runner.invoke(app, ["photos", "redate", *map(str, args)])


def dates(mac):
    return {key[2]: key[0] for key in pp.library_photos(mac.libraries["Source"]).visible}


def said(result):
    return " ".join(result.output.split())


def test_from_files_gives_each_photo_its_backup_file_s_time(mac, camera):
    result = redate("Source", "--name", "trip*", "--from-files", camera)
    text = said(result)
    assert result.exit_code == 0, result.output
    assert dates(mac) == {"trip 001.jpg": "2006-10-14 09:00:00", "trip 002.jpg": "2006-10-14 09:05:00", "trip 003.jpg": f"{RESET} 10:00:00", "other.jpg": "2006-05-05 12:00:00"}
    assert "trip 003.jpg 2003-01-01 10:00:00 -> left as it is (no file of its name and size)" in text  # the fingerprint aside, trip 002 is found
    assert "2 photos to redate (into 2006), 0 right already, 1 left as they are" in text and "Source: Photos set 2 of 2 dates; 2 are so in the library's database" in text
    assert [call[0] for call in mac.calls("redate-photos.applescript")][0] == ["UUID1\t2006\t10\t14\t9\t0\t0", "UUID2\t2006\t10\t14\t9\t5\t0"]


def test_to_moves_the_set_keeping_order_and_spacing(mac, camera):
    result = redate("Source", "--name", "trip*", "--since", RESET, "--until", RESET, "--to", "2006-10-14 08:00")
    assert result.exit_code == 0, result.output
    assert {name: when for name, when in dates(mac).items() if name.startswith("trip")} == {
        "trip 001.jpg": "2006-10-14 08:00:00", "trip 002.jpg": "2006-10-14 08:05:00", "trip 003.jpg": "2006-10-14 09:00:00"}


def test_a_dry_run_lists_by_name_and_changes_nothing_and_needs_no_mac(mac, camera, monkeypatch):
    from apple import platform as apple_platform
    monkeypatch.setattr(apple_platform, "is_macos", lambda: False)
    result = redate(mac.libraries["Source"], "--name", "trip*", "--to", "2006-10-14", "--dry-run")  # a path: a name needs PowerPhotos
    lines = [line for line in result.output.splitlines() if line.startswith("trip")]
    assert result.exit_code == 0 and [line.split()[1] for line in lines] == ["001.jpg", "002.jpg", "003.jpg"]
    assert "->  2006-10-14 00:00:00" in lines[0] and "[dry run]" in result.output
    assert dates(mac)["trip 001.jpg"] == f"{RESET} 09:00:00" and mac.calls("redate-photos.applescript") == []


def test_what_is_asked_wrongly_is_refused(mac, camera):
    assert redate("Source", "--name", "trip*").exit_code == 2  # no new date
    assert redate("Source", "--name", "trip*", "--to", "2006-10-14", "--from-files", camera).exit_code == 2  # two
    assert redate("Source", "--to", "2006-10-14").exit_code == 2  # every photo of the library
    assert redate("Source", "--name", "trip*", "--to", "October").exit_code == 2
    nothing = redate("Source", "--name", "nope*", "--to", "2006-10-14")
    assert nothing.exit_code == 1 and "No photo is chosen" in nothing.output


def test_a_photo_photos_does_not_redate_is_said_and_fails_the_run(mac, camera, monkeypatch):
    monkeypatch.setenv("FAKE_REDATE_MISSING", "UUID2")
    result = redate("Source", "--name", "trip*", "--from-files", camera)
    assert result.exit_code == 1 and "Photos has no photo UUID2" in said(result) and "Photos set 1 of 2 dates" in said(result)


def test_by_moves_each_photo_by_that_much(mac, camera):
    result = redate("Source", "--name", "trip*", "--by", "1y")
    assert result.exit_code == 0, result.output
    assert {name: when for name, when in dates(mac).items() if name.startswith("trip")} == {
        "trip 001.jpg": "2004-01-01 09:00:00", "trip 002.jpg": "2004-01-01 09:05:00", "trip 003.jpg": "2004-01-01 10:00:00"}


def test_shifts_are_read_as_the_calendar_has_them():
    from apple.photos.redate import parse_by
    start = unix("2004-02-29 10:00:00")
    assert time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(parse_by("1y")(start))) == "2005-02-28 10:00:00"  # no Feb 29: its last day
    assert time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(parse_by("-1mo2d")(start))) == "2004-01-27 10:00:00"  # the sign holds
    assert time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(parse_by("-1mo+2d")(start))) == "2004-01-31 10:00:00"
    assert time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(parse_by("-5h30min")(start))) == "2004-02-29 04:30:00"
    for bad in ("1year", "1", "y", "1y x"):
        with pytest.raises(Exception):
            parse_by(bad)


def test_a_range_of_numbers_in_a_name_and_months_as_m(mac, camera):
    result = redate("Source", "--name", "trip {002..003}.jpg", "--since", RESET, "--until", RESET, "--by", "3y7m20d")
    assert result.exit_code == 0, result.output
    assert {name: when for name, when in dates(mac).items() if name.startswith("trip")} == {
        "trip 001.jpg": f"{RESET} 09:00:00", "trip 002.jpg": "2006-08-21 09:05:00", "trip 003.jpg": "2006-08-21 10:00:00"}
    again = redate("Source", "--name", "trip {002..003}.jpg", "--since", RESET, "--until", RESET, "--by", "3y7m20d")
    assert again.exit_code == 1 and "No photo is chosen" in again.output  # a rerun moves nothing twice


def test_a_group_s_libraries_are_redated_each_in_turn(mac, camera, monkeypatch, tmp_path):
    from test_groups import grouped
    add_photos(mac.libraries["photos-2018"], [(f"{RESET} 11:00:00", 500, "trip 100.jpg")])
    grouped(mac, monkeypatch, Source="Tom", **{"photos-2018": "Tom"})
    opened = []
    monkeypatch.setattr(recover_module, "open_in_photos", lambda path: opened.append(path.name) or monkeypatch.setenv("FAKE_PHOTOS_LIBRARY", str(path)) or False)
    result = redate("Tom", "--name", "trip*", "--since", RESET, "--until", RESET, "--by", "1y", "--dry-run")
    assert result.exit_code == 0 and "4 photos to redate (into 2004)" in result.output and "Tom/photos-2018" in result.output
    assert "Reading Tom/photos-2018 (2 of 2)" in result.output
    result = redate("Tom", "--name", "trip*", "--since", RESET, "--until", RESET, "--by", "1y")
    assert result.exit_code == 0, result.output
    assert opened == ["Source.photoslibrary", "photos-2018.photoslibrary"]
    assert [len(call[0]) for call in mac.calls("redate-photos.applescript")] == [3, 1]  # each library is given its own photos only
    assert {key[2]: key[0] for key in pp.library_photos(mac.libraries["photos-2018"]).visible}["trip 100.jpg"] == "2004-01-01 11:00:00"


def test_a_long_run_says_how_far_it_got(mac, camera, monkeypatch):
    from apple.photos import redate as redate_module
    monkeypatch.setattr(redate_module, "BATCH", 2)
    result = redate("Source", "--name", "trip*", "--by", "1y")
    assert result.exit_code == 0, result.output
    assert "Source: 2 of 3 dates given to Photos" in result.output and "Source: 3 of 3 dates given to Photos" in result.output
    assert [len(call[0]) for call in mac.calls("redate-photos.applescript")] == [2, 1]
    assert dates(mac)["trip 003.jpg"] == "2004-01-01 10:00:00"
    assert "Source: Photos set 3 of 3 dates" in said(result)  # counted over every batch
