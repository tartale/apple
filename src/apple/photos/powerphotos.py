"""Talks to PowerPhotos through the bundled AppleScript files, and reads library versions and contents from disk."""
import fcntl
import fnmatch
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple, TypeVar

from apple.photos import matching

T = TypeVar("T")

APPLESCRIPTS = Path(__file__).parent / "applescript"
# Where database copies are read: on local disk, since SQLite cannot use a write-ahead log on a network share, and
# TMPDIR can point into a checkout that is one.
SCRATCH_ROOT = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "apple" / "scratch"
LOCK_FILE = SCRATCH_ROOT.parent / "powerphotos.lock"  # on local disk too: a lock on a network share can fail with a bad file descriptor

# The file name endings that count as photos and as videos. The same lists are in copy-photos.applescript.
EXTENSIONS = {
    "photos": (".jpg", ".jpeg", ".png", ".heic", ".gif", ".tif", ".tiff", ".dng", ".cr2", ".nef", ".arw"),
    "videos": (".mov", ".mp4", ".m4v", ".avi", ".3gp", ".3g2", ".mpg", ".mpeg"),
}

UPGRADE_NEEDED = 5  # PowerPhotos' error number for "Library needs upgrade"


class PowerPhotosError(Exception):
    def __init__(self, message: str, number: Optional[int] = None):
        super().__init__(message)
        self.number = number


class Busy(Exception):
    pass


def run_applescript(name: str, *args: str) -> str:
    """Runs a bundled AppleScript with osascript; returns its output or raises PowerPhotosError."""
    result = subprocess.run(
        ["osascript", str(APPLESCRIPTS / name), *args], capture_output=True, text=True
    )
    if result.returncode != 0:
        message = result.stderr.strip()
        match = re.search(r"\((-?\d+)\)\s*$", message)
        raise PowerPhotosError(message, int(match.group(1)) if match else None)
    return result.stdout.strip()


def listing_rows() -> List[Tuple[str, Path, str]]:
    """Every library in PowerPhotos' list as (name, path on disk, the name of its library group or ""). PowerPhotos allows two
    with the same name."""
    found = []
    for line in run_applescript("libraries.applescript").splitlines():
        name, _, rest = line.partition("\t")
        path, _, group = rest.partition("\t")
        if name:
            found.append((name, Path(path), group.strip()))
    return found


def listing() -> List[Tuple[str, Path]]:
    """Every library in PowerPhotos' list as (name, path on disk)."""
    return [(name, path) for name, path, _ in listing_rows()]


def groups() -> Dict[str, List[str]]:
    """The library groups of PowerPhotos' list: group name -> the names of its libraries, in list order."""
    found: Dict[str, List[str]] = {}
    for name, _, group in listing_rows():
        if group:
            found.setdefault(group, []).append(name)
    return found


def duplicate_names(entries: List[Tuple[str, Path]]) -> str:
    """A sentence naming the libraries that share a name and where each is, or "" when every name is unique."""
    paths: Dict[str, List[Path]] = {}
    for name, path in entries:
        paths.setdefault(name, []).append(path)
    clashes = [f"{name} ({', '.join(str(path) for path in where)})" for name, where in paths.items() if len(where) > 1]
    return f"These PowerPhotos libraries share a name, so it is not clear which one is meant: {'; '.join(clashes)}." if clashes else ""


class Libraries(dict):
    """The libraries in PowerPhotos' list: name -> path on disk. A library in a library group has the name `Group/Name`, so a
    library group is a namespace and two groups can each hold a `photos-2018`; its plain name works too when no other library
    has it, and for the library that is in no group when one is (a plain name that several libraries share is in ambiguous,
    with the names that tell them apart). specs maps a name to what the scripts take: `Group<TAB>Name` for a library in a group."""

    def __init__(self) -> None:
        super().__init__()
        self.specs: Dict[str, str] = {}
        self.ambiguous: Dict[str, List[str]] = {}


