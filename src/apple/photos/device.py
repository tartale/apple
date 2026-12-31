"""`./apple photos device`: copy the photos and videos of an iPhone or iPad into a folder, with their names and dates, to stage and
import from there (`device import` does all of it).

What a device holds is read from its own Photos database (PhotoData/Photos.sqlite): the photos of the camera roll (DCIM) and those
iCloud keeps there (PhotoData/CPLAssets, stored under an id, which gets its original name back), each dated by when it was taken,
with the video of a Live Photo beside its photo. Recently Deleted is left out, and so is a photo whose original is only in iCloud
(the device keeps a small copy). The files are reached one of three ways, a Source:

- the device, over USB (pymobiledevice3's AFC, which sees /var/mobile/Media);
- a backup of it (a folder with Manifest.db; an encrypted one is read with pyiosbackup and its password, one another tool decrypted
  as it is), which also holds what
  Messages received (Library/SMS/Attachments), dated by the backup;
- a folder holding the device's Media folder as a backup extraction left it (<backup>.unback/CameraRollDomain/Media).

A file goes to DEST/camera-roll/<year>/<name> or DEST/messages/<year>/<name>, its modification time set to when it was taken (or,
for Messages, received), so a folder read by its files' times dates it right. DEST/pulled.csv says where each came from: a run
goes on from what an earlier one copied, and a name two photos share stays with the one it was given (the other gets -2, and so
does its Live Photo video).
"""
import asyncio
import calendar
import csv
import os
import plistlib
import posixpath
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

import typer

from apple.photos import exif
from apple.photos import powerphotos as pp
from apple.photos.progress import Progress, duration

APPLE_EPOCH = 978307200  # 2001-01-01, which the Photos database counts its seconds from
MEDIA = pp.EXTENSIONS["photos"] + pp.EXTENSIONS["videos"] + (".heif", ".webp", ".mp4")
ROLL_FOLDERS = ("DCIM/", "PhotoData/CPLAssets/")  # where a device keeps its own photos; the rest (shared albums, ...) are not its
DATABASE = "PhotoData/Photos.sqlite"
ATTACHMENTS = "Library/SMS/Attachments/"
MANIFEST = "pulled.csv"  # kind,key,source,target
BACKUP_FOLDER = "messages-backup"  # in the folder pulled into, the backup made of what Messages received
MADE_HERE = ".made-by-apple"  # in a --work-dir that device import made, so that a later run knows it may take it away
PASSWORD_VARIABLE = "APPLE_PHOTOS_BACKUP_PASSWORD"
CHUNK = 4 << 20


class Item(NamedTuple):
    """A file to copy: kind (camera-roll or messages), key (what stays the same from run to run: the photo's id, or the backup's
    path), path (where the source has it), name (what to call it), taken (unix seconds, UTC; None to keep the file's own time),
    video (the path of a Live Photo's video, or None), and size (the photo's own file, in bytes, when the source says it without being
    asked for each file)."""
    kind: str
    key: str
    path: str
    name: str
    taken: Optional[float]
    video: Optional[str] = None
    size: Optional[int] = None


def local_scratch() -> tempfile.TemporaryDirectory:
    """A scratch folder on the local disk, under ~/.cache/apple/scratch: never in TMPDIR, which may be on a network share, where
    SQLite cannot open a database that has a write-ahead log."""
    pp.SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=pp.SCRATCH_ROOT)


class Unavailable(Exception):
    """What a Source needs is not there (a device, a password): the message says how to put it right."""


class Source:
    """Where the files are. Paths are relative to the device's Media folder (DCIM/100APPLE/IMG_0001.HEIC)."""
    label = ""

    def size(self, path: str) -> Optional[int]:
        """The file's size, or None when it is not there."""
        raise NotImplementedError

    def copy(self, path: str, target: Path) -> None:
        """Writes the file to target."""
        raise NotImplementedError

    def names(self, folder: str) -> List[str]:
        """The names of the files in a folder (empty when it is not there)."""
        raise NotImplementedError

    def attachments(self) -> Iterator[Tuple[str, Optional[float]]]:
        """(path, when it was received) of each photo and video Messages has: only a backup has them."""
        return iter(())

    def close(self) -> None:
        pass


class FolderSource(Source):
    """The Media folder of a device, as a backup extraction left it."""

    def __init__(self, root: Path) -> None:
        if not (root / DATABASE).exists():
            raise Unavailable(f"{root} has no {DATABASE}: give the Media folder of the device (<backup>.unback/CameraRollDomain/Media)")
        self.root, self.label = root, str(root)

    def size(self, path: str) -> Optional[int]:
        try:
            return (self.root / path).stat().st_size
        except OSError:
            return None

    def copy(self, path: str, target: Path) -> None:
        shutil.copyfile(self.root / path, target)

    def names(self, folder: str) -> List[str]:
        try:
            return os.listdir(self.root / folder)
        except OSError:
            return []


