"""`./apple photos stage`: batches of files to import into Photos by hand. A folder per batch holds a hard link to each file (Photos and
PowerPhotos refuse a symbolic link as an alias), so that the user can drag a batch into Photos (or File > Import) and wait for it to
finish before the next. With --split the batches are made for the libraries `split` would file the photos into, each its own folder.
"""
import csv
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Dict, List, NamedTuple, Optional, Tuple

import typer

from apple.photos import folder_photos, split_plan
from apple.photos import powerphotos as pp
from apple.photos.common import is_dry_run
from apple.photos.library_commands import (
    DateFormat, DiffFormat, DiffModeOption, ExplainOption, IgnoreTrashOption, Media, NameOption, adjacent_libraries, count, fail,
    find_library, group_members, ids_for, known_libraries, looks_like_a_path, need, parse_mode, plan_write, selected_of, within,
)
from apple.photos.prefer import Prefer
from apple.photos.recover import BATCH_SIZE, batches_of, expand_sources, found_row, parse_batch_size, present, print_recover
from apple.photos.recover_sources import IGNORED_FOLDERS, PACKAGES, Found, has_database

MANIFEST = "staged.csv"  # batch,name,source: where each link in the batches came from
STILLS = (".heic", ".jpg", ".jpeg")  # the photo of a Live Photo, the likelier first
CLIPS = (".mov", ".mp4")  # its video