def libraries() -> Libraries:
    """The libraries in PowerPhotos' list, by the names Libraries describes. Raises PowerPhotosError when two in the same
    group (or both in none) share a name."""
    rows = listing_rows()
    clash = duplicate_names([(f"{group}/{name}" if group else name, path) for name, path, group in rows])
    if clash:
        raise PowerPhotosError(f"{clash} Rename one in PowerPhotos.")
    found = Libraries()
    by_name: Dict[str, List[Tuple[str, Path, str]]] = {}
    for row in rows:
        by_name.setdefault(row[0], []).append(row)
        name, path, group = row
        if group:
            found[f"{group}/{name}"] = path
            found.specs[f"{group}/{name}"] = f"{group}\t{name}"
    for name, same in by_name.items():
        loose = [row for row in same if not row[2]]
        chosen = loose[0] if loose else same[0] if len(same) == 1 else None
        if chosen is None:
            found.ambiguous[name] = [f"{group}/{name}" for _, _, group in same]
            continue
        found[name] = chosen[1]
        found.specs[name] = f"{chosen[2]}\t{name}" if chosen[2] else name
    return found


def script_name(libraries: dict, name: str) -> str:
    """What the AppleScripts take for the library called name: `Group<TAB>Name` for a library in a library group, else its name."""
    return getattr(libraries, "specs", {}).get(name, name)


def plain_name(libraries: dict, name: str) -> str:
    """The name PowerPhotos itself shows for the library called name (without its group)."""
    return script_name(libraries, name).rpartition("\t")[2]


def photos_query(db: sqlite3.Connection, trashed: bool = False) -> str:
    """The query for a library's photos. Older Photos databases lack some columns (a burst is marked by ZAVALANCHEUUID
    where ZAVALANCHEKIND does not exist yet), so each is used only when it is there."""
    asset = {row[1] for row in db.execute("pragma table_info(ZASSET)")}
    attributes = {row[1] for row in db.execute("pragma table_info(ZADDITIONALASSETATTRIBUTES)")}
    hidden = "a.ZVISIBILITYSTATE != 0" if "ZVISIBILITYSTATE" in asset else "0"
    burst = "a.ZAVALANCHEKIND != 0" if "ZAVALANCHEKIND" in asset else "a.ZAVALANCHEUUID is not null" if "ZAVALANCHEUUID" in asset else "0"
    shared = "x.ZSYNDICATIONIDENTIFIER" if "ZSYNDICATIONIDENTIFIER" in attributes else "null"
    uuid = "a.ZUUID" if "ZUUID" in asset else "null"
    stable = "x.ZORIGINALSTABLEHASH" if "ZORIGINALSTABLEHASH" in attributes else "null"  # iCloud's fingerprint of the original
    cloud = "a.ZCLOUDASSETGUID" if "ZCLOUDASSETGUID" in asset else "null"  # iCloud's id for the asset
    width = "coalesce(nullif(x.ZORIGINALWIDTH, 0), a.ZWIDTH)" if "ZORIGINALWIDTH" in attributes and "ZWIDTH" in asset else "a.ZWIDTH" if "ZWIDTH" in asset else "null"
    height = "coalesce(nullif(x.ZORIGINALHEIGHT, 0), a.ZHEIGHT)" if "ZORIGINALHEIGHT" in attributes and "ZHEIGHT" in asset else "a.ZHEIGHT" if "ZHEIGHT" in asset else "null"
    return f"""
        select datetime(a.ZDATECREATED + 978307200, 'unixepoch'), x.ZORIGINALFILESIZE, coalesce(x.ZORIGINALFILENAME, a.ZFILENAME),
               {hidden}, {burst}, a.ZDIRECTORY, a.ZFILENAME, {shared}, a.ZDATECREATED, {uuid}, {stable}, {cloud}, {width}, {height}
        from ZASSET a left join ZADDITIONALASSETATTRIBUTES x on x.ZASSET = a.Z_PK
        where a.ZTRASHEDSTATE {"!=" if trashed else "="} 0
    """


READ_ERRORS = (sqlite3.Error, KeyError, TypeError, ValueError, plistlib.InvalidFileException)


def read_file(database: Path, reader: Callable[[sqlite3.Connection], T], mode: str = "ro") -> T:
    connection = sqlite3.connect(f"file:{database}?mode={mode}", uri=True)
    try:
        return reader(connection)
    finally:
        connection.close()


