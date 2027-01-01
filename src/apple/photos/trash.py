"""`./apple photos trash`: what the libraries hold in Recently Deleted, and a walk through them in Photos to empty it.

Photos keeps a deleted photo in Recently Deleted for 30 days, then deletes it for good; only Photos can delete it sooner (neither
its AppleScript nor PowerPhotos' can), so `trash open` opens each library that has something there, for you to choose Recently
Deleted and Delete All, and goes on to the next once it is empty. What a library holds there is read from its database.
"""
import select
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, List, NamedTuple, Optional

import typer

from apple.photos import powerphotos as pp
from apple.photos.library_commands import count, fail, group_members, known_libraries, looks_like_a_path, need
from apple.photos.recover_sources import PACKAGES, has_database
from apple.photos.split_plan import format_size
from apple.platform import require_macos

APPLE_EPOCH = 978307200  # 2001-01-01, which the Photos database counts its seconds from
KEPT_DAYS = 30  # how long Photos keeps a photo in Recently Deleted
POLL_SECONDS = 5.0  # between looks at a library open in Photos
EXPIRED_WAIT_SECONDS = 120.0  # how long a library whose items are all past their 30 days is left open for Photos to delete them
QUIT_WAIT_SECONDS = 120.0  # for Photos to go away after it is asked to quit


class Deleted(NamedTuple):
    """An item in Recently Deleted: its file name, its size in bytes, when it was taken and when it was deleted (UTC, or None)."""
    name: str
    size: int
    taken: Optional[datetime]
    deleted: Optional[datetime]


def libraries_of(sources: List[str]) -> List[tuple]:
    """(label, path) of each library the sources stand for, in order and each once: a library group of PowerPhotos (its libraries), a
    folder that holds libraries (each .photoslibrary in it with a database), the path of a library, or a library's name in PowerPhotos."""
    found: List[tuple] = []
    for source in sources:
        path = Path(source).expanduser()
        if path.is_dir() and not (path.name.endswith(PACKAGES) or has_database(path)):
            inside = [(f"{path.resolve().name}/{entry.name[:-len('.photoslibrary')]}", entry) for entry in sorted(path.glob("*.photoslibrary")) if has_database(entry)]
            if not inside:
                fail(f"{source} holds no Photos library")
            found += inside
        elif path.is_dir() or looks_like_a_path(source):
            if not path.is_dir():
                fail(f"{source} does not exist.")
            found.append((path.name[:-len(".photoslibrary")] if path.name.endswith(".photoslibrary") else str(path), path))
        else:
            members = group_members(source)
            libraries = known_libraries()
            found += [(name, need(libraries, name)) for name in (members if members is not None else [source])]
    unique, seen = [], set()
    for label, path in found:
        if path.resolve() not in seen:
            seen.add(path.resolve())
            unique.append((label, path))
    return unique


def recently_deleted(library: Path) -> List[Deleted]:
    """What the library holds in Recently Deleted, read from its database (with what Photos wrote moments ago)."""

    def read(db) -> list:
        assets = "ZASSET" if db.execute("select 1 from sqlite_master where name = 'ZASSET'").fetchone() else "ZGENERICASSET"
        columns = {row[1] for row in db.execute(f"pragma table_info({assets})")}
        deleted = "a.ZTRASHEDDATE" if "ZTRASHEDDATE" in columns else "null"
        return db.execute(
            f"select coalesce(x.ZORIGINALFILENAME, a.ZFILENAME), x.ZORIGINALFILESIZE, a.ZDATECREATED, {deleted} "
            f"from {assets} a left join ZADDITIONALASSETATTRIBUTES x on x.ZASSET = a.Z_PK where a.ZTRASHEDSTATE != 0"
        ).fetchall()

    def when(seconds) -> Optional[datetime]:
        return datetime.fromtimestamp(seconds + APPLE_EPOCH, timezone.utc) if seconds is not None else None

    return [Deleted(name or "", size or 0, when(taken), when(deleted)) for name, size, taken, deleted in pp.read_database(library, read)]


def expired(item: Deleted, now: Optional[datetime] = None) -> bool:
    """Whether the item's 30 days are over: Photos no longer shows it in Recently Deleted, and deletes it itself (while it has the
    library open, when it gets to it); until then the database keeps it."""
    return item.deleted is not None and item.deleted + timedelta(days=KEPT_DAYS) <= (now or datetime.now(timezone.utc))


def read_all(libraries: List[tuple]) -> List[tuple]:
    """(label, path, what it holds in Recently Deleted, or None when it cannot be read) for each library."""
    found = []
    for label, path in libraries:
        try:
            found.append((label, path, recently_deleted(path)))
        except (OSError, *pp.READ_ERRORS) as error:
            typer.echo(f"{label}: cannot be read ({error})", err=True)
            found.append((label, path, None))
    return found


def libraries(number: int) -> str:
    return f"{number} librar" + ("y" if number == 1 else "ies")


def day(moment: Optional[datetime]) -> str:
    return moment.strftime("%Y-%m-%d") if moment else "?"


SourcesArgument = Annotated[
    List[str],
    typer.Argument(metavar="SOURCE", help="What to look at: a library group in PowerPhotos (all its libraries), a folder that holds libraries (each .photoslibrary in it), the path of a library, or a library's name from `./apple photos libraries`."),
]