class BackupSource(Source):
    """A backup of a device (the folder with Manifest.plist and Manifest.db). The camera roll is CameraRollDomain's Media/, what
    Messages received is MediaDomain's Library/SMS/Attachments/. An encrypted backup needs its password, from
    APPLE_PHOTOS_BACKUP_PASSWORD or asked for."""

    def __init__(self, folder: Path, password: Optional[str] = None, ask: Callable[[], str] = lambda: "") -> None:
        try:
            manifest = plistlib.loads((folder / "Manifest.plist").read_bytes())
        except (OSError, plistlib.InvalidFileException):
            raise Unavailable(f"{folder} is not a backup of a device (it has no readable Manifest.plist)")
        self.folder, self.label = folder, str(folder)
        # a backup decrypted by another tool (mvt-ios decrypt-backup) still says it is encrypted, but its Manifest.db is plain SQLite
        self.encrypted = bool(manifest.get("IsEncrypted")) and not is_plain_database(folder / "Manifest.db")
        self.files: Dict[Tuple[str, str], tuple] = {}  # (domain, path) -> (file id, size, when it was last changed)
        if self.encrypted:
            import pyiosbackup
            password = password or os.environ.get(PASSWORD_VARIABLE) or ask()
            try:
                self.backup = pyiosbackup.Backup.from_path(folder, password)
                entries = [(e.file_id, e.domain, e.relative_path, e.size, e.last_modified.timestamp() if e.last_modified else None) for e in self.backup.iter_files()]
            except Exception as error:
                raise Unavailable(f"{folder} is encrypted and could not be opened with the password given (a wrong password, most likely: {type(error).__name__} {error})".replace(" )", ")"))
        else:
            with local_scratch() as scratch:
                shutil.copy(folder / "Manifest.db", scratch)  # never opened where it is
                rows = pp.read_file(Path(scratch) / "Manifest.db", lambda db: db.execute("select fileID, domain, relativePath, file from Files where flags = 1").fetchall(), mode="rw")
            entries = []
            for name, domain, path, blob in rows:
                details = plistlib.loads(blob)["$objects"][1]
                entries.append((name, domain, path, details.get("Size"), details.get("LastModified")))
        for name, domain, path, size, when in entries:
            self.files[(domain, path)] = (name, size, when)
        self.folders: Dict[str, List[str]] = {}
        for domain, path in self.files:
            if domain == "CameraRollDomain" and path.startswith("Media/"):
                self.folders.setdefault(posixpath.dirname(path[len("Media/"):]), []).append(posixpath.basename(path))

    def where(self, domain: str, path: str) -> Optional[tuple]:
        return self.files.get((domain, path))

    def size(self, path: str) -> Optional[int]:
        found = self.where("CameraRollDomain", "Media/" + path)
        return None if found is None else found[1]

    def copy(self, path: str, target: Path, domain: str = "CameraRollDomain") -> None:
        name = self.where(domain, path if domain != "CameraRollDomain" else "Media/" + path)[0]
        if self.encrypted:
            target.write_bytes(self.backup.get_entry_by_id(name).read_bytes())
        else:
            shutil.copyfile(self.folder / name[:2] / name, target)

    def names(self, folder: str) -> List[str]:
        return self.folders.get(folder.rstrip("/"), [])

    def attachments(self) -> Iterator[Tuple[str, Optional[float]]]:
        for (domain, path), (_, _, when) in sorted(self.files.items()):
            if domain == "MediaDomain" and path.startswith(ATTACHMENTS) and path.lower().endswith(MEDIA):
                yield path, when


CONNECT_SECONDS = 30  # what a device is given to answer; one that does not (asleep, or gone from Wi-Fi) is not waited on


async def within_time(step):
    try:
        return await asyncio.wait_for(step, CONNECT_SECONDS)
    except asyncio.TimeoutError:
        raise Unavailable(f"The device did not answer in {CONNECT_SECONDS} seconds. Unlock it, keep it connected, and run this again.")


USB, WIFI = "usb", "wifi"


class Reachable(NamedTuple):
    """A device the computer can read: its serial, how (usb or wifi), and its name, model and iOS version when it answered."""
    serial: str
    connection: str
    name: str = ""
    model: str = ""
    ios: str = ""

    def __str__(self) -> str:
        how = "USB" if self.connection == USB else "Wi-Fi"
        return f"{self.name or 'a device'} ({', '.join(part for part in (self.model, self.ios and 'iOS ' + self.ios) if part) or self.serial}) over {how}"


def pick(devices: List[Reachable], wanted: Optional[str], connection: Optional[str], choose: Callable[[str, List[Reachable]], Reachable],
         confirm: Callable[[str], bool]) -> Reachable:
    """The device and connection to read. --device (a name or a serial) and --connection narrow what is reachable. One device on
    USB is read without asking, even when it is on Wi-Fi too; when more than one device, or more than one connection, is left,
    choose(why, options) picks one; one reachable only over Wi-Fi, when Wi-Fi was not asked for, is read only if confirm(warning)."""
    found = [device for device in devices if not wanted or wanted in (device.serial,) or device.name.lower() == wanted.lower()]
    if wanted and not found:
        raise Unavailable(f"No device named {wanted} (or with that serial) can be reached" + (f"; these can: {'; '.join(map(str, devices))}" if devices else ""))
    if connection:
        options = [device for device in found if device.connection == connection]
        if not options:
            raise Unavailable(f"{wanted or 'No device'} cannot be reached over {'USB' if connection == USB else 'Wi-Fi'}" + (f"; these can: {'; '.join(map(str, found))}" if found else ""))
    else:
        if not found:
            raise Unavailable("No iPhone or iPad can be reached, over USB or Wi-Fi. Plug one in over USB and unlock it; one on Wi-Fi shows only while "
                              "it is awake and unlocked (to import what an earlier run copied, add --no-pull).")
        usb = [device for device in found if device.connection == USB]
        if len({device.serial for device in found}) == 1 and usb:
            return usb[0]  # one device, plugged in: USB, the default, whether or not it is on Wi-Fi too
        if not usb:
            warning = ("No device is plugged in over USB; " + ("this one" if len(found) == 1 else "these") + " can be reached only over Wi-Fi, which is slower, and a "
                       "device that locks or sleeps stops answering (run it again to go on from there).")
            if len(found) == 1:
                if not confirm(f"{warning}\n  {found[0]}\nGo on over Wi-Fi?"):
                    raise Unavailable("Not read: plug it in over USB, or give --connection wifi.")
                return found[0]
            return choose(warning, found)
        options = found
    if len(options) == 1:
        return options[0]
    return choose("More than one device, or connection, can be read:", options)