def read_database(library: Path, reader: Callable[[sqlite3.Connection], T]) -> T:
    """Runs reader on a library's Photos database, opened read-only; raises OSError or a READ_ERRORS error.

    The value Photos just wrote can still be in the write-ahead log (Photos.sqlite-wal) and not yet in the database
    file, so the log is read too: the database is opened where it is, or, where that cannot work (a read-only location,
    a network share), a copy of the database with its log is read.
    """
    database = library / "database" / "Photos.sqlite"
    if not database.exists():
        raise FileNotFoundError(f"{database} does not exist")

    try:
        return read_file(database, reader)
    except READ_ERRORS as in_place:
        first = in_place
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SCRATCH_ROOT) as scratch:
        for suffix in ("", "-wal"):  # the -shm index is rebuilt from the log
            source = database.with_name(database.name + suffix)
            if source.exists():
                shutil.copyfile(source, Path(scratch) / source.name)
        # the copy is ours to write to: SQLite needs that to build the log's index (-shm) beside a database in WAL mode
        try:
            return read_file(Path(scratch) / database.name, reader, mode="rw")
        except READ_ERRORS as copied:
            raise type(copied)(f"{copied} (reading the copy in {scratch}); in place: {first}") from copied


def model_version(library: Path, exact: bool = True) -> Optional[int]:
    """The Photos database version (PLModelVersion) of a library, or None when it cannot be read.

    A library made by an older Photos has a lower number, and Photos must upgrade it before it accepts photos.
    exact reads the write-ahead log too, which on a network share means copying the database. Without it the database
    file is read where it is, without locking: instant, but a version Photos just wrote and has not yet checkpointed
    out of the log is missed.
    """
    def read(db: sqlite3.Connection):
        return db.execute("select Z_PLIST from Z_METADATA").fetchone()

    try:
        row = read_database(library, read) if exact else read_file(library / "database" / "Photos.sqlite", read, mode="ro&immutable=1")
        return int(plistlib.loads(row[0])["PLModelVersion"])
    except (OSError, *READ_ERRORS):
        return None


def normalized_name(name: str) -> str:
    """A file name as PowerPhotos compares it: without regard to case, and .jpeg is .jpg."""
    lowered = name.lower()
    return lowered[:-5] + ".jpg" if lowered.endswith(".jpeg") else lowered


def named(patterns: Optional[List[str]], name: str) -> bool:
    """Whether a file name is one of the names asked for: True when none were asked for, else when any pattern matches the name, or
    the name without its extension (`IMG_0897` is `IMG_0897.JPG` and `IMG_0897.MOV`), or the name without the iCloud fingerprint a
    backup adds to a name it had to change (`IMG_0220` is `IMG_0220_Aa3EX7fbanEOah0Y2+d2U9K60kkp.JPG`), as names are compared everywhere
    (case ignored, `.jpeg` is `.jpg`), a `*` standing for any characters and a `?` for one (a `[` is just that character), and `{049..163}`
    for each number of that range (see numbered)."""
    if not patterns:
        return True
    full = normalized_name(name)
    stem, extension = os.path.splitext(full)
    bare = stem[:-29] if matching.fingerprint_in(name) else stem  # the `_` and the 28 characters
    return any(fnmatch.fnmatchcase(text, normalized_name(one).replace("[", "[[]"))
               for pattern in patterns for one in numbered(pattern) for text in (full, stem, bare, bare + extension))


NUMBER_RANGE = re.compile(r"\{(\d+)\.\.(\d+)\}")


def numbered(pattern: str) -> List[str]:
    """The patterns a pattern with a range of numbers stands for, as a shell spells it: `trip {049..163}.jpg` is `trip 049.jpg` to
    `trip 163.jpg`, each number as wide as the first is written (049: three digits). Without a range, the pattern itself."""
    found = NUMBER_RANGE.search(pattern)
    if not found:
        return [pattern]
    low, high = int(found.group(1)), int(found.group(2))
    width = len(found.group(1)) if found.group(1).startswith("0") else 0
    step = 1 if high >= low else -1
    return [one for number in range(low, high + step, step)
            for one in numbered(pattern[:found.start()] + str(number).zfill(width) + pattern[found.end():])]


def media_of(name: str) -> Optional[str]:
    """photos or videos by the ending of a file name, None for a type that is neither."""
    lowered = name.lower()
    return next((kind for kind, endings in EXTENSIONS.items() if lowered.endswith(endings)), None)


def of_media(photos: Counter, media: str) -> Counter:
    """The photos (see photos()) whose file name ends like a photo or video, as `media` says; all keeps everything."""
    if media == "all":
        return photos
    return Counter({key: count for key, count in photos.items() if key[2].lower().endswith(EXTENSIONS[media])})


