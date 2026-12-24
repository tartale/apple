"""Batches of files to import by hand: instead of asking Photos to import them, a folder per batch holds links to the files, so
that the user can drag a batch into Photos (or File > Import) and wait for it to finish before the next."""
from pathlib import Path
from typing import List

from apple.photos.recover_sources import Found


class Stage:
    """The folder the batches are made in (batch-0001, batch-0002, ... in the order they are reached). It must be empty or not
    there yet, so that a batch holds links from one run only."""

    def __init__(self, folder: Path) -> None:
        if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
            raise ValueError(f"{folder} is not empty; give a folder that is empty or does not exist yet")
        self.folder = folder
        self.number = 0
        self.last = folder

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
        return len(found)

    def taken(self, name: str) -> bool:
        """Whether the batch being made has a file of this name (macOS does not tell names apart by case)."""
        lower = name.lower()
        return any(entry.name.lower() == lower for entry in self.last.iterdir())
