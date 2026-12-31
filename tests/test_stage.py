"""`stage`: folders of hard links to import into Photos by hand, with --split one for each library of a split."""
import csv
import errno
import io
import os

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import powerphotos as pp
from apple.photos import recover_cache as cache_module
from apple.photos.recover_sources import Found
from apple.photos.stage import Stage
from apple import platform as apple_platform
from test_groups import grouped
from test_powerphotos import add_photos, mac, make_library, no_waiting, scratch_root  # noqa: F401
from test_recover import make_file, many_files

runner = CliRunner()
NOON = "2018-06-01 12:00:00"


@pytest.fixture(autouse=True)
def private_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(cache_module.FILE_VARIABLE, str(tmp_path / "cache" / "cache.sqlite"))
    for name in ("APPLE_PHOTOS_DIFF_MODE", "DRY_RUN"):
        monkeypatch.delenv(name, raising=False)


def stage(*args):
    return runner.invoke(app, ["photos", "stage", *map(str, args)])


def said(result):
    return " ".join(result.output.replace("│", " ").split())


def tree(folder):
    """{batch: [names]} of what was staged."""
    return {str(batch.relative_to(folder)): sorted(link.name for link in batch.iterdir()) for batch in sorted(folder.rglob("batch-*"))}


@pytest.fixture
def nas(tmp_path, monkeypatch):
    """A folder of split libraries by path, on a machine with no PowerPhotos and no Photos."""
    monkeypatch.setattr(apple_platform, "is_macos", lambda: False)
    monkeypatch.setattr(pp, "run_applescript", lambda *args: pytest.fail("no AppleScript on a NAS"))
    holder = tmp_path / "libraries"
    holder.mkdir()

    def library(name, photos=()):
        made = make_library(holder, name, 19607)
        add_photos(made, list(photos))
        return made

    library.holder = holder
    return library


def test_each_batch_is_a_folder_of_hard_links(mac, tmp_path):
    add_photos(mac.libraries["Source"], [])
    folder, out = many_files(tmp_path, 5), tmp_path / "out"
    result = stage(folder, "Source", "--batch-size", "2", "--stage-dir", out)
    assert result.exit_code == 0 and "Linked 5 of 5 photos, in 3 batches" in result.output
    assert tree(out) == {"batch-0001": ["IMG_0000.heic", "IMG_0001.heic"], "batch-0002": ["IMG_0002.heic", "IMG_0003.heic"], "batch-0003": ["IMG_0004.heic"]}
    link = out / "batch-0001" / "IMG_0000.heic"
    assert not link.is_symlink() and os.stat(link).st_ino == os.stat(folder / "IMG_0000.heic").st_ino  # Photos refuses an alias
    assert mac.calls("import-photos.applescript") == []


def test_only_what_the_library_lacks_is_staged_unless_all_is_asked_for(nas, tmp_path):
    held = nas("one", [(NOON, 100, "a.heic")])
    make_file(tmp_path / "in" / "a.heic", NOON)
    make_file(tmp_path / "in" / "b.heic", NOON)
    assert stage(tmp_path / "in", held, "--stage-dir", tmp_path / "out").exit_code == 0
    assert tree(tmp_path / "out") == {"batch-0001": ["b.heic"]}
    assert stage(tmp_path / "in", held, "--all", "--stage-dir", tmp_path / "every").exit_code == 0
    assert tree(tmp_path / "every") == {"batch-0001": ["a.heic", "b.heic"]}


def test_split_makes_the_batches_of_each_library_in_its_own_folder(nas, tmp_path):
    nas("photos-2018", [(NOON, 100, "have.heic")])
    nas("videos-2018", [])
    for name, when in (("have.heic", NOON), ("a.heic", NOON), ("b.heic", NOON), ("c.mov", NOON), ("d.heic", "2019-06-01 12:00:00")):
        make_file(tmp_path / "in" / name, when)
    result = stage(tmp_path / "in", nas.holder, "--split", "--batch-size", "1", "--stage-dir", tmp_path / "out")
    assert result.exit_code == 0, result.output
    assert tree(tmp_path / "out") == {
        "photos-2018/batch-0001": ["a.heic"], "photos-2018/batch-0002": ["b.heic"], "photos-2019/batch-0001": ["d.heic"], "videos-2018/batch-0001": ["c.mov"],
    }
    assert "photos-2019 (no such library yet)" in result.output and "photos-2018 (no" not in result.output


def test_split_takes_a_powerphotos_group(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["photos-2018"], [(NOON, 100, "have.heic")])
    grouped(mac, monkeypatch, **{"photos-2018": "Years"})
    make_file(tmp_path / "in" / "have.heic", NOON)
    make_file(tmp_path / "in" / "new.heic", NOON)
    assert stage(tmp_path / "in", "Years", "--split", "--stage-dir", tmp_path / "out").exit_code == 0
    assert tree(tmp_path / "out") == {"photos-2018/batch-0001": ["new.heic"]}
    unknown = stage(tmp_path / "in", "Nope", "--split", "--stage-dir", tmp_path / "other")
    assert unknown.exit_code == 1 and "No library group named Nope" in unknown.output