LOOK_SECONDS = 5.0  # how long to keep asking for the devices when none is found: one on Wi-Fi is not always reported at once


async def keep_looking(list_devices, seconds: Optional[float] = None, pause: float = 0.5) -> list:
    """The devices list_devices() reports, asked again until one is or `seconds` (LOOK_SECONDS) have gone by: it waits only a tenth
    of a second for the computer's device service, which does not always report a device on Wi-Fi in that time."""
    deadline = time.monotonic() + (LOOK_SECONDS if seconds is None else seconds)
    while True:
        found = await within_time(list_devices())
        if found or time.monotonic() >= deadline:
            return found
        await asyncio.sleep(pause)


def reachable_devices() -> List[Reachable]:
    """Every device the computer can reach, over USB and over Wi-Fi (one it has paired with that shows on the network), with the name,
    model and iOS version of each that answers within CONNECT_SECONDS."""
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux

    async def gather() -> List[Reachable]:
        found = []
        for device in await keep_looking(usbmux.list_devices):
            connection = USB if device.is_usb else WIFI
            try:
                lockdown = await within_time(create_using_usbmux(serial=device.serial, connection_type="USB" if device.is_usb else "Network", autopair=False))
                found.append(Reachable(device.serial, connection, lockdown.display_name or "", lockdown.product_type or "", lockdown.product_version or ""))
            except Exception as error:
                found.append(Reachable(device.serial, connection, f"(not answering, or not trusted: {type(error).__name__})"))
        return found

    try:
        return asyncio.run(gather())
    except Exception as error:
        raise Unavailable(f"Devices cannot be listed ({type(error).__name__}: {error}). macOS always runs the service that sees them (usbmuxd); on Linux install it: {install_hint()}")


def ask_which(why: str, options: List[Reachable]) -> Reachable:
    """Asks at the terminal which device and connection to read; without one, says what to give instead."""
    listed = "\n".join(f"  {number}. {device}   {device.serial}" for number, device in enumerate(options, 1))
    if not sys.stdin.isatty():
        raise Unavailable(f"{why}\n{listed}\nSay which with --device (a name or a serial) and --connection usb|wifi.")
    typer.echo(f"{why}\n{listed}", err=True)
    while True:
        answer = typer.prompt(f"Which one (1-{len(options)})", err=True).strip()
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1]


def ask_to_go_on(question: str) -> bool:
    if not sys.stdin.isatty():
        typer.echo(question.rsplit("\n", 1)[0], err=True)
        return False
    return typer.confirm(question, default=False, err=True)


