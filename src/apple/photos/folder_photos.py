"""A folder of photo and video files read as if it were a library, so that `diff` can compare a library with a folder.

A file is its modification time (taken as its capture time, in UTC), its size and its name: the same triple a library's database
gives a photo, so the two compare with no further rule. That is right for what a backup or a copy keeps (camera files, an iCloud
backup, Time Machine) and wrong for a file that was re-saved, whose modification time is the day it was saved. Libraries
inside the folder are not read, and neither is what a disk keeps for itself (@eaDir, .Spotlight-V100, ...). Time Machine's
linked folders are followed, as `find` does, and a file hard-linked into many snapshots counts once. A folder is read with the
cache `find` uses (see recover_cache): a directory whose modification time is what it was is not listed again, which is quick
but does not notice a file written over in place; refresh reads everything again.
"""
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from apple.photos import exif as exif_module
from apple.photos import image_size as image_size_module
from apple.photos import matching
from apple.photos import powerphotos as pp
from apple.photos.progress import Progress, duration
from apple.photos.recover_cache import Cache, fingerprint
from apple.photos.recover_sources import IGNORED_FOLDERS, PACKAGES, has_database, resolve, walk

STILLS = (".heic", ".jpg", ".jpeg")  # the photo of a Live Photo, the likelier first
CLIPS = (".mov", ".mp4")  # its video


def with_live_photos(photos: pp.Photos) -> Tuple[pp.Photos, Dict[str, str]]:
    """The photos of a folder with each Live Photo as the one photo it is, and {the file of its photo: the file of its video}: the
    videos are no photos of their own, and of a photo's copies the one that has a video is first. A Live Photo is a photo and a video in
    the same folder with the same name but for the ending; Photos makes one of them when they are imported together."""
    beside: Dict[tuple, Dict[str, str]] = {}
    for path in (path for paths in photos.files.values() for path in paths):
        folder, name = os.path.split(path)
        stem, ending = os.path.splitext(name)
        if ending.lower() in STILLS + CLIPS:
            beside.setdefault((folder, stem.lower()), {})[ending.lower()] = path
    clips = {}
    for endings in beside.values():
        still = next((endings[ending] for ending in STILLS if ending in endings), None)
        clip = next((endings[ending] for ending in CLIPS if ending in endings), None)
        if still and clip:
            clips[still] = clip
    if not clips:
        return photos, clips
    Progress().line(f"{len(clips):,} Live Photo{'' if len(clips) == 1 else 's'}: the video goes with its photo")
    halves = set(clips.values())
    files = {key: sorted((path for path in paths if path not in halves), key=lambda path: path not in clips) for key, paths in photos.files.items()}
    files = {key: paths for key, paths in files.items() if paths}
    return photos._replace(files=files, visible=Counter({key: len(paths) for key, paths in files.items()})), clips


def is_folder(text: str) -> bool:
    """Whether text names a folder of files (as opposed to a library: a .photoslibrary, or a name PowerPhotos knows)."""
    path = Path(text).expanduser()
    return path.is_dir() and not text.rstrip("/").endswith(PACKAGES) and not has_database(path)