class Photos(NamedTuple):
    """What a library holds, not counting the trash, each a count of (date, size, file name) triples: the visible items,
    the hidden ones (Photos keeps them out of view and PowerPhotos does not list them), and which of the hidden ones are
    members of a burst. files says where each item's original should be, as paths below the library. shared holds the
    keys of the items that came from Messages (Shared with You): until they are saved to the library, Photos keeps a
    placeholder with no original; identifiers maps each of those keys to its Messages identifier, which names the attachment
    folder in Messages. superseded counts the stand-ins left out of visible and hidden: shared placeholders, and hidden items whose original file is gone, that
    the library also has a real visible photo for with the same file name taken within two days (an imported copy). The
    picture is there, and the stand-in can never be saved. uuids maps each key to the Photos identifiers of its items (the
    start of the id PowerPhotos gives a photo, `<uuid>/L0/001`), the one exact way to name a photo. trashed counts the items
    in Recently Deleted, which the rest leaves out: Photos still knows them when it looks for a duplicate. ids maps a key to the
    ids iCloud gave its items, {kind: {values}} (and its pixel size, as `dims`: `<larger>x<smaller>`): `stable` (the fingerprint of the original, which also ends a backup file's name
    when its name was taken) and `cloud` (the asset's id); trashed_ids is the same for the trash. A library that was not synced
    with iCloud has none."""
    library: Path
    visible: Counter
    hidden: Counter
    bursts: Counter
    files: dict
    shared: set
    superseded: Counter
    identifiers: dict
    uuids: dict
    trashed: Counter = Counter()
    ids: dict = {}
    trashed_ids: dict = {}
    originals: Optional[bool] = None  # whether originals are stored where they are looked for (None: the library has an originals folder)

    def original_missing(self, key: tuple) -> bool:
        """True when the item's original file is not stored in the library (Photos keeps a placeholder for photos whose
        original lives only elsewhere, and PowerPhotos does not list those). A library with no originals folder, such as
        one from an older Photos, is never reported as missing a file."""
        if not (self.originals if self.originals is not None else (self.library / "originals").is_dir()):
            return False
        paths = self.files.get(key, [])
        return bool(paths) and not any((self.library / path).exists() for path in paths)


def merge_photos(parts: List[Photos]) -> Photos:
    """The photos of several libraries (a library group) as one: each count added, so a photo two of them hold is counted twice
    (as `diff` counts it unless told to count every copy), and the paths of the files made absolute, so that the result is
    read from the root."""
    files: dict = {}
    uuids: dict = {}
    identifiers: dict = {}
    ids: dict = {}
    trashed_ids: dict = {}
    for part in parts:
        for key, stored in part.files.items():
            files.setdefault(key, []).extend(str(part.library / path) for path in stored)
        for key, found in part.uuids.items():
            uuids.setdefault(key, []).extend(found)
        identifiers.update(part.identifiers)
        for target, source in ((ids, part.ids), (trashed_ids, part.trashed_ids)):
            for key, kinds in source.items():
                for kind, values in kinds.items():
                    target.setdefault(key, {}).setdefault(kind, set()).update(values)
    return Photos(
        Path("/"), sum((p.visible for p in parts), Counter()), sum((p.hidden for p in parts), Counter()), sum((p.bursts for p in parts), Counter()),
        files, set().union(*(p.shared for p in parts)), sum((p.superseded for p in parts), Counter()), identifiers, uuids,
        sum((p.trashed for p in parts), Counter()), ids, trashed_ids, any((p.library / "originals").is_dir() for p in parts),
    )


def note_ids(ids: dict, key: tuple, stable, cloud, width=None, height=None) -> None:
    """Records the iCloud ids of an item under its key, and its pixel size as `dims` (`<larger>x<smaller>`: a rotated copy has the same)."""
    for kind, value in (("stable", stable), ("cloud", cloud)):
        if isinstance(value, str) and value:
            ids.setdefault(key, {}).setdefault(kind, set()).add(value)
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        ids.setdefault(key, {}).setdefault("dims", set()).add(f"{max(width, height)}x{min(width, height)}")