def is_plain_database(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


class DeviceSource(Source):
    """A device, over USB or Wi-Fi (see pick), read through AFC (its /var/mobile/Media). The device must trust this computer (it asks
    when it is first plugged in) and be unlocked."""

    def __init__(self, wanted: Optional[str] = None, connection: Optional[str] = None) -> None:
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.afc import AfcService
        self.device = pick(reachable_devices(), wanted, connection, ask_which, ask_to_go_on)
        self.loop = asyncio.new_event_loop()
        try:
            kind = "USB" if self.device.connection == USB else "Network"
            self.lockdown = self.run(within_time(create_using_usbmux(serial=self.device.serial, connection_type=kind)))
            self.afc = self.run(within_time(AfcService(self.lockdown).__aenter__()))
        except Unavailable:
            self.loop.close()
            raise
        except Exception as error:
            self.loop.close()
            raise Unavailable(f"{self.device} could not be read ({type(error).__name__}: {error}). Unlock it, and tap Trust if it asks.")
        self.label = str(self.device)

    def run(self, step):
        return self.loop.run_until_complete(step)

    def size(self, path: str) -> Optional[int]:
        try:
            return self.run(self.afc.stat(path))["st_size"]
        except Exception:
            return None

    def copy(self, path: str, target: Path) -> None:
        handle = self.run(self.afc.fopen(path))
        try:
            with open(target, "wb") as out:
                while True:
                    block = self.run(self.afc.fread(handle, CHUNK))
                    if not block:
                        break
                    out.write(block)
        finally:
            self.run(self.afc.fclose(handle))

    def names(self, folder: str) -> List[str]:
        try:
            return self.run(self.afc.listdir(folder))
        except Exception:
            return []

    def close(self) -> None:
        try:
            self.run(self.afc.__aexit__(None, None, None))
        finally:
            self.loop.close()


def install_hint() -> str:
    from apple.doctor import install_command
    return install_command({manager: "usbmuxd" for manager in ("apt-get", "dnf", "apk")}) or "install usbmuxd with the package manager"


def roll_items(database: Path, source: Source) -> Tuple[List[Item], Dict[str, int]]:
    """The camera roll's photos and videos from a copy of the device's Photos database, and how many were left out and why."""
    def read(db: sqlite3.Connection) -> list:
        tables = {row[0] for row in db.execute("select name from sqlite_master where type = 'table'")}
        assets = "ZASSET" if "ZASSET" in tables else "ZGENERICASSET"  # the table's name before iOS 14
        columns = {row[1] for row in db.execute(f"pragma table_info({assets})")}
        attributes = {row[1] for row in db.execute("pragma table_info(ZADDITIONALASSETATTRIBUTES)")}
        original = "coalesce(x.ZORIGINALFILENAME, a.ZFILENAME)" if "ZORIGINALFILENAME" in attributes else "a.ZFILENAME"
        subtype = "a.ZKINDSUBTYPE" if "ZKINDSUBTYPE" in columns else "0"
        size = "x.ZORIGINALFILESIZE" if "ZORIGINALFILESIZE" in attributes else "null"
        return db.execute(
            f"select a.ZUUID, a.ZDIRECTORY, a.ZFILENAME, {original}, a.ZDATECREATED, {subtype}, a.ZTRASHEDSTATE, {size} "
            f"from {assets} a left join ZADDITIONALASSETATTRIBUTES x on x.ZASSET = a.Z_PK"
        ).fetchall()

    # a copy of the database, opened as one that can be written: its write-ahead log, where the newest changes are, is read only then
    try:
        rows = pp.read_file(database, read, mode="rw")
    except sqlite3.Error as error:
        raise Unavailable(f"The Photos database copied from the device cannot be read ({error})")
    items: List[Item] = []
    left: Dict[str, int] = {}
    listed: Dict[str, List[str]] = {}
    for uuid, folder, stored, name, created, kind, trashed, size in rows:
        if not (folder and stored):
            continue
        if not folder.endswith("/"):
            folder += "/"
        if not folder.startswith(ROLL_FOLDERS):
            left["not the device's own (a shared album, Shared with You)"] = left.get("not the device's own (a shared album, Shared with You)", 0) + 1
            continue
        if trashed:
            left["in Recently Deleted"] = left.get("in Recently Deleted", 0) + 1
            continue
        if folder not in listed:
            listed[folder] = source.names(folder)
        here = {entry.lower(): entry for entry in listed[folder]}
        if stored.lower() not in here:
            left["only in iCloud (the device keeps a small copy)"] = left.get("only in iCloud (the device keeps a small copy)", 0) + 1
            continue
        video = None
        if kind == 2:  # a Live Photo: its video is beside it, with the same name
            stem = os.path.splitext(stored)[0].lower()
            video = next((folder + here[stem + ending] for ending in (".mov", ".mp4") if stem + ending in here), None)
        taken = created + APPLE_EPOCH if created is not None else None
        items.append(Item("camera-roll", uuid, folder + here[stored.lower()], name or stored, taken, video, size or None))
    return items, left


STILLS = (".heic", ".jpg", ".jpeg")  # the photo of a Live Photo
CLIPS = (".mov", ".mp4")  # and its video


def message_items(source: Source) -> List[Item]:
    """What Messages received, one item for each: a Live Photo, which Messages keeps as a photo and a video of the same name in the same
    attachment folder, is one item, the photo with its video, as the camera roll's is, so that the two are copied, named and imported
    together and Photos makes one Live Photo of them again."""
    received = list(source.attachments())
    by_folder: Dict[Tuple[str, str], Dict[str, str]] = {}
    for path, _ in received:
        stem, ending = posixpath.splitext(path)
        by_folder.setdefault((posixpath.dirname(path), posixpath.basename(stem).lower()), {})[ending.lower()] = path
    video_of, videos = {}, set()
    for endings in by_folder.values():
        still = next((endings[ending] for ending in STILLS if ending in endings), None)
        clip = next((endings[ending] for ending in CLIPS if ending in endings), None)
        if still and clip:
            video_of[still] = clip
            videos.add(clip)
    return [Item("messages", path, path, posixpath.basename(path), when, video_of.get(path), source.where("MediaDomain", path)[1])
            for path, when in received if path not in videos]


def read_database(source: Source, scratch: Path) -> Path:
    """Copies the device's Photos database (and its write-ahead log, where the newest changes are) into scratch."""
    for part in ("", "-wal", "-shm"):
        if source.size(DATABASE + part) is not None:
            source.copy(DATABASE + part, scratch / ("Photos.sqlite" + part))
    if not (scratch / "Photos.sqlite").exists():
        raise Unavailable(f"{source.label} does not let its Photos database be read, so what is on it cannot be told apart")
    return scratch / "Photos.sqlite"


class Pulled(NamedTuple):
    """What a pull came to: how many files it copied and found there already, what failed, and the bytes copied."""
    copied: int
    present: int
    failed: List[str]
    size: int


def own_date(path: Path) -> Optional[float]:
    """When the file says it was taken (its EXIF, or a video's own date), in unix seconds, or None: the date Photos gives it on import,
    whatever date the device's database has (a date adjusted on the device is not in the file, and Photos does not see it)."""
    found = exif.capture_time(path)
    text = exif.utc_of(*found) if found else None
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S")) if text else None


def pull(source: Source, destination: Path, items: List[Item], dry: bool, say: Callable[[str], None]) -> Pulled:
    """Copies the items into destination (see the module), each with its Live Photo video; one already there with its size is left.
    A photo is filed under the year, and given the time, that Photos will give it: its own date when the file has one, else the
    device's. So it is copied first (into .incoming/), and named and filed once that is known."""
    manifest = destination / MANIFEST
    known: Dict[Tuple[str, str], str] = {}  # (kind, key) -> the target it was given
    if manifest.exists():
        with open(manifest, newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                known[(row["kind"], row["key"])] = row["target"]
    taken_names = {target.lower() for target in known.values()}
    progress, started = Progress(), time.monotonic()
    copied = present = moved = 0
    failed: List[str] = []
    empty: List[str] = []
    writer = None
    handle = None
    incoming = destination / ".incoming"
    if not dry:
        incoming.mkdir(parents=True, exist_ok=True)
        fresh = not manifest.exists()
        handle = open(manifest, "a", newline="", encoding="utf-8")
        writer = csv.writer(handle)
        if fresh:
            writer.writerow(["kind", "key", "source", "target"])

    def expected_size(path: str) -> Optional[int]:
        return source.size(path) if path and not path.startswith(ATTACHMENTS) else source.where("MediaDomain", path)[1]

    def fetch(path: str, target: Path, expected: Optional[int]) -> int:
        """Copies a file of the source to target, through a .part file, checking its size; returns the bytes copied."""
        part = target.with_name(target.name + ".part")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.copy(path, part) if not path.startswith(ATTACHMENTS) else source.copy(path, part, domain="MediaDomain")
        written = part.stat().st_size
        if expected is not None and written != expected:
            part.unlink()
            raise OSError(f"the copy has {written:,} bytes, the source {expected:,}")
        os.replace(part, target)
        return written

    def name_for(item: Item, at: int, name: str, year: str, first: Optional[str]) -> str:
        """The target of a part of the item (0 the photo, 1 its video): kept from an earlier run, or made free in the year's folder."""
        key = (item.kind, item.key + ("" if at == 0 else "#video"))
        if key in known:
            return known[key]
        stem, ending = os.path.splitext(name)
        if first:  # the video goes with its photo's name
            stem = os.path.splitext(posixpath.basename(first))[0]
        target, count = f"{item.kind}/{year}/{stem}{ending}", 1
        while target.lower() in taken_names:
            count += 1
            target = f"{item.kind}/{year}/{stem}-{count}{ending}"
        taken_names.add(target.lower())
        known[key] = target
        if writer:
            writer.writerow([key[0], key[1], item.path if at == 0 else item.video, target])
        return target

    try:
        for number, item in enumerate(items, 1):
            progress.update(f"Copying {number:,}/{len(items):,} ({copied:,} copied, {moved / 1e9:.1f} GB)", always=True, detail=item.path)
            parts = [(item.path, item.name)] + ([(item.video, os.path.splitext(item.name)[0] + os.path.splitext(item.video)[1])] if item.video else [])
            try:
                expected = expected_size(item.path)
                earlier = known.get((item.kind, item.key))
                if earlier and (destination / earlier).exists() and expected is not None and (destination / earlier).stat().st_size == expected:
                    present += 1
                    when, first = None, earlier  # copied by an earlier run, dated then
                else:
                    when = item.taken
                    if not dry:
                        held = incoming / f"{item.key.replace('/', '_')}{os.path.splitext(item.name)[1]}"
                        moved += fetch(item.path, held, expected)
                        if exif.is_empty_video(held):  # a recording that failed: Photos refuses it
                            held.unlink()
                            empty.append(item.path)
                            continue
                        when = own_date(held) or item.taken
                    else:
                        moved += expected or 0
                    year = time.strftime("%Y", time.gmtime(when)) if when else "undated"
                    first = name_for(item, 0, item.name, year, None)
                    if not dry:
                        (destination / first).parent.mkdir(parents=True, exist_ok=True)
                        os.replace(held, destination / first)
                    copied += 1
                for at, (path, name) in enumerate(parts[1:], 1):
                    target = name_for(item, at, name, posixpath.basename(posixpath.dirname(first)), first)
                    out, size = destination / target, expected_size(path)
                    if out.exists() and size is not None and out.stat().st_size == size:
                        present += 1
                        continue
                    if not dry:
                        moved += fetch(path, out, size)
                    else:
                        moved += size or 0
                    copied += 1
                if not dry and when:
                    for target in [first] + [known.get((item.kind, item.key + "#video"))] * bool(item.video):
                        if target and (destination / target).exists():
                            os.utime(destination / target, (when, when))
            except Exception as error:
                failed.append(f"{item.path}: {error}")
            if handle and number % 50 == 0:
                handle.flush()
    finally:
        if handle:
            handle.close()
        shutil.rmtree(incoming, ignore_errors=True)
    progress.clear()  # its second line, the path of the last file, would be left below what is said next
    if empty:
        say(f"{len(empty):,} empty video{'' if len(empty) == 1 else 's'} (a recording that failed: no picture in it), not kept:\n" + "\n".join(f"  {path}" for path in empty))
    say(f"{'Would copy' if dry else 'Copied'} {copied:,} files ({moved / 1e9:.1f} GB) to {destination}" + (f"; {present:,} were there already" if present else "") + f" ({duration(time.monotonic() - started)})")
    return Pulled(copied, present, failed, moved)


def make_backup(device: Reachable, folder: Path, say: Callable[[str], None]) -> Path:
    """Backs up what Messages received on the device into folder (a backup of only that: the device still reads everything for it,
    so this takes a while), and returns the backup's own folder. An encrypted backup needs its password."""
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.mobilebackup2 import Mobilebackup2Service

    def wanted(file) -> bool:
        return any(ATTACHMENTS in (text or "") for text in (file.device_name, file.file_name, file.relative_path))

    async def run() -> str:
        lockdown = await within_time(create_using_usbmux(serial=device.serial, connection_type="USB" if device.connection == USB else "Network"))
        service = Mobilebackup2Service(lockdown)
        password = os.environ.get(PASSWORD_VARIABLE, "") if await service.get_will_encrypt() else ""
        await service.backup(full=True, backup_directory=folder, filter_callback=wanted, password=password, progress_callback=lambda done: progress.update(f"Backing up what Messages received: {done:.0f}%"))
        return lockdown.udid

    folder.mkdir(parents=True, exist_ok=True)
    progress = Progress()
    say("Backing up what Messages received (the device goes through all of its backup to find it, so this takes a while) ...")
    return folder / asyncio.run(run())


def open_source(from_backup: Optional[Path], from_folder: Optional[Path], wanted: Optional[str] = None, connection: Optional[str] = None) -> Source:
    if from_backup and from_folder:
        raise typer.BadParameter("--from-backup and --from-folder are two places to copy from: give one")
    if (from_backup or from_folder) and (wanted or connection):
        raise typer.BadParameter("--device and --connection choose a device to copy from, not a backup or a folder")
    try:
        if from_backup:
            return BackupSource(from_backup.expanduser(), ask=lambda: typer.prompt(f"Password of the encrypted backup (or set {PASSWORD_VARIABLE})", hide_input=True))
        if from_folder:
            return FolderSource(from_folder.expanduser())
        return DeviceSource(wanted, connection)
    except Unavailable as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1)


def gather(source: Source, messages: Optional[Source], scratch: Path, say: Callable[[str], None]) -> List[Item]:
    """What to copy: the camera roll (from the device's Photos database) and, with messages, what Messages received."""
    try:
        items, left = roll_items(read_database(source, scratch), source)
    except Unavailable as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1)
    lives = sum(1 for item in items if item.video)
    say(f"{source.label}: {len(items):,} photos and videos in the camera roll ({lives:,} Live Photos)" + "".join(f"; {n:,} {why}" for why, n in sorted(left.items())))
    if messages is not None:
        received = message_items(messages)
        say(f"{len(received):,} photos and videos received in Messages")
        items += received
    return items