def folder_photos(folder: Path, say: Optional[Callable[[str], None]] = None, refresh: bool = False, exif: bool = False, dimensions: bool = False,
                  name_filter: Optional[List[str]] = None, exclude: Optional[Path] = None) -> pp.Photos:
    """The photos and videos below folder as a pp.Photos: all visible, none hidden, burst or shared, and with no original
    missing; `files` gives each one's paths (every copy, in order), which for a library are paths below it. say(text) is told
    the notes of the walk. With refresh the cache is not used, and the result is saved. With exif a photo is dated by the capture
    time in its own metadata, as Photos dates it on import, when it has one (a file's capture time is cached with its modification time
    and size, so a file is opened again only when it changed). With dimensions each photo's pixel size is read from its header and
    kept, cached the same way, under `dims` in ids. With name_filter (patterns, see pp.named) only the files with a matching name are
    returned and have their capture time and pixel size read, so a refresh re-reads those and keeps what the cache holds for the others.
    exclude is a folder inside it that is not read."""
    path = folder.expanduser()
    progress, started, files, paths = Progress(), time.monotonic(), Counter(), {}
    real = resolve(path) or path
    cache, key = Cache(read=not refresh), fingerprint("tree", str(real))  # the key `find` uses for the same folder
    previous = cache.get(key)
    listings, remember, counts = previous[0] if previous else {}, {}, {}
    exif_key = fingerprint("exif", str(real))
    prior = cache.get(exif_key) if exif else None
    dates = prior[0] if prior else {}  # path -> [modification time, size, capture time, its offset], or just the first two when the file has none
    dims_key = fingerprint("dims", str(real))
    before = cache.get(dims_key) if dimensions else None
    sizes = before[0] if before else {}  # path -> [modification time, size, `<larger>x<smaller>`, or "" when it is not an image we can read]
    stored = Cache()  # what is saved, whether or not this run reads it: the files this run does not open keep their entries
    kept_dates = (stored.get(exif_key) or ({},))[0] if exif and name_filter else {}
    kept_sizes = (stored.get(dims_key) or ({},))[0] if dimensions and name_filter else {}
    new_dates, new_sizes = dict(kept_dates), dict(kept_sizes)
    dimensions_of: dict = {}
    left_out = exclude.expanduser().resolve() if exclude else None

    def skip(logical: Path, real: Path) -> bool:
        return logical.name in IGNORED_FOLDERS or logical.name.endswith(PACKAGES) or has_database(real) or (left_out is not None and real.resolve() == left_out)

    count = 0
    for entry in walk(real, skip, "all", say or (lambda text: progress.line(text)), logical_root=path, seen_directories=set(), seen_files=set(),
                      listings=listings, remember=remember, counts=counts):
        if entry.is_directory or entry.status is None or pp.media_of(entry.logical.name) is None:
            continue
        if not pp.named(name_filter, entry.logical.name):
            continue
        when = datetime.fromtimestamp(int(entry.status.st_mtime), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if exif and pp.media_of(entry.logical.name) == "photos":
            stamp = [int(entry.status.st_mtime), entry.status.st_size]
            known = dates.get(str(entry.real))
            taken = known[2:] if known and known[:2] == stamp else list(exif_module.capture_time(entry.real) or ())
            new_dates[str(entry.real)] = stamp + taken
            when = (exif_module.utc_of(*taken) if taken else None) or when
        photo = (when, str(entry.status.st_size), entry.logical.name)
        if dimensions and pp.media_of(entry.logical.name) == "photos":
            stamp = [int(entry.status.st_mtime), entry.status.st_size]
            known = sizes.get(str(entry.real))
            if known and known[:2] == stamp:
                text = known[2]
            else:
                found = image_size_module.image_size(entry.real)
                text = f"{found[0]}x{found[1]}" if found else ""
            new_sizes[str(entry.real)] = stamp + [text]
            if text:
                dimensions_of[photo] = text
        files[photo] += 1
        paths.setdefault(photo, []).append(str(entry.real))
        count += 1
        progress.update(f"Reading {path}: {count:,} files so far")
    if remember:
        cache.put(key, remember)
    if exif and new_dates != dates:
        cache.put(exif_key, new_dates)
    if dimensions and new_sizes != sizes:
        cache.put(dims_key, new_sizes)
    reused = counts.get("reused", 0)
    progress.line(f"Read {count:,} photos and videos of {path} ({duration(time.monotonic() - started)})" + (f" [{reused:,} of {reused + counts.get('read', 0):,} folders as cached]" if reused else ""))
    ids: dict = {}
    for photo in files:
        token = matching.fingerprint_in(photo[2])
        if token:
            ids.setdefault(photo, {}).setdefault("stable", set()).add(token)
    for photo, text in dimensions_of.items():
        ids.setdefault(photo, {}).setdefault("dims", set()).add(text)
    return pp.Photos(path, files, Counter(), Counter(), {photo: sorted(found) for photo, found in paths.items()}, set(), Counter(), {}, {}, Counter(), ids)
