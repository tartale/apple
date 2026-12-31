"""`device pull` and `device import`: a device's photos, read from its Photos database, from its Media folder or from a backup."""
import calendar
import csv
import os
import plistlib
import sqlite3
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import device as device_module
from apple.photos import recover_cache as cache_module
from test_powerphotos import add_photos, mac, make_library, scratch_root  # noqa: F401

runner = CliRunner()
APPLE_EPOCH = 978307200


def unix(text: str) -> int:
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


@pytest.fixture(autouse=True)
def private_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(cache_module.FILE_VARIABLE, str(tmp_path / "cache" / "cache.sqlite"))
    for name in ("APPLE_PHOTOS_DIFF_MODE", "DRY_RUN", device_module.PASSWORD_VARIABLE):
        monkeypatch.delenv(name, raising=False)


# uuid, folder, file on the device, original name, taken, Live Photo, in Recently Deleted, the file is there, its bytes
ASSETS = [
    ("U1", "DCIM/100APPLE", "IMG_0001.HEIC", "IMG_0001.HEIC", "2018-06-01 12:00:00", True, False, True, b"live photo"),
    ("U2", "DCIM/100APPLE", "IMG_0002.JPG", "IMG_0002.JPG", "2018-06-02 12:00:00", False, True, True, b"deleted"),
    ("U3", "PhotoData/CPLAssets/group7", "45AC4264-F03A.JPG", "IMG_0003.JPG", "2019-03-01 08:00:00", False, False, True, b"from icloud"),
    ("U4", "PhotoData/CPLAssets/group8", "99EACDB5-B713.JPG", "IMG_0004.JPG", "2019-04-01 08:00:00", False, False, False, b""),
    ("U5", "PhotoData/PhotoCloudSharingData/1/2/100CLOUD", "IMG_0005.JPG", "IMG_0005.JPG", "2019-05-01 08:00:00", False, False, True, b"shared album"),
    ("U6", "DCIM/101APPLE", "IMG_0006.MOV", "IMG_0006.MOV", "2019-06-01 08:00:00", False, False, True, b"a video"),
    ("U7", "DCIM/101APPLE", "IMG_0003.JPG", "IMG_0003.JPG", "2019-07-01 08:00:00", False, False, True, b"same name"),
]


def make_media(root: Path, assets=ASSETS, table: str = "ZASSET") -> Path:
    """A device's Media folder: the files, and a Photos database that lists them as a device's does (before iOS 14, in ZGENERICASSET)."""
    (root / "PhotoData").mkdir(parents=True)
    db = sqlite3.connect(root / "PhotoData" / "Photos.sqlite")
    db.execute(f"create table {table} (Z_PK integer primary key, ZUUID text, ZDIRECTORY text, ZFILENAME text, ZDATECREATED real, ZKINDSUBTYPE integer, ZTRASHEDSTATE integer)")
    db.execute("create table ZADDITIONALASSETATTRIBUTES (Z_PK integer primary key, ZASSET integer, ZORIGINALFILENAME text)")
    for number, (uuid, folder, stored, name, taken, live, trashed, there, content) in enumerate(assets, 1):
        db.execute(f"insert into {table} values (?, ?, ?, ?, ?, ?, ?)", (number, uuid, folder, stored, unix(taken) - APPLE_EPOCH + 0.75, 2 if live else 0, int(trashed)))
        db.execute("insert into ZADDITIONALASSETATTRIBUTES values (?, ?, ?)", (number, number, name))
        if there:
            path = root / folder / stored
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            os.utime(path, (unix("2026-12-03 09:00:00"),) * 2)  # the day it was copied, not taken
            if live:
                (root / folder / (os.path.splitext(stored)[0] + ".MOV")).write_bytes(b"its video")
    db.commit()
    db.close()
    return root


def make_backup(folder: Path, media: Path, attachments: dict) -> Path:
    """An unencrypted backup in Apple's layout: Manifest.plist, Manifest.db, and each file under <id[:2]>/<id>."""
    folder.mkdir(parents=True)
    (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
    db = sqlite3.connect(folder / "Manifest.db")
    db.execute("create table Files (fileID text primary key, domain text, relativePath text, flags integer, file blob)")

    def add(domain: str, path: str, content: bytes, when: float) -> None:
        name = f"{abs(hash((domain, path))):040x}"[:40]
        (folder / name[:2]).mkdir(exist_ok=True)
        (folder / name[:2] / name).write_bytes(content)
        details = plistlib.dumps({"$objects": ["$null", {"Size": len(content), "LastModified": int(when)}]}, fmt=plistlib.FMT_BINARY)
        db.execute("insert into Files values (?, ?, ?, 1, ?)", (name, domain, path, details))

    for path in media.rglob("*"):
        if path.is_file():
            add("CameraRollDomain", "Media/" + path.relative_to(media).as_posix(), path.read_bytes(), path.stat().st_mtime)
    for path, (content, when) in attachments.items():
        add("MediaDomain", device_module.ATTACHMENTS + path, content, unix(when))
    add("HomeDomain", "Library/Preferences/x.plist", b"not a photo", 0)
    db.commit()
    db.close()
    return folder


def pull(*args):
    return runner.invoke(app, ["photos", "device", "pull", *map(str, args)])


def tree(folder: Path) -> dict:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file() and path.name != device_module.MANIFEST}


