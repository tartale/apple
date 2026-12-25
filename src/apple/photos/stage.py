"""Batches of files to import by hand: instead of asking Photos to import them, a folder per batch holds a hard link to each file
(Photos and PowerPhotos refuse a symbolic link as an alias), so that the user can drag a batch into Photos (or File > Import) and
wait for it to finish before the next."""
import csv
import os
import re
from pathlib import Path
from typing import List, Set

from apple.photos.recover_sources import Found

MANIFEST = "staged.csv"  # batch,name,source: where each link in the batches came from


class Stage:
    """The folder the batches are made in (batch-0001, batch-0002, ... in the order they are reached), with a manifest of where
    each link came from. A folder that an earlier run made batches in is gone on from: a file is staged (is_linked) while its link
    is still in a batch folder, so a batch deleted after it was imported, or a link deleted, is not counted, and the numbering
    continues. A folder that holds anything but batches and the manifest is refused, so that a wrong path is not filled with them."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.number = 0
        self.last = folder
        self.linked: Set[str] = set()
        if folder.exists() and not folder.is_dir():
            raise ValueError(f"{folder} is not a folder")
        for entry in sorted(folder.iterdir()) if folder.exists() else []:
            found = re.fullmatch(r"batch-(\d+)", entry.name)
            if entry.name == MANIFEST:
                continue
            if not (found and entry.is_dir()):
                raise ValueError(f"{folder} holds {entry.name}, which is not a batch: give a folder that is empty, does not exist yet or has only the batches of an earlier run")
            self.number = max(self.number, int(found.group(1)))
            self.last = entry
        manifest = folder / MANIFEST
        if manifest.exists():
            with open(manifest, newline="", encoding="utf-8") as handle:
                self.linked = {row["source"] for row in csv.DictReader(handle) if (folder / row["batch"] / row["name"]).exists()}

    def is_linked(self, item: Found) -> bool:
        """Whether the photo's file is staged already (a Live Photo's video goes with its photo)."""
        return str(Path(item.files[0])) in self.linked

    def batch(self, found: List[Found]) -> int:
        """Makes the next batch's folder with a hard link to each file of found (a Live Photo's video too), and returns how many
        photos it holds. Two files of one name (two cameras count their pictures alike) cannot share a folder: the later photo's
        files get -2 (or -3, ...) after their name, the same for the photo and the video of a Live Photo so that Photos still pairs
        them. A link can only be made on the volume the file is on, and on one that has them; otherwise this raises OSError."""
        self.number += 1
        self.last = self.folder / f"batch-{self.number:04d}"
        self.last.mkdir(parents=True)
        for item in found:
            files = [Path(file) for file in item.files]
            suffix = 1
            while True:
                names = [f"{file.stem}-{suffix}{file.suffix}" if suffix > 1 else file.name for file in files]
                if not any(self.taken(name) for name in names):
                    break
                suffix += 1
            for file, name in zip(files, names):
                try:
                    os.link(file, self.last / name)
                except OSError as error:
                    raise OSError(error.errno, f"{error.strerror} ({file}); a hard link can only be made inside the mount the file is on (a share is a mount of its own, even on the same NAS) and on one that supports them, so give a --stage-dir inside that mount") from error
                self.linked.add(str(file))
                self.record(self.last.name, name, str(file))
        return len(found)

    def record(self, batch: str, name: str, source: str) -> None:
        """Adds a link to the manifest, at once, so that a run that is cut off has said what it made."""
        manifest = self.folder / MANIFEST
        fresh = not manifest.exists()
        with open(manifest, "a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if fresh:
                writer.writerow(["batch", "name", "source"])
            writer.writerow([batch, name, source])

    def taken(self, name: str) -> bool:
        """Whether the batch being made has a file of this name (macOS does not tell names apart by case)."""
        lower = name.lower()
        return any(entry.name.lower() == lower for entry in self.last.iterdir())
