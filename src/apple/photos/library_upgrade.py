"""`apple photos libraries upgrade`: opens each library of a list in Photos, one after another, until Photos has upgraded it."""
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, List, Optional

import typer

from apple.platform import require_macos
from apple.photos import powerphotos as pp
from apple.photos.common import is_dry_run
from apple.photos.library_commands import fail, group_members, known_libraries, looks_like_a_path, need
from apple.photos.progress import duration

POLL_SECONDS = 5.0  # between looks at a library Photos is upgrading
QUIT_WAIT_SECONDS = 120.0  # for Photos to finish and go away after an upgrade


def wanted_libraries(arguments: List[str], libraries: dict) -> List[tuple]:
    """(label, path) for each library the arguments name, in order and each once: a library by its PowerPhotos name (`Name` or
    `Group/Name`), the path of a .photoslibrary, or a library group, which stands for all its libraries."""
    found: List[tuple] = []
    for argument in arguments:
        if Path(argument).expanduser().is_dir() or looks_like_a_path(argument):
            path = Path(argument).expanduser()
            if not path.is_dir():
                fail(f"{argument} does not exist.")
            found.append((str(path), path))
            continue
        members = group_members(argument)
        for name in members if members is not None else [argument]:
            found.append((name, need(libraries, name)))
    unique, seen = [], set()
    for label, path in found:
        if path.resolve() not in seen:
            seen.add(path.resolve())
            unique.append((label, path))
    return unique


def upgrade_one(label: str, path: Path, reference: int, timeout: float, hidden: bool = True) -> Optional[int]:
    """Has Photos open the library (hidden: in the background, with no window shown) until its version reaches reference, then lets
    Photos finish and quit. Returns the version it ended at, or None when it was not reached in timeout minutes (Photos is then
    left as it is: it may be waiting for a click)."""
    pp.open_in_photos(path, hidden)
    started = time.monotonic()
    deadline = started + timeout * 60
    looked = 0
    every = max(1, round(30 / max(POLL_SECONDS, 0.001)))  # a look is the database as it is on disk; every few looks it is read with its log too
    while True:
        # the database file as it is on disk is instant and can only be behind Photos; the exact read copies it
        version = pp.model_version(path, exact=looked % every == every - 1)
        if version is not None and version >= reference:
            break
        if time.monotonic() >= deadline:
            return None
        if looked and looked % every == 0:
            typer.echo(
                f"  still waiting ({duration(time.monotonic() - started)}): {label} is at version {version if version is not None else 'unknown'}, "
                f"needs {reference}.", err=True,
            )
        looked += 1
        time.sleep(POLL_SECONDS)
    pp.quit_photos()  # Photos finishes what it is doing before it quits
    quit_by = time.monotonic() + QUIT_WAIT_SECONDS
    while pp.libraries_open_in_photos() and time.monotonic() < quit_by:
        time.sleep(POLL_SECONDS)
    return pp.model_version(path, exact=True)