class Connection(str, Enum):
    usb = USB
    wifi = WIFI


SourceOptions = dict(
    from_backup=typer.Option(None, "--from-backup", help="Copy from a backup of the device (the folder with Manifest.plist) instead of the device itself. An encrypted backup needs its password: APPLE_PHOTOS_BACKUP_PASSWORD, or it is asked for."),
    from_folder=typer.Option(None, "--from-folder", help="Copy from the device's Media folder as a backup extraction left it (<backup>.unback/CameraRollDomain/Media) instead of the device itself."),
    device=typer.Option(None, "--device", help="Which device: its name or its serial (`device list` shows them). Without it, the only one, or you are asked."),
    connection=typer.Option(None, "--connection", help="usb or wifi. Without it USB, and a device that can be reached only over Wi-Fi is read only if you say so when asked (Wi-Fi is slower, and a device that sleeps stops answering)."),
    messages=typer.Option(False, "--messages", help="Also copy the photos and videos Messages received. They are only in a backup: with a device one is made of them first, which takes a while; with --from-backup they are read from it."),
)


def list_command() -> None:
    """List the iPhones and iPads that can be read, one line for each way: serial, connection (usb or wifi), name, model and iOS version.
    A device paired with this computer can be reached over Wi-Fi too (Finder's "Show this iPhone when on Wi-Fi")."""
    try:
        found = reachable_devices()
    except Unavailable as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1)
    if not found:
        typer.echo("No iPhone or iPad can be reached: plug one in over USB and unlock it.", err=True)
        raise typer.Exit(1)
    for device in sorted(found, key=lambda device: (device.connection != USB, device.name, device.serial)):
        typer.echo("\t".join((device.serial, device.connection, device.name, device.model, device.ios)))


