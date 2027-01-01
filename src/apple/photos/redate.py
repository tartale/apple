"""`./apple photos redate`: sets the date of a set of a library's photos, as Photos' Image > Adjust Date and Time does, for photos whose
camera had its clock wrong (a camera whose clock was reset dates everything 2003-01-01).

The photos are chosen by their file names and their dates as they are. The new date of each is the modification time of its file in a
backup (--from-files: the file of the same name, the fingerprint an iCloud backup adds to a name aside, and of the same size; one whose
time is within a day of the photo's date as it is, a copy that took the same wrong date, is passed over), or
a date given for the earliest of them, the others moved by as much, keeping their order and spacing (--to), or each moved by a given
amount (--by 1y). A dry run lists them, by
file name, with their dates as they are and as they would be, and reads the database only, so it runs anywhere the library can be read;
a real one (macOS only) opens the library in Photos, has Photos set each date, and checks them in the database. Then `split --fix`
moves photos whose year changed into the library of their year.
"""
import calendar
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Callable, Dict, List, NamedTuple, Optional, Tuple

import typer

from apple.photos import matching
from apple.photos import powerphotos as pp
from apple.photos.common import is_dry_run
from apple.photos.library_commands import DateFormat, NameOption, count, fail, within
from apple.platform import require_macos

DAY = 86400
BATCH = 20  # dates given to Photos at a time, so that a long run says how far it got
SAME = 1  # seconds: how far a date may be from the one asked for and count as set (the database keeps fractions)


class Change(NamedTuple):
    """A photo to redate: its library (label and path), Photos identifier, file name, size, date as it is (unix seconds, UTC), new date,
    and where that came from."""
    library: str
    path: Path
    uuid: str
    name: str
    size: str
    was: float
    now: Optional[float]
    why: str


def seconds(text: str) -> float:
    """Unix seconds of a database date (`YYYY-MM-DD HH:MM:SS`, UTC)."""
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


def shown(moment: float) -> str:
    """A date as Photos shows it: in this computer's time zone."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(moment))


def bare(name: str) -> str:
    """A file name in lower case without the fingerprint an iCloud backup adds to a name it had to change."""
    stem, ending = os.path.splitext(name.lower())
    return (stem[:-29] if matching.fingerprint_in(name) else stem) + ending


def file_times(folders: List[Path]) -> Dict[Tuple[str, str], List[float]]:
    """(bare name, size) -> the modification times of the files of that name and size below the folders."""
    found: Dict[Tuple[str, str], List[float]] = {}
    for folder in folders:
        for directory, subdirectories, names in os.walk(folder):
            subdirectories[:] = [name for name in subdirectories if name != "@eaDir" and not name.endswith(".photoslibrary")]
            for name in names:
                if pp.media_of(name):
                    status = os.stat(os.path.join(directory, name))
                    found.setdefault((bare(name), str(status.st_size)), []).append(status.st_mtime)
    return found


def parse_to(text: str) -> float:
    """Unix seconds of a date and time given in this computer's time zone (`YYYY-MM-DD`, `YYYY-MM-DD HH:MM` or `YYYY-MM-DD HH:MM:SS`)."""
    for form in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(text.strip(), form))
        except ValueError:
            continue
    raise typer.BadParameter(f"{text!r} is not a date such as 2006-10-14 or 2006-10-14 09:30")


SHIFT = re.compile(r"([+-]?)(\d+)(y|min|mo|m|d|h|s)")
UNITS = {"d": 86400, "h": 3600, "min": 60, "s": 1}


def parse_by(text: str) -> Callable[[float], float]:
    """What --by does to a date (unix seconds): `1y`, `-1y`, `2m` (months; `2mo` too), `3d`, `-5h`, `30min`, `10s`, or several together,
    `3y7m20d` (a sign holds
    for the parts after it). Years and months move the date on the calendar, the time of day kept (a day a month does not have is its
    last); the rest by that much time."""
    text = text.strip().replace(" ", "")
    parts = SHIFT.findall(text)
    if not parts or "".join(sign + number + unit for sign, number, unit in parts) != text:
        raise typer.BadParameter(f"{text!r} is not a shift such as 1y, -1y, 2m (months), 3d, -5h, 30min or 3y7m20d")
    months = rest = 0
    direction = 1
    for sign, number, unit in parts:  # a sign holds until the next one: -5h30min is five and a half hours back
        direction = -1 if sign == "-" else 1 if sign == "+" else direction
        if unit in ("y", "mo", "m"):
            months += direction * int(number) * (12 if unit == "y" else 1)
        else:
            rest += direction * int(number) * UNITS[unit]

    def shifted(moment: float) -> float:
        local = time.localtime(moment)
        total = local.tm_year * 12 + local.tm_mon - 1 + months
        year, month = divmod(total, 12)
        day = min(local.tm_mday, calendar.monthrange(year, month + 1)[1])
        return time.mktime((year, month + 1, day, local.tm_hour, local.tm_min, local.tm_sec, 0, 0, -1)) + rest

    return shifted