def test_the_camera_roll_is_copied_with_original_names_and_dates_and_live_photos_whole(tmp_path):
    media = make_media(tmp_path / "Media")
    result = pull(tmp_path / "out", "--from-folder", media)
    assert result.exit_code == 0, result.output
    assert tree(tmp_path / "out") == {
        "camera-roll/2018/IMG_0001.HEIC": b"live photo", "camera-roll/2018/IMG_0001.MOV": b"its video",
        "camera-roll/2019/IMG_0003.JPG": b"from icloud",  # its id-named file gets its own name back
        "camera-roll/2019/IMG_0003-2.JPG": b"same name",  # a name another photo of the year has
        "camera-roll/2019/IMG_0006.MOV": b"a video",
    }
    assert int(os.stat(tmp_path / "out/camera-roll/2018/IMG_0001.MOV").st_mtime) == unix("2018-06-01 12:00:00")  # when it was taken
    said = " ".join(result.output.split())
    assert "4 photos and videos in the camera roll (1 Live Photos); 1 in Recently Deleted; 1 not the device's own" in said
    assert "1 only in iCloud" in said and "Copied 5 files" in said


def test_a_rerun_copies_only_what_is_new_and_keeps_the_names_it_gave(tmp_path):
    media = make_media(tmp_path / "Media")
    assert pull(tmp_path / "out", "--from-folder", media).exit_code == 0
    (tmp_path / "out/camera-roll/2019/IMG_0006.MOV").write_bytes(b"cut")  # a copy that was not finished
    again = pull(tmp_path / "out", "--from-folder", media)
    assert again.exit_code == 0 and "Copied 1 files" in again.output and "4 were there already" in again.output
    assert (tmp_path / "out/camera-roll/2019/IMG_0006.MOV").read_bytes() == b"a video"
    assert tree(tmp_path / "out")["camera-roll/2019/IMG_0003-2.JPG"] == b"same name"
    rows = list(csv.DictReader(open(tmp_path / "out" / device_module.MANIFEST)))
    assert len(rows) == 5 and {row["key"] for row in rows} == {"U1", "U1#video", "U3", "U6", "U7"}


def test_a_dry_run_copies_nothing(tmp_path):
    result = pull(tmp_path / "out", "--from-folder", make_media(tmp_path / "Media"), "--dry-run")
    assert result.exit_code == 0 and "Would copy 5 files" in result.output and not (tmp_path / "out").exists()


def test_a_backup_gives_the_camera_roll_and_what_messages_received(tmp_path):
    media = make_media(tmp_path / "Media")
    backup = make_backup(tmp_path / "backup", media, {"3e/14/X/birthday.jpeg": (b"a card", "2024-06-23 01:44:59"), "3e/14/Y/notes.txt": (b"text", "2024-06-23 01:44:59")})
    result = pull(tmp_path / "out", "--from-backup", backup, "--messages")
    assert result.exit_code == 0, result.output
    got = tree(tmp_path / "out")
    assert got["messages/2024/birthday.jpeg"] == b"a card" and "camera-roll/2019/IMG_0003.JPG" in got and len(got) == 6
    assert int(os.stat(tmp_path / "out/messages/2024/birthday.jpeg").st_mtime) == unix("2024-06-23 01:44:59")
    without = pull(tmp_path / "plain", "--from-backup", backup)
    assert without.exit_code == 0 and not (tmp_path / "plain" / "messages").exists()