def copy_from(source: Source, destination: Path, messages: bool, dry: bool, keep: Callable[[List[Item], Source], List[Item]] = lambda items, source: items) -> Pulled:
    say = lambda text: typer.echo(text, err=True)  # noqa: E731
    received: Optional[Source] = None
    if messages:
        if isinstance(source, BackupSource):
            received = source
        elif isinstance(source, DeviceSource):
            if dry:
                say("What Messages received is backed up and copied only in a real run")
            else:
                try:
                    received = BackupSource(make_backup(source.device, destination / BACKUP_FOLDER, say))
                except Unavailable as error:
                    say(str(error))
                    raise typer.Exit(1)
        else:
            raise typer.BadParameter("--messages needs a backup or the device: a Media folder has no Messages in it")
    with local_scratch() as scratch:
        items = gather(source, received, Path(scratch), say)
    items = keep(items, source)
    if received is not None and received is not source:  # the camera roll comes from the device; Messages from the backup made of it
        rolled = [item for item in items if item.kind == "camera-roll"]
        done = pull(source, destination, rolled, dry, say)
        more = pull(received, destination, [item for item in items if item.kind == "messages"], dry, say)
        return Pulled(done.copied + more.copied, done.present + more.present, done.failed + more.failed, done.size + more.size)
    return pull(source, destination, items, dry, say)


BIG_FILE = 2**32  # an older iOS can keep a file's size in 32 bits: one over 2 GB is recorded below 0, one over 4 GB as 4 GB less
NUMBERED = re.compile(r"-\d+(?=\.[^.]+$)")  # what a name gets when another file of its name was there: IMG_0001-2.JPG


def without_number(name: str) -> str:
    """A file name in lower case without the -2 (-3, ...) that a copy into a folder that had its name gives it."""
    return NUMBERED.sub("", name.lower())


SAME_MOMENT = 2  # seconds: a library's date and the device's for the same photo, which the library rounds, differ by less