def planned(libraries: List[Tuple[str, Path]], names: Optional[List[str]], since: Optional[datetime], until: Optional[datetime],
            folders: Optional[List[Path]], to: Optional[float], by: Optional[Callable[[float], float]] = None) -> List[Change]:
    """The photos chosen in the libraries and their new dates (now None when no date for one can be told: no file, or files of different
    times). With --to, the earliest of all of them gets the date."""
    items = []
    for number, (label, path) in enumerate(libraries, 1):
        if len(libraries) > 1:
            typer.echo(f"Reading {label} ({number} of {len(libraries)})", err=True)
        try:
            photos = pp.library_photos(path)
        except pp.PowerPhotosError as error:
            fail(str(error))
        chosen = within(photos.visible + photos.hidden, since, until, names)
        items += [(label, path, key, uuid) for key in chosen for uuid in photos.uuids.get(key, [])]
    if not items:
        return []
    times = file_times(folders) if folders is not None else {}
    first = min(seconds(key[0]) for _, _, key, _ in items)
    changes = []
    for label, path, (when, size, name), uuid in items:
        was = seconds(when)
        if folders is not None:
            # a file that has the date the photo has now (a copy that took the camera's wrong date) tells nothing
            found = sorted({int(moment) for moment in times.get((bare(name), size), []) if abs(moment - was) > DAY})
            new, why = (float(found[0]), "its file") if len(found) == 1 else (None, "no file of its name and size" if not found else f"{len(found)} files of different times")
        elif by is not None:
            new, why = by(was), "shifted"
        else:
            new, why = was - first + to, "moved"
        changes.append(Change(label, path, uuid, name, size, was, new, why))
    return sorted(changes, key=lambda change: (change.name.lower(), change.library, change.was))


def set_dates(changes: List[Change], label: str) -> Tuple[int, List[str]]:
    """Has Photos (with the library open) set each date, BATCH at a time, saying how far it got; returns how many it set and the
    identifiers it did not find."""
    pp.SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    done, missing = 0, []
    with tempfile.TemporaryDirectory(dir=pp.SCRATCH_ROOT) as scratch:
        listing = Path(scratch) / "dates.txt"
        for start in range(0, len(changes), BATCH):
            batch = changes[start:start + BATCH]
            listing.write_text("".join(
                "\t".join([change.uuid] + [str(part) for part in time.localtime(change.now)[:6]]) + "\n" for change in batch), encoding="utf-8")
            output = pp.run_applescript("redate-photos.applescript", str(listing))
            missing += [line.split("\t", 1)[1] for line in output.splitlines() if line.startswith("missing\t")]
            done += int(output.rsplit(" ", 1)[-1])
            typer.echo(f"{label}: {start + len(batch)} of {len(changes)} dates given to Photos", err=True)
    return done, missing