def upgrade_command(
    libraries: Annotated[
        Optional[List[str]],
        typer.Argument(metavar="LIBRARY", help="The libraries to upgrade, in order: a name from `./apple photos libraries` (`Group/Name` for a library in a library group), the path of a .photoslibrary, or a library group (all its libraries)."),
    ] = None,
    outdated: Annotated[
        bool,
        typer.Option("--outdated", help="Add every library of PowerPhotos' list that is older than the reference (what `libraries --outdated` lists)."),
    ] = False,
    against: Annotated[
        Optional[str],
        typer.Option(
            envvar="APPLE_PHOTOS_DEFAULT_LIBRARY",
            help="The library whose Photos database version is the reference: a name from `./apple photos libraries` or the path of a .photoslibrary. "
            "A library is upgraded until it has at least that version, so give the default library, the one Photos itself keeps current. "
            "Also read from APPLE_PHOTOS_DEFAULT_LIBRARY.",
        ),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option(help="Minutes to wait for Photos to upgrade one library before giving up on it and stopping."),
    ] = 60.0,
    visible: Annotated[
        bool,
        typer.Option("--visible", help="Open Photos in the foreground, with its window. By default Photos is opened in the background (hidden), so the upgrade does not take over the screen; use this to see, and answer, anything Photos asks."),
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Open nothing; say which libraries would be upgraded. Same as DRY_RUN=true.")] = False,
) -> None:
    """[macOS only] Upgrade Photos libraries by opening each in Photos in turn.

    Photos upgrades a library when it opens it, and a library must be upgraded before it accepts photos from a newer one. The
    reference is the version of --against (APPLE_PHOTOS_DEFAULT_LIBRARY), the library Photos itself keeps current. For each
    library of the list (and, with --outdated, each of PowerPhotos' libraries that is behind), Photos is asked to open it; the
    command waits until the library's database has the reference version, lets Photos finish, quits it, and goes on to the
    next. A library that is already current is left alone. Photos must not be open when the command starts. Photos is opened in
    the background, hidden, so the upgrade does not take over the screen; --visible opens it in the foreground, to see and answer
    anything it asks. The command waits (--timeout) and says where the library is about every 30 seconds. A library that is
    not upgraded in time stops the run (exit 1), and Photos is left open on it (hidden, unless --visible: bring it forward from the
    Dock).
    """
    require_macos()
    if not libraries and not outdated:
        raise typer.BadParameter("name the libraries to upgrade, or give --outdated")
    if not against:
        raise typer.BadParameter("the reference version is needed: --against LIBRARY, or APPLE_PHOTOS_DEFAULT_LIBRARY (the library the others are upgraded to match)")
    known = known_libraries()
    targets = wanted_libraries(libraries or [], known)
    reference_path = [Path(against).expanduser()] if Path(against).expanduser().is_dir() else [need(known, against)]
    reference = pp.model_version(reference_path[0], exact=True)
    if reference is None:
        fail(f"The version of {against} cannot be read, so it cannot be the reference.")
    named = len(targets)
    if outdated:
        typer.echo(f"Reading the Photos version of each of the {len(known)} libraries in PowerPhotos, to find which are behind version {reference} ...", err=True)
        with ThreadPoolExecutor(max_workers=8) as pool:  # a database on a network share is slow to read: overlap them
            versions = dict(zip(known, pool.map(lambda path: pp.model_version(path, exact=False), known.values())))
        have = {path.resolve() for _, path in targets}
        for name, path in known.items():
            if versions[name] is not None and versions[name] < reference and path.resolve() not in have:
                targets.append((name, path))
                have.add(path.resolve())
    if not targets:
        typer.echo(f"Nothing to upgrade: no library is behind version {reference}, that of {against}.")
        return
    dry = is_dry_run(dry_run)
    todo = []
    typer.echo(
        f"Reference version {reference} (that of {against}). Checking {len(targets)} librar{'y' if len(targets) == 1 else 'ies'} against it"
        + (f": {named} named, {len(targets) - named} more behind it" if outdated else "") + " ...", err=True,
    )
    with ThreadPoolExecutor(max_workers=8) as pool:  # exact: the write-ahead log too, which can mean copying the database
        exact = list(pool.map(lambda target: pp.model_version(target[1], exact=True), targets))
    for (label, path), version in zip(targets, exact):
        if version is None:
            typer.echo(f"{label}: its version cannot be read (not a Photos library?), left alone")
        elif version >= reference:
            typer.echo(f"{label}: already current (version {version})")
        else:
            todo.append((label, path, version))
    if dry or not todo:
        for label, _, version in todo:
            typer.echo(f"{label}: would upgrade from version {version} to {reference} [dry run]")
        return
    try:
        with pp.one_at_a_time():
            running = pp.libraries_open_in_photos()
            if running:
                fail(f"Photos is open on {', '.join(str(path) for path in running)}: quit Photos, then run this again.")
            failed = []
            for number, (label, path, version) in enumerate(todo, 1):
                typer.echo(f"{label} ({number} of {len(todo)}): version {version}, upgrading in Photos ...")
                started = time.monotonic()
                reached = upgrade_one(label, path, reference, timeout, hidden=not visible)
                if reached is None:
                    typer.echo(
                        f"{label}: not upgraded within {timeout:g} minutes; Photos is left open on it{'' if visible else ' (hidden: bring it forward from the Dock, or run again with --visible)'} (it may be waiting for you to click to upgrade). "
                        f"Not reached: {', '.join(name for name, _, _ in todo[number:]) or 'nothing else'}."
                    )
                    failed.append(label)
                    break
                typer.echo(f"{label}: upgraded to version {reached} ({duration(time.monotonic() - started)})")
            if failed:
                raise typer.Exit(1)
    except pp.Busy as error:
        fail(str(error))