def test_what_is_not_there_says_how_to_put_it_right(tmp_path):
    folder = pull(tmp_path / "out", "--from-folder", tmp_path)
    assert folder.exit_code == 1 and "has no PhotoData/Photos.sqlite" in " ".join(folder.output.split())
    (tmp_path / "enc").mkdir()
    (tmp_path / "enc" / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
    encrypted = runner.invoke(app, ["photos", "device", "pull", str(tmp_path / "out"), "--from-backup", str(tmp_path / "enc")], env={device_module.PASSWORD_VARIABLE: "wrong"})
    assert encrypted.exit_code == 1 and "is encrypted and could not be opened with the password given" in " ".join(encrypted.output.split())
    both = pull(tmp_path / "out", "--from-backup", tmp_path / "enc", "--from-folder", tmp_path)
    assert both.exit_code == 2
    messages = pull(tmp_path / "out", "--from-folder", make_media(tmp_path / "Media"), "--messages")
    assert messages.exit_code == 2 and "a Media folder has no Messages" in " ".join(messages.output.replace("│", " ").split())


def test_a_copy_that_comes_out_short_is_an_error_and_left_for_the_next_run(tmp_path, monkeypatch):
    media = make_media(tmp_path / "Media")
    real = device_module.FolderSource.copy

    def short(self, path, target):
        real(self, path, target)
        if path.endswith("IMG_0006.MOV"):
            target.write_bytes(b"a vid")

    monkeypatch.setattr(device_module.FolderSource, "copy", short)
    result = pull(tmp_path / "out", "--from-folder", media)
    assert result.exit_code == 1 and "IMG_0006.MOV: the copy has 5 bytes, the source 7" in result.output
    assert not list((tmp_path / "out").rglob("*.part")) and not (tmp_path / "out/camera-roll/2019/IMG_0006.MOV").exists()


def test_device_import_with_split_sends_each_year_and_kind_to_its_library(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    for name in ("photos-2018", "photos-2019", "videos-2019"):
        add_photos(make_library(holder, name, 19607), [])
    media = make_media(tmp_path / "Media")
    work = tmp_path / "work"
    assert runner.invoke(app, ["photos", "device", "pull", str(work / "media"), "--from-folder", str(media)]).exit_code == 0
    result = runner.invoke(app, ["photos", "device", "import", str(holder), "--split", "--work-dir", str(work), "--from-folder", str(media), "--dry-run"])
    said = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "no such library" not in said  # the 2018 Live Photo's video goes with its photo: no library for videos of 2018 is needed
    shown = [part.split(" Reading")[0] for part in said.split("== ")[1:]]
    assert shown == ["photos-2018", "photos-2019", "videos-2019"]
    assert "IMG_0001.HEIC" in said.split("== photos-2018")[1].split("== ")[0] and "IMG_0006.MOV" in said.split("== videos-2019")[1]
    assert "Imported 0 of 2 missing files; 0 errors, 2 skipped [dry run]" in said.split("== photos-2019")[1].split("== ")[0]


def test_device_import_says_which_libraries_are_missing(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    add_photos(make_library(holder, "photos-2019", 19607), [])
    media = make_media(tmp_path / "Media")
    work = tmp_path / "work"
    runner.invoke(app, ["photos", "device", "pull", str(work / "media"), "--from-folder", str(media)])
    result = runner.invoke(app, ["photos", "device", "import", str(holder), "--split", "--work-dir", str(work), "--from-folder", str(media), "--dry-run", "--years", "2019"])
    said = " ".join(result.output.split())
    assert "videos-2019: no such library" in said and "photos-2018" not in said and "== photos-2019" in said



def test_the_scratch_folder_is_never_in_tmpdir_which_can_be_a_network_share(tmp_path, monkeypatch):
    import tempfile
    made, real = [], tempfile.TemporaryDirectory

    def recorded(*args, **kwargs):
        folder = real(*args, **kwargs)
        made.append(Path(folder.name).parent)
        return folder

    monkeypatch.setattr(tempfile, "TemporaryDirectory", recorded)
    monkeypatch.setattr(device_module.pp, "SCRATCH_ROOT", tmp_path / "cache" / "scratch")
    media = make_media(tmp_path / "Media")
    backup = make_backup(tmp_path / "backup", media, {})
    assert pull(tmp_path / "out", "--from-backup", backup, "--dry-run").exit_code == 0
    assert made and set(made) == {tmp_path / "cache" / "scratch"}  # the device's database and the backup's Manifest.db


def test_the_newest_photos_are_read_from_the_write_ahead_log_as_a_live_device_has_them(tmp_path):
    media = make_media(tmp_path / "Media", ASSETS[:1])
    db = sqlite3.connect(media / "PhotoData" / "Photos.sqlite")
    db.execute("pragma journal_mode=wal")
    db.execute("pragma wal_autocheckpoint=0")
    db.execute("insert into ZASSET values (9, 'U9', 'DCIM/100APPLE', 'IMG_0009.JPG', ?, 0, 0)", (unix("2020-01-01 00:00:00") - APPLE_EPOCH,))
    db.commit()
    (media / "DCIM/100APPLE/IMG_0009.JPG").write_bytes(b"newest")
    import shutil
    for part in ("", "-wal", "-shm"):  # as the device has them, while Photos has it open
        shutil.copy(media / "PhotoData" / f"Photos.sqlite{part}", tmp_path / f"copy{part}")
    db.close()
    for part in ("", "-wal", "-shm"):
        shutil.copy(tmp_path / f"copy{part}", media / "PhotoData" / f"Photos.sqlite{part}")
    assert (media / "PhotoData" / "Photos.sqlite-wal").stat().st_size > 0
    result = pull(tmp_path / "out", "--from-folder", media)
    assert result.exit_code == 0, result.output
    assert tree(tmp_path / "out")["camera-roll/2020/IMG_0009.JPG"] == b"newest"


def screen(written: str) -> list:
    """What a terminal shows after the text was written to it (carriage return, new line, and the erase and cursor-up escapes)."""
    rows, row, column = [""], 0, 0
    i = 0
    while i < len(written):
        for code, act in (("\x1b[2K", "erase line"), ("\x1b[K", "erase rest"), ("\x1b[A", "up")):
            if written.startswith(code, i):
                if act == "erase line":
                    rows[row] = ""
                elif act == "erase rest":
                    rows[row] = rows[row][:column]
                else:
                    row = max(row - 1, 0)
                i += len(code)
                break
        else:
            char = written[i]
            if char == "\r":
                column = 0
            elif char == "\n":
                row, column = row + 1, 0
                rows += [""] * (row + 1 - len(rows))
            else:
                line = rows[row].ljust(column)
                rows[row] = line[:column] + char + line[column + 1:]
                column += 1
            i += 1
    return [line.rstrip() for line in rows if line.strip()]


def test_on_a_terminal_the_last_files_path_is_not_left_below_the_summary(tmp_path, monkeypatch):
    import io
    from apple.photos import progress as progress_module

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    terminal = Terminal()
    monkeypatch.setattr(device_module, "Progress", lambda: progress_module.Progress(terminal))
    media = make_media(tmp_path / "Media")
    source = device_module.FolderSource(media)
    with device_module.local_scratch() as scratch:
        items, _ = device_module.roll_items(device_module.read_database(source, Path(scratch)), source)
    device_module.pull(source, tmp_path / "out", items, False, lambda text: terminal.write(text + "\n"))
    shown = screen(terminal.getvalue())
    assert len(shown) == 1 and shown[0].startswith("Copied 5 files"), shown


R = device_module.Reachable
MINE_USB, MINE_WIFI = R("A1", "usb", "Tom's iPhone", "iPhone17,3", "27.3"), R("A1", "wifi", "Tom's iPhone", "iPhone17,3", "27.3")
HERS_USB, HERS_WIFI = R("B2", "usb", "Marissa's iPhone"), R("B2", "wifi", "Marissa's iPhone")


def chooser(answer=None, go_on=False):
    """choose and confirm for pick, which keep what they were asked."""
    asked = []

    def choose(why, options):
        asked.append(("choose", why, list(options)))
        if answer is None:
            raise AssertionError("asked which, unexpectedly")
        return options[answer]

    def confirm(question):
        asked.append(("confirm", question))
        return go_on

    return choose, confirm, asked


def pick(devices, wanted=None, connection=None, answer=None, go_on=False):
    choose, confirm, asked = chooser(answer, go_on)
    return device_module.pick(devices, wanted, connection, choose, confirm), asked


def test_one_device_is_read_over_usb_without_asking_even_when_it_is_on_wifi_too():
    assert pick([MINE_USB]) == (MINE_USB, [])
    assert pick([MINE_WIFI, MINE_USB]) == (MINE_USB, [])


def test_several_devices_or_connections_are_chosen_from():
    chosen, asked = pick([MINE_USB, HERS_USB, HERS_WIFI], answer=1)
    assert chosen == HERS_USB and asked[0][0] == "choose" and asked[0][2] == [MINE_USB, HERS_USB, HERS_WIFI]
    chosen, asked = pick([MINE_USB, HERS_WIFI], answer=1)  # one plugged in and another on Wi-Fi: two devices, so asked
    assert chosen == HERS_WIFI and len(asked) == 1


def test_device_and_connection_narrow_the_choice():
    assert pick([MINE_USB, MINE_WIFI, HERS_USB], wanted="tom's iphone") == (MINE_USB, [])  # a name, any case
    assert pick([MINE_USB, MINE_WIFI, HERS_USB], wanted="A1", connection="wifi") == (MINE_WIFI, [])  # a serial
    assert pick([MINE_USB, HERS_WIFI], connection="wifi") == (HERS_WIFI, [])
    chosen, asked = pick([MINE_USB, HERS_USB], connection="usb", answer=0)
    assert chosen == MINE_USB and asked[0][0] == "choose"


def test_a_device_reached_only_over_wifi_is_read_only_after_a_warning_unless_wifi_was_asked_for():
    chosen, asked = pick([MINE_WIFI], go_on=True)
    assert chosen == MINE_WIFI and asked[0][0] == "confirm" and "only over Wi-Fi, which is slower" in asked[0][1]
    with pytest.raises(device_module.Unavailable) as stopped:
        pick([MINE_WIFI], go_on=False)
    assert "--connection wifi" in str(stopped.value)
    assert pick([MINE_WIFI], connection="wifi") == (MINE_WIFI, [])  # asked for: no warning
    chosen, asked = pick([MINE_WIFI, HERS_WIFI], answer=0)  # several, only over Wi-Fi: chosen from, with the warning
    assert chosen == MINE_WIFI and "only over Wi-Fi" in asked[0][1]


def test_what_cannot_be_reached_is_said():
    for devices, wanted, connection, said in (([], None, None, "No iPhone or iPad can be reached, over USB or Wi-Fi"),
                                              ([MINE_USB], "Nope", None, "No device named Nope"),
                                              ([MINE_USB], None, "wifi", "cannot be reached over Wi-Fi")):
        with pytest.raises(device_module.Unavailable) as stopped:
            pick(devices, wanted, connection)
        assert said in str(stopped.value)


def test_without_a_terminal_the_choices_are_listed_and_nothing_is_read(monkeypatch):
    monkeypatch.setattr(device_module.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(device_module.Unavailable) as stopped:
        device_module.ask_which("More than one:", [MINE_USB, HERS_USB])
    assert "1. Tom's iPhone (iPhone17,3, iOS 27.3) over USB   A1" in str(stopped.value) and "--device" in str(stopped.value)
    assert device_module.ask_to_go_on("Only over Wi-Fi.\nGo on?") is False


def test_a_device_that_does_not_answer_is_not_waited_on(monkeypatch):
    import asyncio
    monkeypatch.setattr(device_module, "CONNECT_SECONDS", 0.05)
    with pytest.raises(device_module.Unavailable) as stopped:
        asyncio.run(device_module.within_time(asyncio.sleep(5)))
    assert "did not answer in 0.05 seconds" in str(stopped.value)


def test_no_pull_imports_what_an_earlier_run_copied_without_reading_the_device(tmp_path, monkeypatch):
    holder = tmp_path / "libraries"
    holder.mkdir()
    add_photos(make_library(holder, "photos-2019", 19607), [])
    work = tmp_path / "work"
    assert pull(work / "media", "--from-folder", make_media(tmp_path / "Media")).exit_code == 0
    monkeypatch.setattr(device_module, "open_source", lambda *args: pytest.fail("the device was read"))
    result = runner.invoke(app, ["photos", "device", "import", str(holder), "--split", "--work-dir", str(work), "--no-pull", "--dry-run", "--years", "2019"])
    assert result.exit_code == 0, result.output
    assert "== photos-2019" in result.output and "IMG_0003.JPG" in result.output
    empty = runner.invoke(app, ["photos", "device", "import", str(holder), "--split", "--work-dir", str(tmp_path / "none"), "--no-pull", "--dry-run"])
    assert empty.exit_code == 2 and "nothing was copied there yet" in " ".join(empty.output.replace("│", " ").split())
    mixed = runner.invoke(app, ["photos", "device", "import", str(holder), "--work-dir", str(work), "--no-pull", "--device", "X"])
    assert mixed.exit_code == 2


def test_at_a_terminal_a_number_is_asked_for_until_one_of_the_choices_is_given(monkeypatch):
    answers = iter(["9", "two", "2"])
    monkeypatch.setattr(device_module.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(device_module.typer, "prompt", lambda text, err: next(answers))
    assert device_module.ask_which("More than one:", [MINE_USB, HERS_USB]) == HERS_USB


def test_the_devices_are_asked_for_again_when_none_is_reported_at_first():
    import asyncio
    answers = iter([[], [], ["phone"], ["later"]])

    async def list_devices():
        return next(answers)

    assert asyncio.run(device_module.keep_looking(list_devices, seconds=5, pause=0)) == ["phone"]  # a device on Wi-Fi, reported late

    async def nothing():
        return []

    assert asyncio.run(device_module.keep_looking(nothing, seconds=0.05, pause=0.01)) == []  # none: given up after a while


def keep_for(holder: Path, media: Path, split: bool = True, first=None, last=None):
    source = device_module.FolderSource(media)
    said = []
    with device_module.local_scratch() as scratch:
        items, _ = device_module.roll_items(device_module.read_database(source, Path(scratch)), source)
    libraries = {path.stem: path for path in sorted(holder.glob("*.photoslibrary"))}
    return device_module.not_held(libraries, split, first, last, said.append)(items, source), said, source


def test_only_what_the_photo_s_own_library_does_not_clearly_hold_is_copied_for_an_import(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    add_photos(make_library(holder, "photos-2018", 19607), [("2018-06-01 13:00:00", 10, "IMG_0001.HEIC")])  # its name and size, an hour off
    add_photos(make_library(holder, "photos-2019", 19607), [("2019-03-01 08:00:01", 11, "45AC4264-F03A.JPG"),  # under an id, a second off
                                                           ("2019-07-01 08:00:00", 999, "IMG_0003.JPG")])  # its name and time, another size: another photo
    add_photos(make_library(holder, "videos-2019", 19607), [("2019-06-02 08:00:00", 7, "other.mov")])  # only the size: a day later, another name
    add_photos(make_library(holder, "videos-2026", 19607), [("2019-06-01 08:00:00", 7, "IMG_0006.MOV")])  # the very video, but filed in another year
    keep, said, source = keep_for(holder, make_media(tmp_path / "Media"))
    assert [item.name for item in keep] == ["IMG_0006.MOV", "IMG_0003.JPG"] and keep[1].key == "U7"  # the video goes where it belongs; what no library has
    assert "2 of them the libraries they go into hold already" in said[-1] and "2 to copy" in said[-1]
    device_module.pull(source, tmp_path / "out", keep, False, said.append)
    assert sorted(tree(tmp_path / "out")) == ["camera-roll/2019/IMG_0003.JPG", "camera-roll/2019/IMG_0006.MOV"]  # no Live Photo video without its photo


def test_near_the_end_of_a_year_the_next_year_s_library_counts_too(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    eve = ("U1", "DCIM/100APPLE", "IMG_0001.JPG", "IMG_0001.JPG", "2018-12-31 23:30:00", False, False, True, b"new year's eve")
    june = ("U2", "DCIM/100APPLE", "IMG_0002.JPG", "IMG_0002.JPG", "2018-06-01 12:00:00", False, False, True, b"in june")
    add_photos(make_library(holder, "photos-2019", 19607), [("2018-12-31 23:30:00", 14, "IMG_0001.JPG"), ("2018-06-01 12:00:00", 7, "IMG_0002.JPG")])
    keep, _, _ = keep_for(holder, make_media(tmp_path / "Media", [eve, june]))
    assert [item.name for item in keep] == ["IMG_0002.JPG"]  # June is nowhere near the end of the year: 2019's copy is a stray


def test_years_are_chosen_before_anything_is_copied(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    keep, said, _ = keep_for(holder, make_media(tmp_path / "Media"), first=device_module.datetime(2019, 1, 1), last=device_module.datetime(2019, 12, 31))
    assert sorted(item.name for item in keep) == ["IMG_0003.JPG", "IMG_0003.JPG", "IMG_0006.MOV"]  # not the 2018 Live Photo
    assert "1 of them are of other years than --years: not copied" in said[0]


def test_a_stray_file_named_like_a_library_is_not_taken_for_one(tmp_path):
    from apple.photos.stage import split_libraries
    holder = tmp_path / "libraries"
    holder.mkdir()
    make_library(holder, "photos-2019", 19607)
    (holder / "ipad-5.photoslibrary").write_bytes(b"")  # what was left of a library deleted from PowerPhotos
    (holder / "old.photoslibrary").mkdir()  # a library half deleted: no database
    assert sorted(split_libraries(str(holder))) == ["photos-2019"]


def test_device_import_copies_only_what_the_libraries_lack(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    for name in ("photos-2018", "photos-2019", "videos-2019"):
        add_photos(make_library(holder, name, 19607), [("2018-06-01 12:00:00", 10, "IMG_0001.HEIC")] if name == "photos-2018" else [])
    result = runner.invoke(app, ["photos", "device", "import", str(holder), "--split", "--work-dir", str(tmp_path / "work"), "--from-folder", str(make_media(tmp_path / "Media")), "--dry-run"])
    said = " ".join(result.output.split())
    assert "1 of them the libraries they go into hold already" in said and "3 to copy" in said and "Would copy 3 files" in said


@pytest.fixture
def photos_imports(monkeypatch, mac):
    """macOS with Photos, which imports every file it is given (and fails when FAIL is set); the files are kept."""
    from apple.photos import recover as recover_module
    from test_recover import opened
    calls = []

    def import_files(found, force=False, timeout=None):
        if os.environ.get("FAIL"):
            raise device_module.pp.PowerPhotosError("Photos stopped")
        calls.append([Path(item.files[0]).name for item in found])
        taken = [item for item in found if Path(item.files[0]).name != os.environ.get("REFUSE")]  # a file Photos cannot read
        if os.environ.get("REFUSE"):  # what it imports is in the library afterwards, as with Photos
            library = mac.libraries["Source"]
            held = [(key[0], int(key[1]), key[2]) for key in device_module.pp.library_photos(library).visible.elements()]
            add_photos(library, held + [("2019-01-01 00:00:00", os.stat(item.files[0]).st_size, Path(item.files[0]).name) for item in taken])
        return len(taken)

    monkeypatch.setattr(recover_module, "import_files", import_files)
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda *args: True)
    monkeypatch.setattr(recover_module, "OPEN_WAIT_SECONDS", 0)
    return calls, lambda *libraries: opened(monkeypatch, *libraries)


def device_import(*args):
    return runner.invoke(app, ["photos", "device", "import", *map(str, args)])


def test_what_was_copied_is_deleted_once_everything_is_in_its_library(tmp_path, mac, photos_imports):
    calls, open_in_photos = photos_imports
    add_photos(mac.libraries["Source"], [])
    open_in_photos(mac.libraries["Source"])
    work = tmp_path / "work"
    result = device_import("Source", "--work-dir", work, "--from-folder", make_media(tmp_path / "Media"))
    assert result.exit_code == 0, result.output
    assert sorted(name for call in calls for name in call) == ["IMG_0001.HEIC", "IMG_0003-2.JPG", "IMG_0003.JPG", "IMG_0006.MOV"]
    assert "deleted" in result.output and not work.exists()


def test_the_copy_is_kept_with_no_cleanup_after_an_error_and_for_a_year_with_no_library(tmp_path, mac, monkeypatch, photos_imports):
    calls, open_in_photos = photos_imports
    add_photos(mac.libraries["Source"], [])
    open_in_photos(mac.libraries["Source"])
    media = make_media(tmp_path / "Media")
    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "notes.txt").write_text("not the tool's")
    kept = device_import("Source", "--work-dir", tmp_path / "mine", "--from-folder", media, "--no-cleanup")
    assert kept.exit_code == 0 and (tmp_path / "mine" / "media").is_dir()
    monkeypatch.setenv("FAIL", "true")
    failed = device_import("Source", "--work-dir", tmp_path / "work", "--from-folder", media)
    assert failed.exit_code == 1 and "is kept" in " ".join(failed.output.split()) and (tmp_path / "work" / "media").is_dir()
    monkeypatch.delenv("FAIL")
    holder = tmp_path / "libraries"
    holder.mkdir()
    add_photos(make_library(holder, "photos-2019", 19607), [])
    open_in_photos(holder / "photos-2019.photoslibrary", mac.libraries["Source"])
    partly = device_import(holder, "--split", "--work-dir", tmp_path / "split", "--from-folder", media)
    said = " ".join(partly.output.split())
    assert partly.exit_code == 0 and "is kept: it holds what was not imported, photos of 2018 (no library), videos of 2019 (no library)" in said
    assert (tmp_path / "split" / "media").is_dir()
    done = device_import("Source", "--work-dir", tmp_path / "mine", "--no-pull")  # what the earlier run copied, imported now: deleted
    assert done.exit_code == 0 and not (tmp_path / "mine" / "media").exists()
    assert sorted(path.name for path in (tmp_path / "mine").iterdir()) == ["notes.txt"]  # a folder of the user's: it and the rest stay


def test_the_cleanup_takes_what_the_tool_made_in_any_run_and_nothing_else(tmp_path, mac, monkeypatch, photos_imports):
    calls, open_in_photos = photos_imports
    add_photos(mac.libraries["Source"], [])
    open_in_photos(mac.libraries["Source"])
    mine = tmp_path / "mine"
    mine.mkdir()  # a work folder that was there: it stays, even empty
    assert device_import("Source", "--work-dir", mine, "--from-folder", make_media(tmp_path / "Media")).exit_code == 0
    assert mine.is_dir() and list(mine.iterdir()) == []
    work = tmp_path / "work"  # made by a run that failed: a rerun that succeeds takes it all away
    monkeypatch.setenv("FAIL", "true")
    assert device_import("Source", "--work-dir", work, "--from-folder", make_media(tmp_path / "Old", ASSETS[:1])).exit_code == 1
    monkeypatch.delenv("FAIL")
    assert (work / "media" / "camera-roll" / "2018" / "IMG_0001.HEIC").exists()
    rerun = device_import("Source", "--work-dir", work, "--from-folder", make_media(tmp_path / "New", ASSETS[5:]))
    assert rerun.exit_code == 0, rerun.output
    assert not work.exists() and "deleted the 4 files copied" in " ".join(rerun.output.split())  # the first run's two as well as its own
    kept = tmp_path / "kept"  # one the tool made, with a file of the user's put in it: only the tool's files go
    assert device_import("Source", "--work-dir", kept, "--from-folder", make_media(tmp_path / "Third", ASSETS[:1]), "--no-cleanup").exit_code == 0
    (kept / "media" / "camera-roll" / "2018" / "mine.txt").write_text("the user's")
    assert device_import("Source", "--work-dir", kept, "--no-pull").exit_code == 0
    left = sorted(path.relative_to(kept).as_posix() for path in kept.rglob("*") if path.is_file())
    assert left == [".made-by-apple", "media/camera-roll/2018/mine.txt"]


def test_a_device_from_before_ios_14_is_read_too(tmp_path):
    result = pull(tmp_path / "out", "--from-folder", make_media(tmp_path / "Media", table="ZGENERICASSET"))
    assert result.exit_code == 0, result.output
    assert "camera-roll/2019/IMG_0003.JPG" in tree(tmp_path / "out")


def test_a_backup_another_tool_decrypted_is_read_without_a_password(tmp_path):
    backup = make_backup(tmp_path / "backup", make_media(tmp_path / "Media"), {})
    (backup / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))  # what mvt-ios decrypt-backup leaves
    result = pull(tmp_path / "out", "--from-backup", backup)
    assert result.exit_code == 0, result.output
    assert "camera-roll/2019/IMG_0003.JPG" in tree(tmp_path / "out")


def test_an_empty_recording_is_not_kept(tmp_path):
    from exif_files import video
    assets = ASSETS[5:6] + [("U8", "DCIM/101APPLE", "IMG_0008.MOV", "IMG_0008.MOV", "2019-08-01 08:00:00", False, False, True, video(0, media=10))]
    result = pull(tmp_path / "out", "--from-folder", make_media(tmp_path / "Media", assets))
    said = " ".join(result.output.split())
    assert result.exit_code == 0 and "1 empty video (a recording that failed: no picture in it), not kept: DCIM/101APPLE/IMG_0008.MOV" in said
    assert sorted(tree(tmp_path / "out")) == ["camera-roll/2019/IMG_0006.MOV"] and "Copied 1 files" in said


def test_a_photo_is_filed_and_dated_by_its_own_date_as_photos_will_date_it(tmp_path):
    from exif_files import jpeg_taken, video
    media = tmp_path / "Media"
    edited = ("U1", "DCIM/100APPLE", "IMG_0001.JPG", "IMG_0001.JPG", "2021-11-20 12:00:00", False, False, True, b"")  # the date was changed on the device
    clip = ("U2", "DCIM/100APPLE", "IMG_0002.MOV", "IMG_0002.MOV", "2021-11-20 12:00:00", False, False, True, video(0, "2023-02-24T00:00:37+0000"))
    plain = ("U3", "DCIM/100APPLE", "IMG_0003.MOV", "IMG_0003.MOV", "2019-06-01 08:00:00", False, False, True, video(0))  # no date of its own
    make_media(media, [edited, clip, plain])
    jpeg_taken(media / "DCIM/100APPLE/IMG_0001.JPG", "2020:05:26 17:46:29", 0, offset="+00:00")
    result = pull(tmp_path / "out", "--from-folder", media)
    assert result.exit_code == 0, result.output
    assert sorted(tree(tmp_path / "out")) == ["camera-roll/2019/IMG_0003.MOV", "camera-roll/2020/IMG_0001.JPG", "camera-roll/2023/IMG_0002.MOV"]
    assert int(os.stat(tmp_path / "out/camera-roll/2020/IMG_0001.JPG").st_mtime) == unix("2020-05-26 17:46:29")
    assert int(os.stat(tmp_path / "out/camera-roll/2023/IMG_0002.MOV").st_mtime) == unix("2023-02-24 00:00:37")
    assert int(os.stat(tmp_path / "out/camera-roll/2019/IMG_0003.MOV").st_mtime) == unix("2019-06-01 08:00:00")  # the device's date
    assert not (tmp_path / "out" / ".incoming").exists()
    again = pull(tmp_path / "out", "--from-folder", media)  # a rerun finds them where they were filed
    assert again.exit_code == 0 and "3 were there already" in again.output and "Copied 0 files" in again.output


def test_a_big_video_whose_size_an_older_ios_kept_in_32_bits_and_a_renamed_copy_count_as_held(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    big = 2_832_066_684  # over 2 GB: iOS 12 records it below 0
    add_photos(make_library(holder, "lib", 19607), [("2016-11-24 21:03:12", big, "IMG_0317.MOV"), ("2020-01-01 00:00:00", 11, "IMG_0003-2.JPG")])
    media = make_media(tmp_path / "Media", [ASSETS[2]])  # IMG_0003.JPG, 11 bytes, of 2019
    source = device_module.FolderSource(media)
    items = [device_module.Item("camera-roll", "V", "DCIM/x/IMG_0317.MOV", "IMG_0317.MOV", 0.0, size=big - 2**32),
             device_module.Item("camera-roll", "P", "DCIM/x/IMG_0003.JPG", "IMG_0003.JPG", 0.0, size=11),
             device_module.Item("camera-roll", "Q", "DCIM/x/IMG_0004.JPG", "IMG_0004.JPG", 0.0, size=11)]
    keep = device_module.not_held({"": holder / "lib.photoslibrary"}, False, None, None, lambda text: None)(items, source)
    assert [item.key for item in keep] == ["Q"]  # the video, under its true size; IMG_0003 as the library named its copy; not another name


def test_a_file_photos_did_not_import_keeps_what_was_copied(tmp_path, mac, monkeypatch, photos_imports):
    calls, open_in_photos = photos_imports
    add_photos(mac.libraries["Source"], [])
    open_in_photos(mac.libraries["Source"])
    monkeypatch.setenv("REFUSE", "IMG_0006.MOV")
    work = tmp_path / "work"
    result = device_import("Source", "--work-dir", work, "--from-folder", make_media(tmp_path / "Media"))
    text = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Photos did not import 1 file it was given" in text and "IMG_0006.MOV" in text.split("did not import")[1]
    assert "is kept: it holds what was not imported, 1 that Photos did not import into Source" in text and (work / "media").is_dir()
    assert "Everything copied is in its library" not in text


def test_a_live_photo_received_in_messages_is_one_item_photo_and_video_together(tmp_path):
    media = make_media(tmp_path / "Media", [])
    backup = make_backup(tmp_path / "backup", media, {
        "3e/14/X/IMG_9.HEIC": (b"its photo", "2024-06-23 01:44:59"), "3e/14/X/IMG_9.MOV": (b"its video", "2024-06-23 01:44:59"),
        "3e/15/Y/IMG_9.HEIC": (b"another photo", "2024-06-24 01:44:59"),  # the same name, from another message: its own
        "3e/16/Z/clip.MOV": (b"a video", "2024-06-25 01:44:59"),
    })
    source = device_module.BackupSource(backup)
    items = device_module.message_items(source)
    assert sorted((item.name, bool(item.video)) for item in items) == [("IMG_9.HEIC", False), ("IMG_9.HEIC", True), ("clip.MOV", False)]
    result = pull(tmp_path / "out", "--from-backup", backup, "--messages")
    assert result.exit_code == 0, result.output
    got = sorted(name for name in tree(tmp_path / "out") if name.startswith("messages/"))
    assert got == ["messages/2024/IMG_9-2.HEIC", "messages/2024/IMG_9-2.MOV", "messages/2024/IMG_9.HEIC", "messages/2024/clip.MOV"] or \
        got == ["messages/2024/IMG_9-2.HEIC", "messages/2024/IMG_9.HEIC", "messages/2024/IMG_9.MOV", "messages/2024/clip.MOV"]
    paired = [name for name in got if name.endswith(".MOV") and not name.endswith("clip.MOV")][0]
    assert tree(tmp_path / "out")[paired] == b"its video" and tree(tmp_path / "out")[paired.replace(".MOV", ".HEIC")] == b"its photo"  # under its photo's name


def test_a_live_photo_received_in_messages_whose_photo_the_library_has_is_not_copied(tmp_path):
    holder = tmp_path / "libraries"
    holder.mkdir()
    add_photos(make_library(holder, "lib", 19607), [("2024-06-23 01:44:59", 9, "IMG_9.HEIC")])
    backup = make_backup(tmp_path / "backup", make_media(tmp_path / "Media", []), {"3e/14/X/IMG_9.HEIC": (b"its photo", "2024-06-23 01:44:59"), "3e/14/X/IMG_9.MOV": (b"its longer video", "2024-06-23 01:44:59")})
    source = device_module.BackupSource(backup)
    keep = device_module.not_held({"": holder / "lib.photoslibrary"}, False, None, None, lambda text: None)(device_module.message_items(source), source)
    assert keep == []  # the video goes with its photo, which the library has