class Stage:
    """The folder the batches are made in, with a manifest of where each link came from: batch-0001, batch-0002, ... in the order
    they are made, or with split the same below a folder for each library. A folder that an earlier run made batches in is gone on
    from: a file is staged (is_linked) while its link is still in a batch, so a batch deleted after it was imported, or a link
    deleted, is not counted, and the numbering continues. A folder that holds anything else is refused, so that a wrong path is not
    filled with batches (what Finder and a NAS keep for themselves aside)."""

    def __init__(self, folder: Path, split: bool = False) -> None:
        self.folder = folder
        self.numbers: Dict[str, int] = {}  # library ("" without split) -> the number of its last batch
        self.linked: Dict[str, str] = {}  # source -> the library its link was made for
        if folder.exists() and not folder.is_dir():
            raise ValueError(f"{folder} is not a folder")
        for entry in self.entries(folder) if folder.exists() else []:
            if entry.name == MANIFEST:
                continue
            if split and entry.is_dir() and not self.number_of(entry):
                self.numbers[entry.name] = self.last_batch(entry)
            elif not split and self.number_of(entry):
                self.numbers[""] = max(self.numbers.get("", 0), self.number_of(entry))
            else:
                raise ValueError(self.refusal(entry, "a library's folder of batches (was it staged without --split?)" if split else "a batch (was it staged with --split?)"))
        manifest = folder / MANIFEST
        if manifest.exists():
            with open(manifest, newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    if (folder / row["batch"] / row["name"]).exists():
                        self.linked[row["source"]] = row["batch"].rpartition("/")[0]

    @staticmethod
    def entries(folder: Path) -> List[Path]:
        return sorted(entry for entry in folder.iterdir() if not entry.name.startswith(".") and entry.name not in IGNORED_FOLDERS)

    @staticmethod
    def number_of(entry: Path) -> int:
        """The number of a batch's folder, or 0 for anything else."""
        found = re.fullmatch(r"batch-(\d+)", entry.name)
        return int(found.group(1)) if found and entry.is_dir() else 0

    def last_batch(self, library: Path) -> int:
        """The number of the last batch in a library's folder, which must hold nothing but batches."""
        numbers = [0]
        for entry in self.entries(library):
            if not self.number_of(entry):
                raise ValueError(self.refusal(entry, "a batch"))
            numbers.append(self.number_of(entry))
        return max(numbers)

    def refusal(self, entry: Path, expected: str) -> str:
        return f"{self.folder} holds {entry.relative_to(self.folder)}, which is not {expected}: give a folder that is empty, does not exist yet or has only the batches of an earlier run"

    def is_linked(self, item: Found) -> bool:
        """Whether every file of the photo (a Live Photo has two) is staged already."""
        return all(str(Path(file)) in self.linked for file in item.files)

    def batch(self, found: List[Found], library: str = "") -> Path:
        """Makes the next batch's folder (for the library, with split) with a hard link to each file of found, and returns it. Two
        files of one name (two cameras count their pictures alike) cannot share a folder: the later photo's files get -2 (or -3, ...)
        after their name, the same for the photo and the video of a Live Photo so that Photos still pairs them. A link can only be
        made inside the mount the file is on, and on one that has them; otherwise this raises OSError."""
        self.numbers[library] = self.numbers.get(library, 0) + 1
        made = self.folder / library / f"batch-{self.numbers[library]:04d}"
        made.mkdir(parents=True)
        taken = set()  # in lower case: macOS does not tell names apart by case
        manifest = self.folder / MANIFEST
        fresh = not manifest.exists()
        with open(manifest, "a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if fresh:
                writer.writerow(["batch", "name", "source"])
            for item in found:
                files = [Path(file) for file in item.files]
                suffix, names = 1, [file.name for file in files]
                while any(name.lower() in taken for name in names):
                    suffix += 1
                    names = [f"{file.stem}-{suffix}{file.suffix}" for file in files]
                taken.update(name.lower() for name in names)
                for file, name in zip(files, names):
                    try:
                        os.link(file, made / name)
                    except OSError as error:
                        raise OSError(error.errno, f"{error.strerror} ({file}); a hard link can only be made inside the mount the file is on (a share is a mount of its own, even on the same NAS) and on one that supports them, so give a --stage-dir inside that mount") from error
                    writer.writerow([made.relative_to(self.folder).as_posix(), name, str(file)])
                    handle.flush()  # at once, so that a run that is cut off has said what it made
                    self.linked[str(file)] = library
        return made


class Target(NamedTuple):
    """What is staged together: the files for one library. name is its folder ("" without split), label how it is said, wanted
    the photos of the source to stage for it, and there how many more it has already or are the same photo as another."""
    name: str
    label: str
    wanted: Counter
    there: int


def batches(number: int) -> str:
    return f"{number} batch" + ("" if number == 1 else "es")


def live_photo_videos(files: dict) -> Dict[str, str]:
    """The photo's file -> the video's, for each Live Photo among the files of a folder ({photo: [path]}): a photo and a video in the
    same folder with the same name but for the ending. They are one photo, which Photos makes of them when they are imported together."""
    beside: Dict[tuple, Dict[str, str]] = {}
    for path in (path for paths in files.values() for path in paths):
        folder, name = os.path.split(path)
        stem, ending = os.path.splitext(name)
        if ending.lower() in STILLS + CLIPS:
            beside.setdefault((folder, stem.lower()), {})[ending.lower()] = path
    found = {}
    for endings in beside.values():
        still = next((endings[ending] for ending in STILLS if ending in endings), None)
        clip = next((endings[ending] for ending in CLIPS if ending in endings), None)
        if still and clip:
            found[still] = clip
    return found


def without_videos(photos: pp.Photos, clips: Dict[str, str]) -> pp.Photos:
    """The photos of a folder without the videos of its Live Photos, and with the file that has one first among a photo's copies."""
    halves = set(clips.values())
    files = {key: sorted((path for path in paths if path not in halves), key=lambda path: path not in clips) for key, paths in photos.files.items()}
    files = {key: paths for key, paths in files.items() if paths}
    return photos._replace(files=files, visible=Counter({key: len(paths) for key, paths in files.items()}))


def split_libraries(destination: str) -> Dict[str, Path]:
    """The libraries a split goes into, by name: those of a PowerPhotos library group, or the .photoslibrary folders in a folder, which
    needs no PowerPhotos and so works on a NAS."""
    folder = Path(destination).expanduser()
    if folder.is_dir():
        if folder.name.endswith(PACKAGES) or has_database(folder):
            raise typer.BadParameter(f"{destination} is one library: with --split, give the folder or the PowerPhotos library group that holds the libraries (photos-2018, videos-2018, ...)")
        return {entry.stem: entry for entry in sorted(folder.glob("*.photoslibrary"))}
    if looks_like_a_path(destination):
        fail(f"{destination} does not exist.")
    members = group_members(destination)
    if members is None:
        fail(f"No library group named {destination} in PowerPhotos (`./apple photos libraries` shows the groups). With --split, give the group or the folder that holds the libraries.")
    libraries = known_libraries()
    return {member.split("/", 1)[1]: need(libraries, member) for member in members}


def parse_years(text: Optional[str]) -> Tuple[Optional[datetime], Optional[datetime]]:
    """The first and the last day of a year (`2018`) or a range of years (`2018-2020`)."""
    if text is None:
        return None, None
    found = re.fullmatch(r"(\d{4})(?:-(\d{4}))?", text.strip())
    if not found or int(found.group(1)) < 1:
        raise typer.BadParameter("--years must be a year or a range such as 2018-2020")
    first, last = int(found.group(1)), int(found.group(2) or found.group(1))
    if last < first:
        raise typer.BadParameter("--years ends before it starts")
    return datetime(first, 1, 1), datetime(last, 12, 31)


def stage_command(
    sources: Annotated[
        List[str],
        typer.Argument(
            metavar="SOURCE",
            help="One or more folders of photo and video files, or quoted patterns for folders, as `import` takes them, read together "
            "as one source with everything below them. A file is its modification time as its capture time in UTC (its own metadata's with "
            "--diff-mode date-source=exif), its size and its name.",
        ),
    ],
    destination: Annotated[
        str,
        typer.Argument(
            help="The library the files are for: a name from `./apple photos libraries`, or the path of a .photoslibrary (which needs no "
            "PowerPhotos, so it works on a NAS). With --split, what holds the libraries: a PowerPhotos library group, or a folder of "
            ".photoslibrary folders. It is only read, for which files it lacks.",
        ),
    ],
    stage_dir: Annotated[
        Path,
        typer.Option(
            "--stage-dir",
            help="Where to make the batches. It must be inside the mount the files are on (a share is a mount of its own, even on the "
            "same NAS), and one that supports hard links. A folder that holds the batches of an earlier run is gone on from: files "
            "already linked are left out.",
        ),
    ],
    split: Annotated[
        bool,
        typer.Option("--split", help="Make the batches for the libraries `split` files photos into, photos-YEAR and videos-YEAR, each in a folder of that name."),
    ] = False,
    media: Annotated[Media, typer.Option(help="Photos, videos or both. The video of a Live Photo goes with its photo.")] = Media.all,
    years: Annotated[Optional[str], typer.Option(help="Only one year or a range, such as 2018 or 2018-2020 (every year there is, without it).")] = None,
    max_size: Annotated[
        Optional[str],
        typer.Option(
            help="With --split, a cap on the size of each library, such as 200GB, as `split` has it: a year of the source over the cap "
            "goes into NAME-1, NAME-2 ... each a run of whole days."
        ),
    ] = None,
    batch_size: Annotated[
        str,
        typer.Option(help="How much goes into a batch: a number of photos (a Live Photo's two files are one) or a size (20GB, decimal units, a Live Photo's video not counted). A photo bigger than the size is a batch of its own. 0 is one batch for everything."),
    ] = BATCH_SIZE,
    all_files: Annotated[
        bool, typer.Option("--all", help="Stage every file, without reading what the libraries have. Not with --explain or --ignore-trash.")
    ] = False,
    diff_mode: DiffModeOption = "",
    explain: ExplainOption = False,
    ignore_trash: IgnoreTrashOption = False,
    refresh: Annotated[bool, typer.Option("--refresh", help="Read the folders again instead of reusing what an earlier run saved, and save the result.")] = False,
    name: NameOption = None,
    since: Annotated[Optional[datetime], typer.Option(help="Only photos from this date on (YYYY-MM-DD).", formats=DateFormat)] = None,
    until: Annotated[Optional[datetime], typer.Option(help="Only photos up to and including this date (YYYY-MM-DD).", formats=DateFormat)] = None,
    format: Annotated[DiffFormat, typer.Option(help="text: a line for each library and batch. csv and json: also one record per photo, whose library is the one it is staged for.")] = DiffFormat.text,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Make nothing; report what would be staged. Same as DRY_RUN=true.")] = False,
) -> None:
    """Make folders of files to import into Photos by hand, a batch at a time.

    Of the photo and video files of the folders, those the DESTINATION lacks (judged from its database as `import` and `copy`
    do, see --diff-mode) are hard-linked into STAGE_DIR/batch-0001, batch-0002, ... of --batch-size each: drag one into
    Photos, wait until it is imported, and delete the folder (the files stay where they are). Photos is not used,
    so this runs on a NAS too. Running the same command again goes on from what is there: files still linked in a batch, and
    files the library has by then, are left out.

    With --split the batches are made for the libraries `split` files photos into: STAGE_DIR/photos-2018/batch-0001 is for the
    library photos-2018 of the DESTINATION. A library that is not there yet lacks everything. Years are those of the dates in UTC;
    a photo within a day of a library's ends is also looked for in the one next to it.
    """
    if since and until and until < since:
        raise typer.BadParameter("--until is before --since")
    if max_size is not None and not split:
        raise typer.BadParameter("--max-size is the cap of the libraries of a --split")
    if all_files and (explain or ignore_trash):
        raise typer.BadParameter("--explain and --ignore-trash are about the files the destination lacks, which --all does not work out")
    try:
        max_bytes = split_plan.parse_size(max_size) if max_size is not None else None
        stage = Stage(stage_dir.expanduser(), split)
    except ValueError as error:
        raise typer.BadParameter(str(error))
    first, last = parse_years(years)
    since, until = max(filter(None, (since, first)), default=None), min(filter(None, (until, last)), default=None)
    limit = parse_batch_size(batch_size)
    match = parse_mode(diff_mode)
    dry = is_dry_run(dry_run)
    folders, listed = expand_sources(sources)
    if folders is None:
        raise typer.BadParameter(f"{listed} is a list: stage takes folders (a list can be imported with `./apple photos import`)")
    own = stage.folder.resolve()
    folders = [folder for folder in folders if own != folder.resolve() and own not in folder.resolve().parents]  # a pattern can match it
    if not folders:
        raise typer.BadParameter(f"{stage.folder} is where the batches are made, so it cannot be the source")
    if all_files:
        libraries: Dict[str, Path] = {}
    else:
        libraries = split_libraries(destination) if split else {"": find_library(destination)}

    read = [
        folder_photos.folder_photos(folder, refresh=refresh, exif=match.date_source == "exif", dimensions=match.dimensions == "exact", exclude=stage.folder)
        for folder in folders
    ]
    source = read[0] if len(read) == 1 else pp.merge_photos(read)
    clips = live_photo_videos(source.files)
    source = without_videos(source, clips)
    if clips:
        typer.echo(f"{count(len(clips), 'Live Photo')}: the video goes with its photo", err=True)
    chosen = pp.of_media(within(source.visible, since, until, name), media.value)
    same_as = str(folders[0]) if len(folders) == 1 else f"the {len(folders)} folders"
    held: Dict[str, pp.Photos] = {}

    def library(named: str) -> Optional[pp.Photos]:
        """What a library holds, read once; None for one that is not there."""
        if named not in held and named in libraries:
            try:
                held[named] = pp.library_photos(libraries[named])
            except pp.PowerPhotosError as error:
                fail(str(error))
        return held.get(named)

    def lacking(photos: Counter, against: List[Optional[pp.Photos]], kind: Media, label: str) -> Counter:
        """The photos (of the source) that none of the libraries has, one for each."""
        there = [one for one in against if one is not None]
        if not photos:
            return Counter()
        other = None if not there else there[0] if len(there) == 1 else pp.merge_photos(there)
        data = [source, other] if other else [source]
        selected = [photos, *(selected_of([source, other], None, None, kind)[1:] if other else [])]
        ids = ids_for(match, data, selected, refresh)
        return plan_write([source, other], selected, ids, None, None, kind, match, ignore_trash, explain, label, Prefer.none, same_as_another=same_as)[0]

    def split_targets() -> List[Target]:
        """The libraries the chosen photos are for. How a year divides is worked out from all of the source, as `split` does it, so that
        it does not depend on what is asked for this time."""
        plans: Dict[tuple, list] = {}

        def plan(kind: str, year: int) -> list:
            if (kind, year) not in plans:
                plans[(kind, year)] = split_plan.plan_year(source.visible, year, kind, f"{kind}-{year}", max_bytes)
            return plans[(kind, year)]

        found, day = [], timedelta(days=1)
        for kind in ("photos", "videos"):
            of_kind = pp.of_media(chosen, kind)
            for year in sorted({int(key[0][:4]) for key in of_kind}):
                for part in plan(kind, year):
                    own = Counter({key: number for key, number in of_kind.items() if part.start.isoformat() <= key[0][:10] < part.end.isoformat()})
                    if not own:
                        continue
                    beside = [library(other) for other in adjacent_libraries(plan, kind, year, part, own)]
                    inner = Counter({key: number for key, number in own.items() if (part.start + day).isoformat() <= key[0][:10] < (part.end - day).isoformat()}) if any(beside) else own
                    wanted = lacking(inner, [library(part.name)], Media(kind), part.name) + lacking(own - inner, [library(part.name), *beside], Media(kind), part.name)
                    label = part.name + (f" ({part.start.isoformat()} to {(part.end - day).isoformat()})" if len(plan(kind, year)) > 1 else "")
                    if not all_files and part.name not in libraries:
                        label += " (no such library yet)"
                    found.append(Target(part.name, label, wanted, len(own) - len(wanted)))
        return found

    if split:
        targets = split_targets()
    else:
        wanted = lacking(chosen, [library("")], media, destination)
        targets = [Target("", destination, wanted, len(chosen) - len(wanted))]

    rows, total, made, linked, errors, elsewhere = [], 0, 0, 0, 0, 0
    try:
        for target in targets:
            items = []
            for key in sorted(target.wanted, key=lambda photo: (photo[0], photo[2], photo[1])):
                path = source.files[key][0]
                item = Found("folder", [path, *([clips[path]] if path in clips else [])], int(key[1]), next((str(folder) for folder in folders if path.startswith(str(folder).rstrip("/") + "/")), str(folders[0])), target.name)
                items.append(item)
                rows.append(found_row(key, {"hidden": False, "shared": False}, item))
            new = [item for item in items if not stage.is_linked(item)]
            elsewhere += sum(1 for item in items if stage.is_linked(item) and stage.linked[str(Path(item.files[0]))] != target.name)
            runs = batches_of(new, limit)
            total += len(new)
            typer.echo(
                f"{target.label}: {'would link ' if dry else ''}{count(len(new), 'photo')}{'' if dry else ' to link'} in {batches(len(runs))}"
                + (f", {len(items) - len(new)} already linked" if len(items) > len(new) else "") + (f", {target.there} left out (there already, or the same photo as another file)" if target.there else ""), err=True)
            for run in runs if not dry else []:
                run, gone, unreadable = present(run)
                errors += len(gone) + len(unreadable)
                if gone or unreadable:
                    typer.echo(f"{count(len(gone) + len(unreadable), 'file')} not there to link:\n" + "\n".join(f"  {path}" for path in [item.files[0] for item in gone] + unreadable), err=True)
                if run:
                    folder = stage.batch(run, target.name)
                    made += 1
                    linked += len(run)
                    typer.echo(f"  {folder.relative_to(stage.folder)}: {count(len(run), 'photo')}", err=True)
    except OSError as error:
        errors += 1
        typer.echo(f"Linking failed: {error}", err=True)
    if elsewhere:
        typer.echo(f"{count(elsewhere, 'photo')} linked by an earlier run for another library than now (the --max-size or the source was different): delete those batches to have them staged again", err=True)
    if format != DiffFormat.text:
        print_recover(rows, format)
    typer.echo(f"Linked {linked} of {total} photos, in {batches(made)}, in {stage.folder}; {count(errors, 'error')}" + (" [dry run]" if dry else ""), err=True)
    if errors:
        raise typer.Exit(1)