def test_the_video_of_a_live_photo_goes_with_its_photo_and_is_not_a_video_of_its_own(nas, tmp_path):
    nas("photos-2018", [(NOON, 100, "IMG_2.HEIC")])
    for name in ("x/IMG_1.HEIC", "x/IMG_1.MOV", "x/IMG_2.HEIC", "x/IMG_2.MOV", "x/IMG_3.MOV", "y/IMG_3.HEIC"):
        make_file(tmp_path / "in" / name, NOON)
    result = stage(tmp_path / "in", nas.holder, "--split", "--batch-size", "1", "--stage-dir", tmp_path / "out")
    assert result.exit_code == 0 and "2 Live Photos: the video goes with its photo" in result.output
    # IMG_2 is in the library, so its video is there too; the two IMG_3 are in different folders, so they are no pair
    assert tree(tmp_path / "out") == {"photos-2018/batch-0001": ["IMG_1.HEIC", "IMG_1.MOV"], "photos-2018/batch-0002": ["IMG_3.HEIC"], "videos-2018/batch-0001": ["IMG_3.MOV"]}
    assert stage(tmp_path / "in", nas.holder, "--split", "--media", "videos", "--stage-dir", tmp_path / "clips").exit_code == 0
    assert tree(tmp_path / "clips") == {"videos-2018/batch-0001": ["IMG_3.MOV"]}


def test_years_narrows_what_is_staged_and_does_not_split(nas, tmp_path):
    held = nas("one")
    for year in (2017, 2018, 2019, 2020):
        make_file(tmp_path / "in" / f"{year}.heic", f"{year}-06-01 12:00:00")
    assert stage(tmp_path / "in", held, "--years", "2018-2019", "--stage-dir", tmp_path / "out").exit_code == 0
    assert tree(tmp_path / "out") == {"batch-0001": ["2018.heic", "2019.heic"]}
    assert stage(tmp_path / "in", held, "--years", "2018-2019", "--since", "2019-01-01", "--stage-dir", tmp_path / "since").exit_code == 0
    assert tree(tmp_path / "since") == {"batch-0001": ["2019.heic"]}
    for bad in ("2019-2018", "18"):
        assert stage(tmp_path / "in", held, "--years", bad, "--stage-dir", tmp_path / "bad").exit_code == 2


def test_max_size_divides_a_year_as_split_does_whatever_is_asked_for(nas, tmp_path):
    for day in (1, 2, 3):
        make_file(tmp_path / "in" / f"day{day}.heic", f"2018-06-0{day} 12:00:00")
    full = stage(tmp_path / "in", nas.holder, "--split", "--max-size", "200", "--stage-dir", tmp_path / "out")
    assert full.exit_code == 0
    assert tree(tmp_path / "out") == {"photos-2018-1/batch-0001": ["day1.heic", "day2.heic"], "photos-2018-2/batch-0001": ["day3.heic"]}
    assert stage(tmp_path / "in", nas.holder, "--split", "--max-size", "200", "--name", "day3", "--stage-dir", tmp_path / "third").exit_code == 0
    assert tree(tmp_path / "third") == {"photos-2018-2/batch-0001": ["day3.heic"]}
    assert "--max-size is the cap" in said(stage(tmp_path / "in", nas.holder, "--max-size", "200", "--stage-dir", tmp_path / "no"))


def test_a_photo_near_the_end_of_a_year_is_looked_for_in_the_library_next_to_it(nas, tmp_path):
    nas("photos-2018", [])
    nas("photos-2019", [("2018-12-31 23:30:00", 100, "eve.heic"), (NOON, 100, "june.heic")])
    make_file(tmp_path / "in" / "eve.heic", "2018-12-31 23:30:00")
    make_file(tmp_path / "in" / "june.heic", NOON)  # nowhere near an end, so 2018 itself must have it
    assert stage(tmp_path / "in", nas.holder, "--split", "--stage-dir", tmp_path / "out").exit_code == 0
    assert tree(tmp_path / "out") == {"photos-2018/batch-0001": ["june.heic"]}


def test_a_rerun_goes_on_from_the_batches_that_are_there(nas, tmp_path):
    nas("photos-2018")
    folder, out = tmp_path / "in", tmp_path / "in" / "out"  # the batches are inside the source, and are not read as part of it
    for number in range(3):
        make_file(folder / f"IMG_{number}.heic", NOON)
    args = (folder, nas.holder, "--split", "--batch-size", "2", "--stage-dir", out)
    assert stage(*args).exit_code == 0
    (out / ".DS_Store").write_text("Finder was here")
    (out / "photos-2018" / "@eaDir").mkdir()
    (out / "photos-2018" / "batch-0001" / "IMG_1.heic").unlink()  # not in a batch any more, so it is staged again
    make_file(folder / "IMG_3.heic", NOON)
    (folder / "IMG_2.heic").unlink()  # only its link in a batch is left, which is no file of the source
    again = stage(*args)
    assert again.exit_code == 0 and "1 already linked" in again.output and "Linked 2 of 2 photos, in 1 batch," in again.output
    assert tree(out) == {"photos-2018/batch-0001": ["IMG_0.heic"], "photos-2018/batch-0002": ["IMG_2.heic"], "photos-2018/batch-0003": ["IMG_1.heic", "IMG_3.heic"]}
    third = stage(*args)
    assert third.exit_code == 0 and "Linked 0 of 0 photos" in third.output


