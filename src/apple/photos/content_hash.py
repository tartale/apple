"""The SHA-256 of the files of photos, as ids for matching (`content=identical` in --diff-mode): the same bytes are the same photo. With
`metadata=ignore` it is the SHA-256 of the image data alone (a JPEG without its metadata), so the same image with other metadata around
it is the same photo.

Two files can only have the same bytes if they have the same size, so only a photo whose size also occurs on the other side, or twice
on its own (for finding copies within a side), is read. The same image can be in files of different sizes, so for the image a photo is
read when the other side has a photo whose size is within 10% of it.
A photo is its file: a library's original (below `originals/`) or a folder's file. A hash is cached with the file's modification time
and size, so a file is read again only when it changed; `refresh` reads them all again.
"""
import hashlib
import threading
import time
from bisect import bisect_left
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional

from apple.photos import file_compare
from apple.photos import powerphotos as pp
from apple.photos.matching import IMAGE, Ids
from apple.photos.progress import Progress, duration
from apple.photos.recover_cache import Cache, fingerprint

KIND = "sha256"
BLOCK = 1 << 20
IMAGE_SIZES = 0.10  # how far apart in size two files of one image are looked for
STAT_SECONDS = 30  # how long a file is given to answer a stat; a share that has stopped answering never does
READ_SECONDS = 60  # what a file is given to be read, besides a second for each megabyte
GIVE_UP_AFTER = 3  # files in a row that did not answer, after which the share is taken to have stopped answering


class Unresponsive(Exception):
    """The files being read are on a share that has stopped answering."""


def within(seconds: float, function: Callable, *args):
    """function(*args), or raises TimeoutError when it has not returned in seconds. A call that is stuck (on a network share that
    has stopped answering) cannot be stopped: it is left on a thread that does not hold the program up when it ends."""
    outcome: list = []

    def run() -> None:
        try:
            outcome.append((True, function(*args)))
        except BaseException as error:  # handed to the caller, as if function had been called there
            outcome.append((False, error))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if not outcome:
        raise TimeoutError
    ok, value = outcome[0]
    if not ok:
        raise value
    return value


def file_digest(path: Path) -> Optional[str]:
    """The SHA-256 of a file, as hex, or None when it cannot be read."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(BLOCK), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def content_ids(sides: List[pp.Photos], selected: List[Dict], refresh: bool = False, say: Optional[Callable[[str], None]] = None, kind: str = KIND) -> List[Ids]:
    """For each side, {photo: {kind: {hash}}} (kind `sha256` of the file, or `image` of its image data) for the photos (of selected,
    a Counter of the photos in range) whose size occurs on the other side (for the image, is within 10% of one there), or on the same
    side for another photo, and whose file can be read and has that size. One side alone finds the copies within it."""
    counts = [Counter(key[1] for key in chosen if key[1].isdigit() and int(key[1])) for chosen in selected]
    elsewhere = [set().union(*[set(other) for other_index, other in enumerate(counts) if other_index != index]) for index in range(len(counts))]
    sizes = [sorted(int(size) for size in count) for count in counts]

    def near(index: int, size: str) -> bool:
        """Whether a side other than index holds a file of about this size."""
        if not (size.isdigit() and int(size)):
            return False
        low, high = int(int(size) * (1 - IMAGE_SIZES)), int(int(size) * (1 + IMAGE_SIZES)) + 1
        return any(bisect_left(other, high) > bisect_left(other, low) for other_index, other in enumerate(sizes) if other_index != index)

    def wants(index: int, key: tuple) -> bool:
        return (near(index, key[1]) if kind == IMAGE else key[1] in elsewhere[index]) or counts[index][key[1]] > 1

    wanted = [
        [(key, path) for key in chosen if wants(index, key) for path in sides[index].files.get(key, [])[:1]]
        for index, chosen in enumerate(selected)
    ]
    total = sum(len(items) for items in wanted)
    if not total:
        return [{} for _ in sides]
    cache, key = Cache(), fingerprint(kind)
    previous = cache.get(key)
    stored = previous[0] if previous else {}  # every file ever hashed: one entry, so a refresh must add to it and not replace it
    known = {} if refresh else stored
    kept: Dict[str, list] = dict(stored)
    progress, started, done = Progress(), time.monotonic(), 0
    ids: List[Ids] = [{} for _ in sides]
    silent: List[Path] = []  # files that did not answer
    in_a_row = 0
    try:
        for index, items in enumerate(wanted):
            for photo, relative in items:
                path = Path(sides[index].library) / relative
                done += 1
                progress.update(f"Reading files to compare their bytes: {done:,}/{total:,}", always=True, detail=str(relative))
                try:
                    info = within(STAT_SECONDS, path.stat)
                    stamp = [int(info.st_mtime), info.st_size]
                    cached = known.get(str(path))
                    if str(info.st_size) != photo[1]:  # not the original the database describes (a placeholder, or a file that was changed)
                        digest = None
                    elif cached and cached[:2] == stamp:
                        digest = cached[2]
                    else:
                        digest = within(READ_SECONDS + info.st_size / 1_000_000, file_compare.image_digest if kind == IMAGE else file_digest, path)
                    in_a_row = 0
                except OSError:
                    in_a_row = 0
                    continue
                except TimeoutError:
                    silent.append(path)
                    in_a_row += 1
                    progress.line(f"No answer for {path}; skipped it")
                    if in_a_row >= GIVE_UP_AFTER:
                        raise Unresponsive(f"{in_a_row} files in a row did not answer, the last {path}: the share they are on has stopped answering. Read {done - in_a_row:,} of {total:,}, which are kept, so running this again goes on from there.")
                    continue
                if digest is None:
                    continue
                kept[str(path)] = stamp + [digest]
                ids[index].setdefault(photo, {}).setdefault(kind, set()).add(digest)
    finally:
        if kept != stored:
            cache.put(key, kept)
    (say or progress.line)(f"Read the bytes of {total:,} files to compare ({duration(time.monotonic() - started)})")
    if silent:
        (say or progress.line)(f"{len(silent):,} files did not answer in time and were not compared by their bytes:\n" + "\n".join(f"  {path}" for path in silent))
    return ids