def list_command(
    sources: SourcesArgument,
    all_items: Annotated[bool, typer.Option("--all", help="Also list each item: when it was deleted, when it was taken, its size and its name.")] = False,
    photos: Annotated[bool, typer.Option("--photos", help="As --all, for the photos only; the libraries and their totals too are of photos only.")] = False,
    videos: Annotated[bool, typer.Option("--videos", help="As --all, for the videos only; the libraries and their totals too are of videos only.")] = False,
) -> None:
    """List the libraries that have something in Recently Deleted: how many items, their size, and when Photos deletes the first of them
    for good (30 days after it was deleted). --all, --photos or --videos also lists the items. It reads the databases only, so it runs
    anywhere the libraries can be read."""
    if all_items + photos + videos > 1:
        raise typer.BadParameter("give one of --all, --photos and --videos")
    kind = "photos" if photos else "videos" if videos else None
    noun = {"photos": "photo", "videos": "video"}.get(kind, "item")
    rows = [(label, path, held if held is None or kind is None else [item for item in held if (pp.media_of(item.name) or "photos") == kind])
            for label, path, held in read_all(libraries_of(sources))]
    empty = [label for label, _, held in rows if held == []]
    shown = [(label, held) for label, _, held in rows if held]
    width = max((len(label) for label, _ in shown), default=0)
    for label, held in shown:
        over = [item for item in held if expired(item)]
        due = min((item.deleted + timedelta(days=KEPT_DAYS) for item in held if item.deleted and not expired(item)), default=None)
        gone = "" if due is None else f"; due to be deleted for good from {day(due)}"
        if over:
            gone += f"; {'all' if len(over) == len(held) else len(over)} past {KEPT_DAYS} days: Photos no longer shows them, and deletes them itself"
        typer.echo(f"{label.ljust(width)}  {count(len(held), noun):>11}  {format_size(sum(item.size for item in held)):>9}{gone}")
        if all_items or kind:
            for item in sorted(held, key=lambda item: (item.deleted or datetime.min.replace(tzinfo=timezone.utc), item.name)):
                typer.echo(f"    deleted {day(item.deleted)}  taken {day(item.taken)}  {format_size(item.size):>9}  {item.name}")
    if shown:
        total = sum(len(held) for _, held in shown)
        typer.echo(f"{count(total, noun)} ({format_size(sum(item.size for _, held in shown for item in held))}) in Recently Deleted in {libraries(len(shown))}" + (f"; {len(empty)} have none there" if empty else ""), err=True)
    else:
        typer.echo(f"No {noun}s in Recently Deleted in {libraries(len(empty))}", err=True)


def enter_pressed() -> bool:
    """Whether Enter was pressed at the terminal since the last look (without waiting for it)."""
    if not sys.stdin.isatty():
        return False
    ready, _, _ = select.select([sys.stdin], [], [], 0)
    if ready:
        sys.stdin.readline()
        return True
    return False


def open_command(sources: SourcesArgument) -> None:
    """[macOS only] Open each library that has something in Recently Deleted in Photos, one after another, for you to empty it there:
    choose Recently Deleted in the sidebar, then Delete All. Once what Photos shows there is gone (read from its database: an item
    past its 30 days it no longer shows, and deletes itself), or when you press Enter to skip it, Photos is asked to quit and the next
    library is opened. A library that holds only items past their 30 days is left open a couple of minutes for Photos to delete them,
    with nothing for you to do."""
    require_macos()
    rows = [(label, path, held) for label, path, held in read_all(libraries_of(sources)) if held]
    if not rows:
        typer.echo("Nothing in Recently Deleted: no library to open.", err=True)
        return
    try:
        with pp.one_at_a_time():
            for number, (label, path, held) in enumerate(rows, 1):
                shown = [item for item in held if not expired(item)]
                size = format_size(sum(item.size for item in shown or held))
                if shown:
                    typer.echo(f"{label} ({number} of {len(rows)}): {count(len(shown), 'item')} ({size}) in Recently Deleted. "
                               "In Photos, choose Recently Deleted, then Delete All; press Enter here to skip it.", err=True)
                else:
                    typer.echo(f"{label} ({number} of {len(rows)}): its {count(len(held), 'item')} ({size}) are past {KEPT_DAYS} days, so Photos no longer shows "
                               "them and deletes them itself: nothing to do, it is open for Photos to get to them (press Enter to go on).", err=True)
                pp.open_in_photos(path)
                until = time.monotonic() + EXPIRED_WAIT_SECONDS
                while True:
                    time.sleep(POLL_SECONDS)
                    if enter_pressed():
                        typer.echo(f"{label}: skipped", err=True)
                        break
                    try:
                        left = recently_deleted(path)
                    except (OSError, *pp.READ_ERRORS):
                        continue  # Photos may be writing it
                    if shown and not [item for item in left if not expired(item)]:
                        typer.echo(f"{label}: Recently Deleted is empty" + (f" ({count(len(left), 'item')} past {KEPT_DAYS} days Photos deletes itself)" if left else ""), err=True)
                        break
                    if not shown and (not left or time.monotonic() >= until):
                        typer.echo(f"{label}: " + ("Photos deleted them" if not left else f"{count(len(left), 'item')} still there: Photos deletes them later, while it has the library open"), err=True)
                        break
                pp.quit_photos()
                quit_by = time.monotonic() + QUIT_WAIT_SECONDS
                while pp.libraries_open_in_photos() and time.monotonic() < quit_by:
                    time.sleep(POLL_SECONDS)
    except pp.Busy as error:
        fail(str(error))