def not_held(libraries: Dict[str, Path], split: bool, first: Optional[datetime], last: Optional[datetime],
             say: Callable[[str], None]) -> Callable[[List[Item], Source], List[Item]]:
    """What of the items to copy for an import: those of the years asked for (first and last, None for any) that the library they go
    into does not clearly hold already. That is the one library, or with split the photos-YEAR or videos-YEAR one of the photo's
    year, and the one next door too for a photo within a day of the year's ends (the databases keep UTC dates, PowerPhotos files by
    local date): a copy filed in another year does not count, so the photo goes where it belongs and `split --fix` can take the stray
    away. Held is a file of the very same size with the photo's name or its time to the second; one of that size at another time or
    with another name is copied all the same, and the import, which compares the bytes, settles it, so nothing is left out on a guess.
    A Live Photo's video goes with its photo."""

    def keep(items: List[Item], source: Source) -> List[Item]:
        years = [item for item in items if not (first or last) or (item.taken is not None and (first or datetime.min).year <= time.gmtime(item.taken).tm_year <= (last or datetime.max).year)]
        if len(years) < len(items):
            say(f"{len(items) - len(years):,} of them are of other years than --years: not copied")
        read: Dict[str, Dict[str, List[Tuple[float, str]]]] = {}
        progress = Progress()

        def held_by(name: str) -> Dict[str, List[Tuple[float, str]]]:
            """What the library holds, by file size: (its time, its name) of each photo; read once, and empty for one not there."""
            if name not in read:
                read[name] = {}
                if name in libraries:
                    progress.update(f"Reading what the libraries hold: {len(read)}", always=True, detail=libraries[name].name)
                    try:
                        held = pp.library_photos(libraries[name])
                    except pp.PowerPhotosError as error:
                        progress.clear()
                        say(f"{libraries[name].name} cannot be read, so what it holds is copied again: {error}")
                        return read[name]
                    for when, size, file_name in held.visible + held.hidden + held.trashed:
                        read[name].setdefault(size, []).append((calendar.timegm(time.strptime(when, "%Y-%m-%d %H:%M:%S")), without_number(file_name)))
            return read[name]

        def homes(item: Item) -> List[str]:
            if not split:
                return [""]
            if item.taken is None:
                return []
            kind, year = pp.media_of(item.name) or "photos", time.gmtime(item.taken).tm_year
            near = [year] + [year - 1] * (time.gmtime(item.taken - 86400).tm_year < year) + [year + 1] * (time.gmtime(item.taken + 86400).tm_year > year)
            return [f"{kind}-{other}" for other in near]

        wanted, there = [], 0
        for item in years:
            size = item.size if item.size is not None else (source.size(item.path) if item.kind == "camera-roll" else None)
            sizes = [size] + [size + BIG_FILE] * (0 <= size < BIG_FILE) + [size % BIG_FILE] * (size < 0) if size else []
            same = [entry for home in homes(item) for each in sizes for entry in held_by(home).get(str(each), [])]
            if any(name == without_number(item.name) or (item.taken is not None and abs(when - item.taken) <= SAME_MOMENT) for when, name in same):
                there += 1
            else:
                wanted.append(item)
        progress.clear()
        say(f"{there:,} of them the libraries they go into hold already (a file of the same size, and name or time): not copied; {len(wanted):,} to copy")
        return wanted

    return keep


def kinds_by_year(media: Path) -> set:
    """(year, photos or videos) of what was copied into media; the video of a Live Photo (beside a photo of its name) is the photo's."""
    found = set()
    for folder in media.glob("*/*"):
        if not (folder.is_dir() and folder.name.isdigit()):
            continue
        names = [path.name for path in folder.iterdir() if path.is_file()]
        stills = {os.path.splitext(name)[0].lower() for name in names if pp.media_of(name) == "photos"}
        for name in names:
            kind = pp.media_of(name)
            if kind == "photos" or (kind == "videos" and os.path.splitext(name)[0].lower() not in stills):
                found.add((int(folder.name), kind))
    return found


def report(result: Pulled) -> None:
    if result.failed:
        typer.echo(f"{len(result.failed)} could not be copied:\n" + "\n".join(f"  {line}" for line in result.failed[:30]), err=True)
        raise typer.Exit(1)


def pull_command(
    destination: Path = typer.Argument(..., help="The folder to copy into: camera-roll/<year>/ and messages/<year>/ are made in it."),
    from_backup: Optional[Path] = SourceOptions["from_backup"],
    from_folder: Optional[Path] = SourceOptions["from_folder"],
    device: Optional[str] = SourceOptions["device"],
    connection: Optional[Connection] = SourceOptions["connection"],
    messages: bool = SourceOptions["messages"],
    dry_run: bool = typer.Option(False, "--dry-run", help="Copy nothing; say what would be copied. Same as DRY_RUN=true."),
) -> None:
    """Copy the photos and videos of an iPhone or iPad into a folder, with their own names and the dates they were taken.

    The camera roll is read from the device's own Photos database: the photos it took and those iCloud keeps on it (under an id,
    given back their original name), with a Live Photo's video beside its photo; Recently Deleted, shared albums and photos whose
    original is only in iCloud are left out, and said so. A file already copied is left, so a run that was cut off can be run again.
    Then `stage` or `import` the folder, or use `device import`, which does it all.
    """
    from apple.photos.common import is_dry_run
    source = open_source(from_backup, from_folder, device, connection and connection.value)
    try:
        report(copy_from(source, destination.expanduser(), messages, is_dry_run(dry_run)))
    finally:
        source.close()