def test_a_stage_dir_that_holds_something_else_is_refused(nas, tmp_path):
    held = nas("photos-2018")
    folder, out = many_files(tmp_path, 1), tmp_path / "out"
    assert stage(folder, held, "--stage-dir", out).exit_code == 0
    assert "was it staged without --split" in said(stage(folder, nas.holder, "--split", "--stage-dir", out))
    assert stage(folder, nas.holder, "--split", "--stage-dir", tmp_path / "split").exit_code == 0
    assert "was it staged with --split" in said(stage(folder, held, "--stage-dir", tmp_path / "split"))
    (tmp_path / "mine" / "Documents").mkdir(parents=True)
    (tmp_path / "mine" / "Documents" / "letter.txt").write_text("not a batch")
    assert "which is not a batch" in said(stage(folder, nas.holder, "--split", "--stage-dir", tmp_path / "mine"))


def test_a_library_and_what_holds_libraries_are_not_taken_for_each_other(nas, tmp_path):
    held = nas("photos-2018")
    folder = many_files(tmp_path, 1)
    assert "is one library" in said(stage(folder, held, "--split", "--stage-dir", tmp_path / "out"))
    assert stage(folder, nas.holder, "--stage-dir", tmp_path / "out").exit_code == 1  # a folder of libraries is no library
    assert not (tmp_path / "out").exists()


def test_a_dry_run_makes_nothing(nas, tmp_path):
    result = stage(many_files(tmp_path, 3), nas.holder, "--split", "--batch-size", "2", "--stage-dir", tmp_path / "out", "--dry-run")
    assert result.exit_code == 0 and "would link 3 photos in 2 batches" in result.output and not (tmp_path / "out").exists()


def test_the_records_say_which_library_a_photo_is_staged_for(nas, tmp_path):
    make_file(tmp_path / "in" / "a.heic", NOON)
    result = stage(tmp_path / "in", nas.holder, "--split", "--format", "csv", "--stage-dir", tmp_path / "out")
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert [(row["name"], row["library"]) for row in rows] == [("a.heic", "photos-2018")]


def test_two_files_of_one_name_in_a_batch_get_different_names_and_a_live_photo_keeps_one_for_both(tmp_path):
    for name in ("a/IMG_1.heic", "a/IMG_1.mov", "b/IMG_1.heic", "b/IMG_1.mov", "c/img_1.HEIC"):
        make_file(tmp_path / name, NOON)
    found = [Found("folder", [str(tmp_path / one) for one in names], 1) for names in (("a/IMG_1.heic", "a/IMG_1.mov"), ("b/IMG_1.heic", "b/IMG_1.mov"), ("c/img_1.HEIC",))]
    made = Stage(tmp_path / "stage").batch(found)
    assert sorted(entry.name for entry in made.iterdir()) == ["IMG_1-2.heic", "IMG_1-2.mov", "IMG_1.heic", "IMG_1.mov", "img_1-3.HEIC"]


def test_a_hard_link_that_cannot_be_made_stops_the_run_and_says_why(nas, monkeypatch, tmp_path):
    def refuse(source, target, *args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    held = nas("one")
    monkeypatch.setattr(os, "link", refuse)
    result = stage(many_files(tmp_path, 2), held, "--stage-dir", tmp_path / "out")
    assert result.exit_code == 1 and "Linking failed: [Errno 18] Invalid cross-device link" in said(result) and "give a --stage-dir inside that mount" in said(result)


def test_an_empty_recording_is_not_linked(nas, tmp_path):
    from exif_files import video
    folder = tmp_path / "in"
    make_file(folder / "real.MOV", NOON)
    (folder / "real.MOV").write_bytes(video(0, media=40000))
    make_file(folder / "failed.MOV", NOON)
    (folder / "failed.MOV").write_bytes(video(0, media=10))
    for name in ("real.MOV", "failed.MOV"):
        os.utime(folder / name, (calendar_seconds := __import__("calendar").timegm((2018, 6, 1, 12, 0, 0)), calendar_seconds))
    result = stage(folder, nas("one"), "--stage-dir", tmp_path / "out", "--all")
    assert result.exit_code == 0 and "1 empty video" in result.output and tree(tmp_path / "out") == {"batch-0001": ["real.MOV"]}