def redate_command(
    library: Annotated[
        List[str],
        typer.Argument(metavar="LIBRARY", help="Where the photos are: a library group in PowerPhotos (all its libraries), a folder that holds libraries, the path of a library, or a library's name from `./apple photos libraries`. Several may be given."),
    ],
    name: NameOption = None,
    since: Annotated[Optional[datetime], typer.Option(help="Only photos dated from this day on, as they are now (YYYY-MM-DD).", formats=DateFormat)] = None,
    until: Annotated[Optional[datetime], typer.Option(help="Only photos dated up to and including this day, as they are now (YYYY-MM-DD).", formats=DateFormat)] = None,
    from_files: Annotated[
        Optional[List[Path]],
        typer.Option("--from-files", help="Give each photo the modification time of its file below this folder (repeat for several): the file of the same name (an iCloud backup's fingerprint aside) and size. A photo with none, or with several of different times, is left as it is."),
    ] = None,
    to: Annotated[
        Optional[str],
        typer.Option("--to", help="Give the earliest of the photos this date (YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS], in this computer's time zone) and move the others by as much, keeping their order and spacing."),
    ] = None,
    by: Annotated[
        Optional[str],
        typer.Option("--by", help="Move each photo by this much: 1y, -1y, 2m (months), 3d, -5h, 30min, 10s, or several together (3y7m20d; a sign holds for the parts after it). Years and months move the date on the calendar, keeping the time of day."),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Change nothing; list the photos, by file name, with their dates as they are and as they would be. Same as DRY_RUN=true.")] = False,
) -> None:
    """[macOS only, but --dry-run] Set the date of a set of a library's photos, as Photos' Adjust Date and Time does: for photos from a camera
    whose clock was wrong. Choose them with --name (and --since and --until, on their dates as they are), and give the new dates with
    --from-files (each photo its backup file's modification time), --to (the earliest this date, the others moved by as much) or --by
    (each moved by that much, such as 1y). Then
    `split --fix` moves photos whose year changed into the library of their year."""
    if sum(option is not None for option in (from_files, to, by)) != 1:
        raise typer.BadParameter("give one of --from-files, --to and --by")
    if not name and not since and not until:
        raise typer.BadParameter("choose the photos with --name, --since or --until: every photo of a library is hardly what is meant")
    dry = is_dry_run(dry_run)
    if not dry:
        require_macos()
    from apple.photos.trash import libraries_of
    libraries = libraries_of(library)
    changes = planned(libraries, name, since, until, [folder.expanduser() for folder in from_files] if from_files is not None else None, parse_to(to) if to else None, parse_by(by) if by else None)
    if not changes:
        typer.echo("No photo is chosen by --name, --since and --until.", err=True)
        raise typer.Exit(1)
    many = len({change.library for change in changes}) > 1
    width = max(len(change.name) for change in changes)
    place = max(len(change.library) for change in changes)
    for change in changes:
        new = shown(change.now) if change.now is not None else f"left as it is ({change.why})"
        typer.echo(f"{change.name.ljust(width)}  " + (f"{change.library.ljust(place)}  " if many else "") + f"{shown(change.was)}  ->  {new}")
    todo = [change for change in changes if change.now is not None and abs(change.now - change.was) >= SAME]
    left = [change for change in changes if change.now is None]
    years = sorted({time.localtime(change.now).tm_year for change in todo})
    typer.echo(f"{count(len(todo), 'photo')} to redate" + (f" (into {', '.join(map(str, years))})" if years else "") + f", {len(changes) - len(todo) - len(left)} right already"
               + (f", {len(left)} left as they are" if left else "") + (" [dry run]" if dry else ""), err=True)
    if dry or not todo:
        return
    from apple.photos import recover
    failed = False
    for label, path in libraries:
        mine = [change for change in todo if change.path == path]
        if not mine:
            continue
        try:
            with pp.one_at_a_time():
                session = recover.PhotosSession(path)
                try:
                    session.ensure()
                    typer.echo(f"{label}: opened in Photos; setting {count(len(mine), 'date')}", err=True)
                    done, missing = set_dates(mine, label)
                finally:
                    session.close()
        except pp.Busy as error:
            fail(str(error))
        except pp.PowerPhotosError as error:
            fail(f"{label}: Photos did not set the dates: {error}")
        recover.wait_until_settled(path, 5, lambda text: typer.echo(text, err=True))
        wanted = {change.uuid: change.now for change in mine if change.uuid not in missing}
        rows = pp.read_database(path, lambda db: db.execute(
            f"select ZUUID, ZDATECREATED from ZASSET where ZUUID in ({','.join('?' * len(wanted))})", list(wanted)).fetchall()) if wanted else []
        wrong = [uuid for uuid, created in rows if created is None or abs(created + 978307200 - wanted[uuid]) >= SAME]
        for uuid in missing:
            typer.echo(f"  {label}: Photos has no photo {uuid} (or would not set its date)", err=True)
        typer.echo(f"{label}: Photos set {done} of {len(mine)} dates; {len(rows) - len(wrong)} are so in the library's database"
                   + (f", {len(wrong)} are not (yet)" if wrong else ""), err=True)
        failed = failed or bool(missing or wrong)
    if failed:
        raise typer.Exit(1)
    if years:
        typer.echo("Photos now dated outside the year of their library go into the library of their year with `./apple photos split - GROUP --fix --media photos --years YEAR`.", err=True)