def import_command(
    destination: str = typer.Argument(..., help="The library to import into (a name from `./apple photos libraries`, or the path of a .photoslibrary); with --split, what holds the libraries: a PowerPhotos library group, or a folder of .photoslibrary folders."),
    work_dir: Path = typer.Option(..., "--work-dir", help="Where the files are copied to first, in media/ (a rerun goes on from it). A local disk is quickest."),
    split: bool = typer.Option(False, "--split", help="Import each photo and video into the library `split` files it in, photos-YEAR or videos-YEAR of the DESTINATION (by the date it was taken, in UTC); a year with no library is said and left out."),
    years: Optional[str] = typer.Option(None, help="Only one year or a range, such as 2018 or 2018-2020."),
    from_backup: Optional[Path] = SourceOptions["from_backup"],
    from_folder: Optional[Path] = SourceOptions["from_folder"],
    device: Optional[str] = SourceOptions["device"],
    connection: Optional[Connection] = SourceOptions["connection"],
    messages: bool = SourceOptions["messages"],
    cleanup: bool = typer.Option(True, "--cleanup/--no-cleanup", help="When every file copied went into its library with no error, delete what device import made, in this run or an earlier one, and nothing else: the files it copied into --work-dir's media/, and --work-dir if it made it and nothing else is left in it. After an error, or with a year that has no library, it is kept, so a rerun goes on from it."),
    no_pull: bool = typer.Option(False, "--no-pull", help="Import what an earlier run copied into --work-dir, without reading the device again (it need not be plugged in). Not with the options that say where to copy from."),
    diff_mode: str = typer.Option("content=identical,filename=ignore", "--diff-mode", help="How a photo the library has is told (see `diff --help`). By default the same bytes, whatever its name: a library made from the device before may have them under another name, and Photos gives a date a second or an hour off."),
    batch_size: str = typer.Option("500", help="As for `import`."),
    convert_videos: bool = typer.Option(True, "--convert/--no-convert", help="As for `import`: a video Photos cannot read is converted into MP4 to import it."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Copy and import nothing; say what would be. Same as DRY_RUN=true."),
) -> None:
    """[macOS only, to import] Copy the photos and videos of an iPhone or iPad (as `device pull` does) and import into Photos those the
    library lacks, into one library or, with --split, into a library for each year and kind. A rerun goes on from what is done."""
    from apple.photos.common import is_dry_run
    from apple.photos.recover import import_found_command
    from apple.photos.stage import parse_years, split_libraries
    from apple.platform import require_macos
    from apple.photos.library_commands import Media, find_library
    dry = is_dry_run(dry_run)
    first, last = parse_years(years)
    if not dry:
        require_macos()
    if no_pull and (from_backup or from_folder or device or connection or messages):
        raise typer.BadParameter("--no-pull imports what is already in --work-dir: --from-backup, --from-folder, --device, --connection and --messages say where to copy from")
    libraries = split_libraries(destination) if split else {"": find_library(destination)}
    media = work_dir.expanduser() / "media"
    if not dry and not work_dir.expanduser().exists():  # made here, so the cleanup may take it away again (this run's, or a rerun's)
        work_dir.expanduser().mkdir(parents=True)
        (work_dir.expanduser() / MADE_HERE).write_text("made by ./apple photos device import; deleted with this folder once all it copied is imported\n")
    if no_pull:
        if not media.is_dir():
            raise typer.BadParameter(f"{media} does not exist: nothing was copied there yet (run without --no-pull, or `device pull {media}`)")
    else:
        source = open_source(from_backup, from_folder, device, connection and connection.value)
        try:
            result = copy_from(source, media, messages, dry, not_held(libraries, split, first, last, lambda text: typer.echo(text, err=True)))
        finally:
            source.close()
        report(result)
    if dry and not media.exists():
        typer.echo("The import is worked out once the files are copied: run without --dry-run, or `device pull` first and then this with --dry-run.", err=True)
        return
    targets, left = [], []
    held = kinds_by_year(media)
    for year, kind in sorted(held):
        if (first and year < first.year) or (last and year > last.year):
            left.append(f"{kind} of {year} (not in --years)")
            continue
        if split:
            name = f"{kind}-{year}"
            if name not in libraries:
                typer.echo(f"{name}: no such library in {destination}, so its {kind} of {year} are not imported (create it, then run this again)", err=True)
                left.append(f"{kind} of {year} (no library)")
                continue
            targets.append((name, kind, year))
    if not split:
        targets = [("", "all", None)] if held else []
    for name, kind, year in targets:
        typer.echo(f"== {name or destination}", err=True)
        try:
            done = import_found_command(
                [str(media)], str(libraries[name]), diff_mode=diff_mode, batch_size=batch_size, dry_run=dry, media=Media(kind), convert_videos=convert_videos,
                since=datetime(year, 1, 1) if year else first, until=datetime(year, 12, 31) if year else last,
            )
            if done is not None and done.declined:
                left.append(f"{done.declined} that Photos did not import into {name or destination} (named above)")
        except typer.Exit as stop:
            if stop.exit_code:
                typer.echo(f"Stopped at {name or destination}: run this again to go on from there ({work_dir} is kept).", err=True)
                raise
    if dry or not cleanup:
        return
    if left:
        typer.echo(f"{media} is kept: it holds what was not imported, {', '.join(left)}.", err=True)
        return
    clean_up(work_dir.expanduser(), media)


def clean_up(work_dir: Path, media: Path) -> None:
    """Deletes what device import made, in this run or an earlier one, and nothing else: the files pulled.csv says it copied into media/,
    the record itself, the backup it made for Messages, and the folders that leaves empty (media/ among them); and work_dir when it
    made it (MADE_HERE says so) and nothing else is left in it. A file of someone else's in either keeps its folder."""
    copied = []
    if (media / MANIFEST).exists():
        with open(media / MANIFEST, newline="", encoding="utf-8") as handle:
            copied = [media / row["target"] for row in csv.DictReader(handle)]
    gone = 0
    folders = {media}
    for path in copied:
        if path.is_file():
            path.unlink()
            gone += 1
        folders.update(parent for parent in path.parents if media in parent.parents)
    (media / MANIFEST).unlink(missing_ok=True)
    shutil.rmtree(media / BACKUP_FOLDER, ignore_errors=True)
    for folder in sorted(folders, key=lambda folder: len(folder.parts), reverse=True):
        try:
            folder.rmdir()  # only when empty
        except OSError:
            pass
    if (work_dir / MADE_HERE).exists() and set(os.listdir(work_dir)) == {MADE_HERE}:
        (work_dir / MADE_HERE).unlink()
        work_dir.rmdir()
    typer.echo(f"Everything copied is in its library: deleted the {gone:,} files copied into {media}" + (f", and {work_dir}" if not work_dir.exists() else ""), err=True)
