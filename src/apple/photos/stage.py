"""Batches of files to import by hand: instead of asking Photos to import them, a folder per batch holds links to the files, so
that the user can drag a batch into Photos (or File > Import) and wait for it to finish before the next."""
import os
import re
from pathlib import Path
from typing import List, Set

from apple.photos.recover_sources import Found


class Stage:
    """The folder the batches are made in (batch-0001, batch-0002, ... in the order they are reached). A folder that an earlier run
    made batches in is gone on from: what its links point at is already staged (is_linked) and the numbering continues. A folder
    that holds anything but batches is refused, so that a wrong path is not filled with them."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.number = 0
        self.last = folder
        self.linked: Set[str] = set()  # what the links of the batches already there point at
        if folder.exists() and not folder.is_dir():
            raise ValueError(f"{folder} is not a folder")
        for entry in sorted(folder.iterdir()) if folder.exists() else []:
            found = re.fullmatch(r"batch-(\d+)", entry.name)
            if not (found and entry.is_dir()):
                raise ValueError(f"{folder} holds {entry.name}, which is not a batch: give a folder that is empty, does not exist yet or has only the batches of an earlier run")
            self.number = max(self.number, int(found.group(1)))
            self.last = entry
            self.linked.update(os.readlink(link) for link in entry.iterdir() if link.is_symlink())

    def is_linked(self, item: Found) -> bool:
        """Whether the photo's file is linked in a batch already (a Live Photo's video goes with its photo)."""
        return str(Path(item.files[0])) in self.linked

    def batch(self, found: List[Found]) -> int:
        """Makes the next batch's folder with a link to each file of found (a Live Photo's video too), and returns how many photos
        it holds. Two files of one name (two cameras count their pictures alike) cannot share a folder: the later photo's files
        get -2 (or -3, ...) after their name, the same for the photo and the video of a Live Photo so that Photos still pairs them."""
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
                (self.last / name).symlink_to(file)
                self.linked.add(str(file))
        return len(found)

    def taken(self, name: str) -> bool:
        """Whether the batch being made has a file of this name (macOS does not tell names apart by case)."""
        lower = name.lower()
        return any(entry.name.lower() == lower for entry in self.last.iterdir())