def library_photos(library: Path) -> Photos:
    """Reads a library's photos from its database; PowerPhotos is not involved. Raises PowerPhotosError when the
    database cannot be read."""
    try:
        rows, trash = read_database(library, lambda db: (db.execute(photos_query(db)).fetchall(), db.execute(photos_query(db, True)).fetchall()))
    except (OSError, *READ_ERRORS) as error:
        raise PowerPhotosError(f"Could not read the photos of {library}: {error}")
    visible, hidden, bursts, files, shared, superseded, identifiers = Counter(), Counter(), Counter(), {}, set(), Counter(), {}
    real = {}  # lower-case file name -> capture times (seconds) of the visible photos that have their original
    for _, size, name, is_hidden, *_, taken, _uuid, _stable, _cloud, _width, _height in rows:
        if size and taken is not None and not is_hidden:
            real.setdefault(name.lower(), []).append(taken)
    has_originals = (library / "originals").is_dir()
    uuids: dict = {}
    ids: dict = {}
    for when, size, name, is_hidden, is_burst, directory, stored_as, is_shared, taken, uuid, stable, cloud, width, height in rows:
        key = (when, str(size), name)
        if taken is not None and any(abs(taken - other) < 172800 for other in real.get(name.lower(), [])):
            # a stand-in without its original (a shared placeholder, or a hidden item whose file is gone) whose picture
            # has been imported as a real photo
            no_file = has_originals and directory is not None and stored_as and not (library / "originals" / str(directory) / stored_as).exists()
            if (is_shared and not size) or (is_hidden and no_file):
                superseded[key] += 1
                continue
        (hidden if is_hidden else visible)[key] += 1
        if uuid:
            uuids.setdefault(key, []).append(uuid)
        note_ids(ids, key, stable, cloud, width, height)
        if is_hidden and is_burst:
            bursts[key] += 1
        if is_shared:
            shared.add(key)
            identifiers[key] = is_shared
        if directory is not None and stored_as:
            files.setdefault(key, []).append(f"originals/{directory}/{stored_as}")
    trashed, trashed_ids = Counter(), {}
    for when, size, name, *_, stable, cloud, width, height in trash:
        trashed[(when, str(size), name)] += 1
        note_ids(trashed_ids, (when, str(size), name), stable, cloud, width, height)
    return Photos(library, visible, hidden, bursts, files, shared, superseded, identifiers, uuids, trashed, ids, trashed_ids)


def photos(library: Path) -> Counter:
    """The visible items of a library (see library_photos): the ones PowerPhotos lists."""
    return library_photos(library).visible


def libraries_open_in_photos() -> List[Path]:
    """The libraries the running Photos app has open, found from the database file it holds (lsof). Photos also keeps
    its own Syndication library (Shared with You), which is not one you choose, so it is left out. Empty when Photos is
    not running."""
    result = subprocess.run(["lsof", "-c", "Photos", "-Fn"], capture_output=True, text=True)
    found = []
    for line in result.stdout.splitlines():
        if line.startswith("n") and line.endswith(".photoslibrary/database/Photos.sqlite"):
            library = Path(line[1:]).parent.parent
            if library.name != "Syndication.photoslibrary" and library not in found:
                found.append(library)
    return found


def open_in_photos(library: Path, hidden: bool = False) -> None:
    """Asks Photos to open the library. hidden launches it in the background (`open -g -j`: not brought to the front, with no
    window shown), though an app that restores its windows may show one anyway."""
    subprocess.run(["open", *(["-g", "-j"] if hidden else []), "-a", "Photos", str(library)], check=False)


def quit_photos() -> None:
    """Asks Photos to quit; a Photos that is not running, or that will not, is left as it is."""
    try:
        run_applescript("quit-photos.applescript")
    except PowerPhotosError:
        pass


def kill_photos() -> None:
    """Ends Photos at once, and the photolibraryd daemon that does its library work (macOS starts it again), for a Photos that is stuck
    in an import and so will not quit when asked (`killall` matches the exact name)."""
    subprocess.run(["killall", "-9", "Photos"], capture_output=True, check=False)  # a stuck Photos ignores the polite signal
    subprocess.run(["killall", "photolibraryd"], capture_output=True, check=False)


def photos_running() -> bool:
    """Whether a Photos process exists, hung or not (asking Photos itself gets no answer from one that is hung)."""
    return subprocess.run(["pgrep", "-x", "Photos"], capture_output=True, check=False).returncode == 0


@contextmanager
def one_at_a_time() -> Iterator[None]:
    """Holds a lock for the whole operation; the system drops it if this process dies. Raises Busy if it is taken."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_FILE, "w")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy("Another apple photos copy or split is already running.")
        yield
    finally:
        try:
            handle.close()  # closing releases the lock; a failure here must not hide how the operation ended
        except OSError:
            pass
