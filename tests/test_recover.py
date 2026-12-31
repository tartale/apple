"""apple photos find and import: finding the originals a library does not store, and importing them."""
import csv
import io
import json
import os
import re
import shutil
import tempfile
import time
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import powerphotos as pp
from apple.photos import progress as progress_module
from apple.photos import recover_cache as cache_module
from apple.photos import recover as recover_module
from apple.photos import recover_sources as rs
# fixtures and helpers shared with the other PowerPhotos tests
from test_powerphotos import FAKES, add_photos, mac, make_library, scratch_root, without_timeouts  # noqa: F401

runner = CliRunner()
WHEN = "2018-03-05 10:00:00"  # the capture time (UTC) of the first placeholder
LATER = "2018-03-06 10:00:00"


def unix(when: str) -> float:
    return datetime.strptime(when, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def make_file(path: Path, when: str = WHEN, size: int = 100) -> Path:
    """A file whose modification time is the capture time, as an original in a backup has."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (unix(when), unix(when)))
    return path


def placeholders(mac):
    """Source holds a saved photo and two shared placeholders (their Messages identifiers are at_0_2 and at_0_3)."""
    add_photos(mac.libraries["Source"], [
        ("2018-03-01 10:00:00", 100, "a.jpg"), (WHEN, 0, "one.heic", "shared"), (LATER, 0, "two.heic", "shared"),
    ])


def attachments(tmp_path, monkeypatch, **folders):
    """A fake Messages attachments folder: identifier -> file names, at <root>/aa/bb/<identifier>/."""
    root = tmp_path / "Messages" / "Attachments"
    for identifier, names in folders.items():
        folder = root / "aa" / "bb" / identifier
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_bytes(b"x" * 100)
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(rs, "messages_attachments", lambda: root)
    return root


def missing(*options, default="Source"):
    return runner.invoke(app, ["photos", "missing", *(["--library", default] if default else []), *options])


def recover(*options, default="Source"):
    """What `missing` lists for the default library, searched with `find` and these options; with --list FILE, find reads FILE."""
    options = list(options)
    if "--list" in options:
        at = options.index("--list")
        listing = options[at + 1]
        del options[at:at + 2]
    else:
        listed = missing("--format", "csv", default=default)
        if listed.exit_code:
            return listed
        handle = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False)
        handle.write(listed.stdout)
        handle.close()
        listing = handle.name
    return runner.invoke(app, ["photos", "find", listing, *options])


def import_found(listing, *options, to="Source"):
    return runner.invoke(app, ["photos", "import", str(listing), *([to] if to else []), *options])


def found_list(tmp_path, *options):
    """What `find --format csv` finds with these options, saved as the list that import reads."""
    listing = tmp_path / "found.csv"
    listing.write_text(recover(*options, "--format", "csv").stdout)
    return listing


def rows_of(result):
    return list(csv.DictReader(io.StringIO(result.stdout)))


def opened(monkeypatch, *libraries):
    monkeypatch.setenv("FAKE_LSOF", "\n".join(f"{library}/database/Photos.sqlite" for library in libraries))


@pytest.fixture(autouse=True)
def private_cache(tmp_path, monkeypatch):
    """The cache of indexed places goes to a folder of the test's own, never to the real one."""
    monkeypatch.setenv(cache_module.FILE_VARIABLE, str(tmp_path / "recover-cache" / "cache.sqlite"))


@pytest.fixture(autouse=True)
def photos_does_not_wait(monkeypatch):
    monkeypatch.setattr(recover_module, "OPEN_WAIT_SECONDS", 0)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("APPLE_PHOTOS_RECOVER_SEARCH", "APPLE_PHOTOS_RECOVER_MAPPINGS", "APPLE_PHOTOS_DEFAULT_LIBRARY", "DRY_RUN"):
        monkeypatch.delenv(name, raising=False)


# What to search ---------------------------------------------------------------------------------------------------------

def test_parse_search_reads_words_like_a_shell_and_keeps_the_order():
    assert rs.parse_search("messages folders=/a:/b") == [("messages", [rs.DEFAULT]), ("folders", ["/a", "/b"])]
    assert rs.parse_search("messages=default:/m folders='/a b':/c") == [("messages", [rs.DEFAULT, "/m"]), ("folders", ["/a b", "/c"])]
    assert rs.parse_search("folders=/a folders=/b") == [("folders", ["/a"]), ("folders", ["/b"])]
    assert rs.parse_search("") == []


def test_parse_search_rejects_what_it_cannot_read():
    for text, message in (("libraries=/a", "unknown place"), ("folders", "needs a path"), ("folders=", "names no path"),
                          ("folders=default", "needs a path"), ("folders=/a b", "unknown place"), ("folders='/a", "quotation")):
        with pytest.raises(ValueError) as error:
            rs.parse_search(text)
        assert message in str(error.value)


def test_build_sources_joins_the_same_kind_and_keeps_the_first_seen_order(tmp_path):
    sources = rs.build_sources(rs.parse_search("folders=/a messages folders=/b"), tmp_path / "d.photoslibrary", "ends")
    assert [source.name for source in sources] == ["folders", "messages"]
    assert [str(folder) for folder in sources[0].patterns] == ["/a", "/b"] and sources[0].snapshots == "ends"


def test_missing_lists_what_the_default_library_lacks_and_find_needs_a_place_to_search(mac, tmp_path):
    placeholders(mac)
    result = missing("--format", "csv")
    assert result.exit_code == 0 and "2 missing files" in result.output
    assert [(r["name"], r["shared"], r["identifier"]) for r in rows_of(result)] == [("one.heic", "true", "at_0_2"), ("two.heic", "true", "at_0_3")]
    assert missing(default=None).exit_code == 2
    nowhere = recover()
    assert nowhere.exit_code == 2 and "nothing to search" in nowhere.output


def test_the_search_variable_is_used_unless_an_option_names_a_place(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_SEARCH", f"folders={folder}")
    assert [r["source"] for r in rows_of(recover("--format", "csv"))] == ["folder", "none"]
    other = tmp_path / "other"
    other.mkdir()
    assert [r["source"] for r in rows_of(recover("--folders", str(other), "--format", "csv"))] == ["none", "none"]  # the option wins
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_SEARCH", "libraries=/x")
    bad = recover("--format", "csv")
    assert bad.exit_code == 2 and "APPLE_PHOTOS_RECOVER_SEARCH" in bad.output and "unknown place" in bad.output


def test_a_folder_that_does_not_exist_is_an_error_but_a_wildcard_matching_nothing_is_a_note(mac, tmp_path):
    placeholders(mac)
    gone = recover("--folders", str(tmp_path / "nope"))
    assert gone.exit_code == 1 and "Cannot search folders" in gone.output and "does not exist" in gone.output
    pattern = recover("--folders", str(tmp_path / "no*"), "--format", "csv")
    assert pattern.exit_code == 0 and "1 pattern matched no folder:" in pattern.output and "no*" in pattern.output


def test_find_needs_no_library_and_never_looks_one_up(mac, monkeypatch, tmp_path):
    folder = tmp_path / "backup"
    folder.mkdir()
    listing = tmp_path / "missing.csv"
    listing.write_text("date,name\n" + f"{WHEN},one.heic\n")
    monkeypatch.setattr("apple.photos.recover.find_library", lambda name: pytest.fail("the library must not be looked up"))
    monkeypatch.setenv("APPLE_PHOTOS_DEFAULT_LIBRARY", "Default Library")  # set on a NAS too, and must not be looked up
    assert runner.invoke(app, ["photos", "find", str(listing), "--folders", str(folder)]).exit_code == 0
    monkeypatch.delenv("APPLE_PHOTOS_DEFAULT_LIBRARY")
    needs = import_found(listing, to=None)
    assert needs.exit_code == 2 and "Missing argument" in needs.output


# Messages ----------------------------------------------------------------------------------------------------------------

def test_messages_finds_the_attachment_by_the_id_in_the_library(mac, monkeypatch, tmp_path):
    placeholders(mac)
    root = attachments(tmp_path, monkeypatch, at_0_2=["one.heic"])  # nothing for the other placeholder
    result = recover("--messages", "--format", "json")
    first, second = json.loads(result.stdout)
    assert first["source"] == "messages" and first["size"] == 100 and first["root"] == str(root)
    assert first["files"] == [str(root / "aa" / "bb" / "at_0_2" / "one.heic")] and first["library"] == ""
    assert second["source"] == "none" and second["files"] == [] and second["size"] is None


def test_messages_pairs_a_live_photo_and_ignores_helper_files(mac, monkeypatch, tmp_path):
    placeholders(mac)
    attachments(tmp_path, monkeypatch, at_0_2=["one.heic", "one.mov", "at_0_2.pvt"], at_0_3=["renamed.heic", "at_0_3.pvt"])
    first, second = json.loads(recover("--messages", "--format", "json").stdout)
    assert sorted(Path(f).name for f in first["files"]) == ["one.heic", "one.mov"]
    assert [Path(f).name for f in second["files"]] == ["renamed.heic"]  # the name changed, and the helper file sorts first


def test_messages_can_use_another_folder_and_a_missing_one_is_an_error(mac, monkeypatch, tmp_path):
    placeholders(mac)
    other = tmp_path / "other-attachments"
    (other / "aa" / "bb" / "at_0_2").mkdir(parents=True)
    (other / "aa" / "bb" / "at_0_2" / "one.heic").write_bytes(b"x")
    assert [r["source"] for r in rows_of(recover("--messages-folder", str(other), "--format", "csv"))] == ["messages", "none"]
    gone = recover("--messages-folder", str(tmp_path / "nope"))
    assert gone.exit_code == 1 and "Cannot search messages" in gone.output
    monkeypatch.setattr(rs, "messages_attachments", lambda: tmp_path / "no-messages")
    assert recover("--messages").exit_code == 1  # the default folder is missing, as on a NAS


# Folders: raw files ------------------------------------------------------------------------------------------------------

def test_folders_match_by_file_name_and_capture_time(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic", WHEN)            # right name, right time
    make_file(folder / "two.heic", "2018-03-06 11:30:00")  # right name, an hour and a half off: daylight saving
    make_file(folder / "sub" / "TWO.HEIC", "2019-01-01 00:00:00")  # the same name, another day
    first, second = json.loads(recover("--folders", str(folder), "--format", "json").stdout)
    assert (first["source"], first["root"], first["library"]) == ("folder", str(folder), "")
    assert second["source"] == "folder" and second["files"] == [str(folder / "two.heic")]
    (folder / "two.heic").unlink()  # replaced by a file more than two hours off (a new file, so the folder changes)
    make_file(folder / "two.heic", "2018-03-06 13:00:01")
    assert [r["source"] for r in rows_of(recover("--folders", str(folder), "--format", "csv"))] == ["folder", "none"]


def test_a_live_photo_s_video_is_listed_with_its_still(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "one.mov")
    make_file(folder / "other.heic")
    first = json.loads(recover("--folders", str(folder), "--format", "json").stdout)[0]
    assert sorted(Path(f).name for f in first["files"]) == ["one.heic", "one.mov"]


def test_folders_skip_what_a_disk_keeps_for_itself(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    for hidden in ("@eaDir/x", ".Spotlight-V100", "__MACOSX"):
        make_file(folder / hidden / "one.heic")
    make_file(folder / "real" / "._one.heic")  # an archive's resource fork
    make_file(folder / "#recycle" / "one.heic")  # a recycle bin is searched: a deleted original may be wanted
    first = json.loads(recover("--folders", str(folder), "--format", "json").stdout)[0]
    assert first["files"] == [str(folder / "#recycle" / "one.heic")]


def test_a_file_hard_linked_into_many_places_is_indexed_once(tmp_path):
    folder = tmp_path / "backup"
    make_file(folder / "snapshot1" / "one.heic")
    (folder / "snapshot2").mkdir()
    os.link(folder / "snapshot1" / "one.heic", folder / "snapshot2" / "one.heic")
    make_file(folder / "snapshot3" / "one.heic")  # a copy is another file
    source = rs.Folders([folder, folder], tmp_path / "d.photoslibrary")  # the same folder twice reads it once
    assert len(source.index()["one.heic"]) == 2


def test_several_folders_of_one_search_share_what_they_have_in_common(tmp_path):
    folder = tmp_path / "backup"
    make_file(folder / "a" / "one.heic")
    os.link(folder / "a" / "one.heic", folder / "b" / "one.heic") if (folder / "b").mkdir() is None else None
    source = rs.Folders([folder / "a", folder / "b"], tmp_path / "d.photoslibrary")
    assert len(source.index()["one.heic"]) == 1


# Folders: Photos libraries ----------------------------------------------------------------------------------------------

def other_library(tmp_path, items, name="other", folder="libraries"):
    library = make_library(tmp_path / folder, name, 19607)
    return add_photos(library, items)


def test_a_photos_library_under_a_folder_is_read_through_its_database(mac, tmp_path):
    placeholders(mac)
    library = other_library(tmp_path, [(WHEN, 500, "one.heic")])  # stored as UUID1.jpg: only the database knows the name
    first, second = json.loads(recover("--folders", str(tmp_path / "libraries"), "--format", "json").stdout)
    assert first["source"] == "library" and first["library"] == str(library) and first["root"] == str(tmp_path / "libraries")
    assert first["files"] == [str(library / "originals" / "A" / "UUID1.jpg")] and first["size"] == 1
    assert second["source"] == "none"


def test_a_library_with_no_original_stored_for_a_photo_does_not_count(mac, tmp_path):
    placeholders(mac)
    other_library(tmp_path, [(WHEN, 0, "one.heic")])  # a placeholder there too
    assert [r["source"] for r in rows_of(recover("--folders", str(tmp_path / "libraries"), "--format", "csv"))] == ["none", "none"]


def test_the_library_of_the_list_is_never_searched_and_a_shared_database_is_read_once(mac, tmp_path):
    first = other_library(tmp_path, [(WHEN, 500, "one.heic")], "first", "libraries")
    second = make_library(tmp_path / "copies", "second", 19607)
    shutil.rmtree(second / "database")
    os.makedirs(second / "database")
    os.link(first / "database" / "Photos.sqlite", second / "database" / "Photos.sqlite")  # the same file, as in two backups
    shutil.copytree(first / "originals", second / "originals")
    found = rs.Folders([tmp_path / "libraries", tmp_path / "copies"], first)  # first is the default library
    assert found.index() == {}
    found = rs.Folders([tmp_path / "libraries", tmp_path / "copies"], tmp_path / "somewhere-else.photoslibrary")
    assert len(found.index()["one.heic"]) == 1


def hollow(folder: Path, name: str, database=None, masters=False) -> Path:
    """A library folder: with database content (None for no database at all) and optionally a Masters folder holding one.heic."""
    library = folder / f"{name}.photoslibrary"
    library.mkdir(parents=True)
    if database is not None:
        (library / "database").mkdir()
        (library / "database" / "Photos.sqlite").write_bytes(database)
    if masters:
        make_file(library / "Masters" / "2018" / "one.heic")
    return library


def test_libraries_that_cannot_be_read_are_listed_one_to_a_line_grouped_by_reason(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "libraries"
    broken = hollow(folder, "broken", b"not a database")
    empty = hollow(folder, "empty", b"")
    also_empty = hollow(folder, "also-empty", b"")
    none = hollow(folder, "none")
    (none / "originals").mkdir()
    lines = recover("--folders", str(folder), "--format", "csv").output.splitlines()
    start = lines.index("4 libraries could not be read:")
    assert lines[start + 1:start + 9] == [
        "  [database read error: file is not a database]", f"  {broken}",
        "  [empty database]", f"  {also_empty}", f"  {empty}",
        "  [no database]", f"  {none}",
        lines[start + 8],  # the last line follows
    ]


def test_a_library_whose_database_cannot_be_read_is_searched_by_the_names_in_its_masters(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "libraries"
    library = hollow(folder, "old", b"not a database", masters=True)
    also = hollow(folder, "also-old", b"")  # an empty database too, and a Masters of its own
    make_file(also / "Masters" / "other.heic")
    result = recover("--folders", str(folder), "--format", "json")
    first = json.loads(result.stdout)[0]
    assert first["source"] == "folder" and first["library"] == str(library) and first["root"] == str(folder)
    assert first["files"] == [str(library / "Masters" / "2018" / "one.heic")]
    assert "could not be read" not in result.output  # there was something to examine
    assert "2 libraries read" not in result.output and "libraries read" not in result.output  # and none was read through its database


def test_the_libraries_read_count_is_for_libraries_read_through_their_database(mac, tmp_path):
    placeholders(mac)
    other_library(tmp_path, [(WHEN, 500, "one.heic")])
    hollow(tmp_path / "libraries", "broken", b"not a database")
    assert "  1 files, 1 library (" in recover("--folders", str(tmp_path / "libraries"), "--format", "csv").output


def test_an_old_library_that_keeps_names_is_searched_like_any_folder(mac, tmp_path):
    placeholders(mac)
    old = tmp_path / "iphoto" / "iPhoto Library"
    make_file(old / "Masters" / "2018" / "03" / "05" / "one.heic")
    first = json.loads(recover("--folders", str(tmp_path / "iphoto"), "--format", "json").stdout)[0]
    assert first["source"] == "folder" and first["files"][0].endswith("Masters/2018/03/05/one.heic")


def test_a_current_library_s_id_named_originals_are_not_walked_as_raw_files(mac, tmp_path):
    placeholders(mac)
    library = other_library(tmp_path, [(WHEN, 500, "unrelated.jpg")])
    source = rs.Folders([tmp_path / "libraries"], tmp_path / "somewhere-else.photoslibrary")
    assert list(source.index()) == ["unrelated.jpg"]  # by the database's name, not UUID1.jpg
    assert rs.is_current_library_originals(library / "originals") and not rs.is_current_library_originals(tmp_path / "originals")


# Wildcards ---------------------------------------------------------------------------------------------------------------

def tree(tmp_path):
    base = tmp_path / "ds"
    for folder in ("a/b/c/Pictures", "a/Pictures", "a/x/y/Pictures/z", "a/@eaDir/Pictures", "a/Lib.photoslibrary/Pictures", "a/b/Pictures"):
        (base / folder).mkdir(parents=True)
    return base


def relative(base, matches):
    return sorted(str(match.relative_to(base)) for match in matches)


def test_wildcards_name_several_folders(tmp_path):
    base = tree(tmp_path)
    assert relative(base, rs.expand(base / "a/*/Pictures")) == ["a/@eaDir/Pictures", "a/Lib.photoslibrary/Pictures", "a/b/Pictures"]
    assert relative(base, rs.expand(base / "a/?/Pictures")) == ["a/b/Pictures"]
    assert relative(base, rs.expand(base / "a/[bx]/Pictures")) == ["a/b/Pictures"]
    assert rs.expand(base / "a/nope*") == []


def test_double_star_is_any_number_of_folders_none_included(tmp_path):
    base = tree(tmp_path)
    assert relative(base, rs.expand(base / "a/**/Pictures")) == ["a/Pictures", "a/b/Pictures", "a/b/c/Pictures", "a/x/y/Pictures"]
    assert relative(base, rs.expand(base / "a/**/c")) == ["a/b/c"]
    assert relative(base, rs.expand(base / "**/y/Pictures")) == ["a/x/y/Pictures"]
    assert relative(base, rs.expand(base / "a/**/Pictures/z")) == ["a/x/y/Pictures/z"]
    assert relative(base, rs.expand(base / "a/**")) == ["a"]  # at the end it adds nothing: a search of a covers what is below


def test_double_star_does_not_go_into_library_packages_or_a_disk_s_own_folders(tmp_path):
    base = tree(tmp_path)
    assert not any("photoslibrary" in str(match) or "@eaDir" in str(match) for match in rs.expand(base / "a/**/Pictures"))


def test_a_path_that_exists_as_written_is_not_a_pattern(tmp_path):
    odd = tmp_path / "br[1]"
    odd.mkdir()
    assert rs.expand(odd) == [odd]
    assert rs.expand(tmp_path / "plain") == [tmp_path / "plain"]


def test_expanding_a_double_star_reports_how_far_it_is(tmp_path):
    base = tmp_path / "many"
    for number in range(450):
        (base / f"d{number}").mkdir(parents=True)
    said = []
    rs.expand(base / "**" / "Nope", said.append)
    assert said and "folders looked at so far" in said[0]


def test_a_wildcard_search_reads_every_folder_it_names(mac, tmp_path):
    placeholders(mac)
    for snapshot in ("2018-01-01-000000", "2018-02-01-000000"):
        make_file(tmp_path / "backup" / snapshot / "Pictures" / ("one.heic" if snapshot.startswith("2018-01") else "two.heic"), WHEN if snapshot.startswith("2018-01") else LATER)
    result = recover("--folders", str(tmp_path / "backup" / "*" / "Pictures"), "--format", "csv")
    assert [r["source"] for r in rows_of(result)] == ["folder", "folder"]
    assert "Expanding" in result.output and "2 folders" in result.output


# Time Machine -------------------------------------------------------------------------------------------------------------

Status = namedtuple("Status", "st_mode st_size st_nlink")
REGULAR = 0o100644


def test_a_directory_link_on_linux_is_an_empty_file_with_a_huge_link_count(tmp_path):
    volume = tmp_path / "disk"
    (volume / rs.HIDDEN_DIRECTORIES / "dir_123456").mkdir(parents=True)
    assert rs.directory_link_target(Status(REGULAR, 0, 123456), volume) == volume / rs.HIDDEN_DIRECTORIES / "dir_123456"
    assert rs.directory_link_target(Status(REGULAR, 0, 123457), volume) is None  # no such directory
    assert rs.directory_link_target(Status(REGULAR, 5, 123456), volume) is None  # a real file
    assert rs.directory_link_target(Status(REGULAR, 0, 1), volume) is None  # an ordinary empty file
    assert rs.volume_of(volume / "Backups.backupdb" / "x") == volume and rs.volume_of(tmp_path / "other") is None


def backupdb(tmp_path, snapshots=("2018-01-01-000000", "2018-06-01-000000", "2018-12-01-000000", "2019-03-01-000000")):
    """A Backups.backupdb with one machine and a different photo in each snapshot; returns the machine folder."""
    machine = tmp_path / "Backups.backupdb" / "Mac"
    for number, snapshot in enumerate(snapshots):
        make_file(machine / snapshot / "Macintosh HD" / "Users" / "t" / "Pictures" / f"p{number}.jpg", WHEN)
    (machine / "2019-03-01-000000.inProgress").mkdir()
    return machine


def indexed(source) -> list:
    return sorted(source.index())


def test_snapshots_all_reads_every_one_and_the_others_choose_which(tmp_path):
    machine = backupdb(tmp_path)
    default = tmp_path / "d.photoslibrary"
    assert indexed(rs.Folders([machine], default, "all")) == ["p0.jpg", "p1.jpg", "p2.jpg", "p3.jpg"]
    assert indexed(rs.Folders([machine], default, "ends")) == ["p0.jpg", "p3.jpg"]
    assert indexed(rs.Folders([machine], default, "newest")) == ["p3.jpg"]
    assert indexed(rs.Folders([machine], default, "oldest")) == ["p0.jpg"]
    assert indexed(rs.Folders([tmp_path / "Backups.backupdb"], default, "ends")) == ["p0.jpg", "p3.jpg"]  # a folder of machines


def test_an_unfinished_snapshot_is_never_chosen_and_the_skipped_ones_are_named(tmp_path):
    machine = backupdb(tmp_path)
    make_file(machine / "2019-03-01-000000.inProgress" / "Pictures" / "partial.jpg")
    said = []
    list(rs.walk(machine, snapshots="ends", notes=said.append))
    assert said and "2018-01-01-000000, 2019-03-01-000000" in said[0] and "2 others are skipped" in said[0]
    assert indexed(rs.Folders([machine], tmp_path / "d.photoslibrary", "all")).count("partial.jpg") == 1  # only "all" reads it


def test_snapshots_option_is_checked_and_set_from_the_command_line(mac, tmp_path):
    placeholders(mac)
    machine = backupdb(tmp_path)
    make_file(machine / "2018-06-01-000000" / "only-in-between.jpg", WHEN)
    wrong = recover("--folders", str(machine), "--snapshots", "sometimes")
    assert wrong.exit_code == 2 and "--snapshots" in wrong.output
    assert "reading the snapshots" not in recover("--folders", str(machine), "--format", "csv").output  # all is the default
    assert "reading the snapshots" in recover("--folders", str(machine), "--snapshots", "ends", "--format", "csv").output


def test_walk_reports_a_path_the_way_the_backup_shows_it(tmp_path):
    folder = tmp_path / "x"
    make_file(folder / "a" / "one.jpg")
    seen = {entry.logical for entry in rs.walk(folder) if not entry.is_directory}
    assert seen == {folder / "a" / "one.jpg"}


def test_walk_reads_each_directory_once_however_many_walks_share_the_memory(tmp_path):
    folder = tmp_path / "x"
    make_file(folder / "one.jpg")
    directories, files = set(), set()
    first = [e for e in rs.walk(folder, seen_directories=directories, seen_files=files) if not e.is_directory]
    second = [e for e in rs.walk(folder, seen_directories=directories, seen_files=files) if not e.is_directory]
    assert len(first) == 1 and second == []  # and the second walk returns instead of waiting for work that never comes


# Translating paths ---------------------------------------------------------------------------------------------------------

def test_the_first_translation_that_matches_in_the_order_given_wins():
    mapping = recover_module.parse_map(["/volume1/pictures=/Volumes/home/Pictures", "/volume1=/Volumes"])
    assert recover_module.translate("/volume1/pictures/a.jpg", mapping) == "/Volumes/home/Pictures/a.jpg"
    assert recover_module.translate("/volume1/icloud/b.jpg", mapping) == "/Volumes/icloud/b.jpg"
    reversed_order = recover_module.parse_map(["/volume1=/Volumes", "/volume1/pictures=/Volumes/home/Pictures"])
    assert recover_module.translate("/volume1/pictures/a.jpg", reversed_order) == "/Volumes/pictures/a.jpg"


def test_a_translation_matches_whole_folders_only_and_leaves_other_paths_alone():
    mapping = recover_module.parse_map(["/volume1=/Volumes"])
    for path in ("/volume10/c.jpg", "/volume2/d.jpg", "/other"):
        assert recover_module.translate(path, mapping) == path
    assert recover_module.translate("/volume1", mapping) == "/Volumes"


def test_a_path_that_exists_as_written_is_left_alone_so_one_set_of_translations_fits_every_machine(tmp_path):
    real = make_file(tmp_path / "here" / "a.jpg")
    mapping = recover_module.parse_map([f"{tmp_path}/here=/nowhere"])
    assert recover_module.translate(str(real), mapping) == str(real)  # the machine that made the list
    assert recover_module.translate(f"{tmp_path}/here/missing.jpg", mapping) == "/nowhere/missing.jpg"  # not there: translated


def test_translations_come_from_the_option_or_the_variable_and_must_be_old_equals_new(monkeypatch):
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_MAPPINGS", "/a=/b '/c d=/e f'")
    assert recover_module.parse_map(None) == [("/a", "/b"), ("/c d", "/e f")]
    assert recover_module.parse_map(["/x=/y"]) == [("/x", "/y")]  # an option replaces the variable
    import typer
    for bad in (["noequals"], ["=/y"], ["/x="]):
        with pytest.raises(typer.BadParameter):
            recover_module.parse_map(bad)
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_MAPPINGS", "bad")
    with pytest.raises(typer.BadParameter) as error:
        recover_module.parse_map(None)
    assert "APPLE_PHOTOS_RECOVER_MAPPINGS" in str(error.value)


# A list ---------------------------------------------------------------------------------------------------------------------

def write_list(path: Path, rows, header="date,name,hidden,shared,source,root,library,files"):
    path.write_text(header + "\n" + "\n".join(rows) + "\n")
    return path


def test_a_list_needs_a_name_and_a_date_and_is_csv_or_json(tmp_path):
    for text in ("name\none.heic\n", "not,a,list\n1,2,3\n", "[1, 2]"):
        listing = tmp_path / "bad"
        listing.write_text(text)
        result = recover("--list", str(listing), "--folders", str(tmp_path), default=None)
        assert result.exit_code == 2, text
    listing = tmp_path / "list.json"
    listing.write_text(json.dumps([{"date": WHEN, "name": "one.heic", "hidden": True, "shared": "true"}]))
    row = rows_of(recover("--list", str(listing), "--folders", str(tmp_path), "--format", "csv", default=None))[0]
    assert (row["name"], row["hidden"], row["shared"], row["source"]) == ("one.heic", "true", "true", "none")


def test_a_list_is_searched_for_without_the_library_and_can_come_from_stdin(tmp_path):
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    result = runner.invoke(app, ["photos", "find", "-", "--folders", str(folder), "--format", "csv"], input=f"date,name\n{WHEN},one.heic\n{LATER},two.heic\n")
    assert result.exit_code == 0 and [r["source"] for r in rows_of(result)] == ["folder", "none"]


def test_messages_are_found_by_the_identifier_a_list_carries(mac, monkeypatch, tmp_path):
    root = attachments(tmp_path, monkeypatch, at_0_2=["one.heic"])
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,at_0_2", f"{LATER},two.heic,false,true,"], header="date,name,hidden,shared,identifier")
    rows = rows_of(recover("--list", str(listing), "--messages", "--format", "csv", default=None))
    assert [(r["source"], r["files"]) for r in rows] == [("messages", str(root / "aa" / "bb" / "at_0_2" / "one.heic")), ("none", "")]


def test_a_list_row_that_says_where_its_files_are_is_used_as_it_is(tmp_path):
    original = make_file(tmp_path / "here" / "one.heic", size=321)
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,library,{tmp_path}/here,{tmp_path}/lib,{original}"])
    row = rows_of(import_found(listing, "--format", "csv", "--dry-run"))[0]
    assert (row["source"], row["root"], row["library"], row["size"], row["files"]) == ("library", f"{tmp_path}/here", f"{tmp_path}/lib", "321", str(original))


def test_paths_in_a_list_are_translated_and_those_that_cannot_be_reached_are_said_once(tmp_path):
    original = make_file(tmp_path / "mac" / "one.heic")
    listing = write_list(tmp_path / "l.csv", [
        f"{WHEN},one.heic,false,false,folder,/nas/pics,,/nas/pics/one.heic",
        f"{LATER},two.heic,false,false,folder,/nas/other,,/nas/other/two.heic",
    ])
    result = import_found(listing, "--map", f"/nas/pics={tmp_path}/mac", "--format", "csv", "--dry-run")
    first, second = rows_of(result)
    assert (first["source"], first["files"]) == ("folder", str(original)) and second["source"] == "none"
    assert "cannot be reached from here: /nas/other (1 photo)" in result.output and "--map /nas/other=<path here>" in result.output


def test_a_list_is_limited_by_dates_and_media(tmp_path):
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,,,,,,", f"{LATER},two.mov,,,,,,", "2019-01-01 00:00:00,three.jpg,,,,,,"])
    def names(*options):
        return [r["name"] for r in rows_of(recover("--list", str(listing), *options, "--folders", str(tmp_path), "--format", "csv", default=None))]
    assert names() == ["one.heic", "two.mov", "three.jpg"]
    assert names("--since", "2018-03-06") == ["two.mov", "three.jpg"]
    assert names("--until", "2018-03-05") == ["one.heic"]
    assert names("--media", "videos") == ["two.mov"]
    assert recover("--list", str(listing), "--since", "2019-01-01", "--until", "2018-01-01", "--folders", str(tmp_path), default=None).exit_code == 2


# The report ---------------------------------------------------------------------------------------------------------------

def test_the_table_has_the_kind_of_place_and_csv_and_json_have_the_rest(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic", size=77)
    table = recover("--folders", str(folder))
    header, first, second = table.stdout.splitlines()
    assert header.split() == ["date", "size", "name", "hidden", "shared", "source"] and "folder" in first and "none" in second
    assert str(folder) not in table.stdout
    assert recover("--folders", str(folder), "--format", "csv").stdout.splitlines()[0] == "date,size,name,hidden,shared,source,root,library,files"
    assert set(json.loads(recover("--folders", str(folder), "--format", "json").stdout)[0]) == {"date", "size", "name", "hidden", "shared", "source", "root", "library", "files"}


def test_the_last_line_says_what_was_done(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-01 10:00:00", 100, "a.jpg")])
    assert "0 missing files" in missing().output
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    assert "Found 1 of 2 missing files" in recover("--folders", str(folder)).output and "[list only]" not in recover("--folders", str(folder)).output
    listing = found_list(tmp_path, "--folders", str(folder))
    assert "Imported 0 of 2 missing files; 0 errors, 2 skipped [dry run]" in import_found(listing, "--dry-run").output
    empty = tmp_path / "empty"
    empty.mkdir()
    assert "[dry run]" not in import_found(found_list(tmp_path, "--folders", str(empty))).output


def test_range_and_media_limit_what_is_looked_at(mac, tmp_path):
    placeholders(mac)
    assert "Found 0 of 1 missing files" in recover("--since", "2018-03-06", "--folders", str(tmp_path)).output
    assert "Found 0 of 0 missing files" in recover("--media", "videos", "--folders", str(tmp_path)).output
    assert recover("--since", "2018-03-07", "--until", "2018-03-01", "--folders", str(tmp_path)).exit_code == 2


# Importing -----------------------------------------------------------------------------------------------------------------

def found_folder(tmp_path):
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "two.heic", LATER)
    return folder


def test_dry_run_never_imports(mac, tmp_path):
    placeholders(mac)
    listing = found_list(tmp_path, "--folders", str(found_folder(tmp_path)))
    for options, env in ((["--dry-run"], {}), ([], {"DRY_RUN": "true"})):
        result = runner.invoke(app, ["photos", "import", str(listing), "Source", *options], env=env)
        assert result.exit_code == 0 and "[dry run]" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == []


def test_import_goes_into_the_library_photos_has_open(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = found_folder(tmp_path)
    opened(monkeypatch, mac.libraries["Source"], "/Users/x/Library/Photos/Libraries/Syndication.photoslibrary")
    result = import_found(found_list(tmp_path, "--folders", str(folder)))
    assert result.exit_code == 0 and "Imported 2 of 2 missing files; 0 errors, 0 skipped" in result.output
    assert "[dry run]" not in result.output and "Importing 2 photos into Source" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(folder / "one.heic"), str(folder / "two.heic")]]]


def test_import_refuses_unless_photos_has_the_default_library_open(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = found_folder(tmp_path)
    monkeypatch.setenv("FAKE_LSOF", "")
    stopped = import_found(found_list(tmp_path, "--folders", str(folder)))
    assert stopped.exit_code == 1 and "Photos did not open" in stopped.output and "Photos is not running" in stopped.output
    opened(monkeypatch, mac.libraries["photos-2018"], "/Users/x/Library/Photos/Libraries/Syndication.photoslibrary")
    other = import_found(found_list(tmp_path, "--folders", str(folder)))
    assert other.exit_code == 1 and "Photos did not open" in other.output and "photos-2018.photoslibrary" in other.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == []


def test_a_failed_import_is_an_error_and_exits_1(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    opened(monkeypatch, mac.libraries["Source"])
    monkeypatch.setenv("FAKE_IMPORT_ERROR", "Photos got an error")
    result = import_found(found_list(tmp_path, "--folders", str(folder)))
    assert result.exit_code == 1 and "Photos failed to import" in result.output
    assert "Imported 0 of 2 missing files; 1 error, 1 skipped" in result.output


def photos_takes(monkeypatch, mac, lands):
    """A Photos that imports the files it is given whose names are in lands into Source, and says it imported only those it was told
    to take of them (`take`); the rest it does not import (it has them, or cannot read them)."""

    def import_files(found, force=False, timeout=None):
        held = [(key[0], int(key[1]), key[2]) for key in pp.library_photos(mac.libraries["Source"]).visible.elements()]
        arriving = [(WHEN, os.stat(item.files[0]).st_size, Path(item.files[0]).name) for item in found if Path(item.files[0]).name in lands]
        add_photos(mac.libraries["Source"], held + arriving)
        return sum(1 for item in found if Path(item.files[0]).name in lands.get("take", lands))

    monkeypatch.setattr(recover_module, "import_files", import_files)


def test_what_photos_did_not_import_is_named_and_counted(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "broken.mpeg", LATER, size=300)
    opened(monkeypatch, mac.libraries["Source"])
    photos_takes(monkeypatch, mac, {"one.heic": 1})
    result = runner.invoke(app, ["photos", "import", str(folder), "Source"])
    text = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Photos did not import 1 file it was given" in text and "broken.mpeg" in text.split("did not import")[1]
    assert "Imported 1 of 2 missing files; 0 errors, 1 not imported by Photos (listed above), 0 skipped" in text


def test_what_photos_had_already_is_not_missing(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "two.heic", LATER, size=300)
    opened(monkeypatch, mac.libraries["Source"])
    photos_takes(monkeypatch, mac, {"one.heic": 1, "two.heic": 1, "take": {"one.heic": 1}})  # two.heic it took for one it has: it is in the library
    result = runner.invoke(app, ["photos", "import", str(folder), "Source"])
    text = " ".join(result.output.split())
    assert result.exit_code == 0 and "did not import" not in text and "Imported 1 of 1 missing files; 0 errors, 0 skipped" in text


def test_a_list_can_be_imported_from_the_paths_it_names(mac, monkeypatch, tmp_path):
    original = make_file(tmp_path / "mac" / "one.heic")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,folder,/nas,,/nas/one.heic"])
    opened(monkeypatch, mac.libraries["Source"])
    result = import_found(listing, "--map", f"/nas={tmp_path}/mac")
    assert result.exit_code == 0 and "Imported 1 of 1 missing files" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(original)]]]


def test_the_photos_app_s_libraries_are_read_from_lsof_and_syndication_is_left_out(monkeypatch):
    monkeypatch.setenv("PATH", f"{FAKES}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LSOF", "/a/Photos Library.photoslibrary/database/Photos.sqlite\n/a/Photos Library.photoslibrary/database/Photos.sqlite-shm\n/b/Syndication.photoslibrary/database/Photos.sqlite\n/c/other.photoslibrary/database/Photos.sqlite")
    assert pp.libraries_open_in_photos() == [Path("/a/Photos Library.photoslibrary"), Path("/c/other.photoslibrary")]
    monkeypatch.setenv("FAKE_LSOF", "")
    assert pp.libraries_open_in_photos() == []


def test_the_import_script_avoids_applescript_s_own_words():
    script = (pp.APPLESCRIPTS / "import-photos.applescript").read_text()
    assert "skip check duplicates skipCheck" in script and "set skipCheck to false" in script and "set files" not in script and "set paths" not in script


# Progress ----------------------------------------------------------------------------------------------------------------

class Stream(io.StringIO):
    def __init__(self, terminal):
        super().__init__()
        self.terminal = terminal

    def isatty(self):
        return self.terminal


def test_progress_rewrites_one_line_on_a_terminal_and_is_throttled_elsewhere(monkeypatch):
    ticks = iter([100.0, 100.1, 101.0, 101.1, 130.0, 130.1])  # a real clock is large, so the first status is never too soon
    monkeypatch.setattr(progress_module.time, "monotonic", lambda: next(ticks))
    terminal = Stream(True)
    shown = progress_module.Progress(terminal)
    shown.update("first")   # written
    shown.update("second")  # a tenth of a second later: too soon
    shown.line("kept")      # wipes the status and keeps a line
    assert terminal.getvalue().startswith("\rfirst") and terminal.getvalue().endswith("kept\n") and "second" not in terminal.getvalue()
    log = Stream(False)
    quiet = progress_module.Progress(log, interval=15.0)
    quiet.update("a")  # first
    quiet.update("b")  # more than 15 s later
    quiet.update("c")  # a tenth of a second later: too soon
    assert log.getvalue() == "a\nb\n"


def test_durations_are_short():
    assert [progress_module.duration(s) for s in (0, 12, 59.6, 185, 3725)] == ["0s", "12s", "1m 00s", "3m 05s", "1h 02m"]


# The cache ---------------------------------------------------------------------------------------------------------------

def test_the_cache_keeps_values_and_says_when_and_ignores_what_it_cannot_use(tmp_path):
    cache = cache_module.Cache(tmp_path / "c" / "index.sqlite")
    assert cache.get("k") is None
    cache.put("k", {"a": [1, "two"]})
    value, saved = cache.get("k")
    assert value == {"a": [1, "two"]} and abs(saved - time.time()) < 60
    assert cache_module.Cache(tmp_path / "c" / "index.sqlite", read=False).get("k") is None  # a refresh does not use it
    cache.put("k", "newer")
    assert cache.get("k")[0] == "newer"
    assert cache_module.fingerprint("a", 1) != cache_module.fingerprint("a", 2)


def test_a_cache_that_cannot_be_used_is_only_an_empty_cache(tmp_path):
    (tmp_path / "file").write_text("x")
    broken = cache_module.Cache(tmp_path / "file" / "index.sqlite")  # a folder cannot be made below a file
    broken.put("k", 1)
    assert broken.get("k") is None
    damaged = tmp_path / "damaged.sqlite"
    damaged.write_bytes(b"not a database")
    cache = cache_module.Cache(damaged)
    cache.put("k", 1)
    assert cache.get("k") is None


def count_database_reads(monkeypatch):
    reads = []
    real = rs.sqlite3.connect
    monkeypatch.setattr(rs.sqlite3, "connect", lambda *args, **kwargs: (reads.append(args[0]) if str(args[0]).startswith("file:") else None) or real(*args, **kwargs))  # the cache's own file is not counted
    return reads


def test_a_library_database_is_read_again_only_when_it_changes(tmp_path, monkeypatch):
    library = other_library(tmp_path, [(WHEN, 500, "one.heic")])
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    reads = count_database_reads(monkeypatch)
    first = list(rs.database_originals(library, library, cache))
    assert len(first) == 1 and len(reads) == 1
    assert list(rs.database_originals(library, library, cache)) == first and len(reads) == 1  # from the cache
    database = library / "database" / "Photos.sqlite"
    later = database.stat().st_mtime + 10
    os.utime(database, (later, later))  # the database was written to
    list(rs.database_originals(library, library, cache))
    assert len(reads) == 2


def test_a_cached_library_is_found_under_the_path_it_is_read_from_now(tmp_path):
    library = other_library(tmp_path, [(WHEN, 500, "one.heic")])
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    list(rs.database_originals(library, library, cache))
    elsewhere = Path("/mounted/somewhere/other.photoslibrary")
    (name, taken, real, logical, fingerprint_of), = rs.database_originals(library, elsewhere, cache)
    assert real == library / "originals" / "A" / "UUID1.jpg" and logical == elsewhere / "originals" / "A" / "UUID1.jpg"


def run_folders(roots, tmp_path, cache, monkeypatch=None, snapshots="all"):
    source = rs.Folders(roots, tmp_path / "d.photoslibrary", snapshots, cache)
    source.index()
    return source


def count_walks(monkeypatch):
    walks = []
    real = rs.walk
    monkeypatch.setattr(rs, "walk", lambda root, *args, **kwargs: walks.append(root) or real(root, *args, **kwargs))
    return walks


def test_backup_folders_are_read_once_and_reused(tmp_path, monkeypatch):
    machine = backupdb(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    walks = count_walks(monkeypatch)
    first = run_folders([machine], tmp_path, cache)
    assert walks and sorted(first.index()) == ["p0.jpg", "p1.jpg", "p2.jpg", "p3.jpg"]
    walks.clear()
    said = io.StringIO()
    second = rs.Folders([machine], tmp_path / "d.photoslibrary", "all", cache)
    second.progress = progress_module.Progress(said)
    second.index()
    assert walks == []
    shown = said.getvalue()
    heading, result = shown.splitlines()  # a search like any other: what was searched, then what was in it
    assert heading == f"Searching {machine}" and result.startswith("  4 files (") and re.search(r"\) \[cached \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\]$", result)
    assert "Reusing" not in shown
    assert sorted(second.index()) == ["p0.jpg", "p1.jpg", "p2.jpg", "p3.jpg"]
    found = second.index()["p0.jpg"][0]
    assert found[1].name == "p0.jpg" and isinstance(found[1], Path) and found[2].parts[-1] == "p0.jpg"  # real and logical paths are Paths again


def test_a_new_snapshot_a_removed_one_or_another_setting_means_a_new_index(tmp_path, monkeypatch):
    machine = backupdb(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([machine], tmp_path, cache)
    walks = count_walks(monkeypatch)
    make_file(machine / "2019-06-01-000000" / "Pictures" / "new.jpg")
    assert "new.jpg" in run_folders([machine], tmp_path, cache).index() and walks  # a new snapshot
    walks.clear()
    run_folders([machine], tmp_path, cache)
    assert walks == []  # and now that one is saved
    shutil.rmtree(machine / "2018-06-01-000000")
    assert "p1.jpg" not in run_folders([machine], tmp_path, cache).index() and walks  # a removed snapshot
    walks.clear()
    run_folders([machine], tmp_path, cache, snapshots="ends")
    assert walks  # another snapshots setting reads what it needs


def test_a_snapshot_still_being_written_is_never_cached(tmp_path, monkeypatch):
    machine = backupdb(tmp_path)
    unfinished = machine / "2019-04-01-000000.inProgress" / "Pictures"
    make_file(unfinished / "partial.jpg")
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    walks = count_walks(monkeypatch)
    run_folders([unfinished], tmp_path, cache)
    run_folders([unfinished], tmp_path, cache)
    assert len(walks) == 2  # read both times


def test_ordinary_folders_are_read_every_time(tmp_path, monkeypatch):
    folder = tmp_path / "plain"
    make_file(folder / "one.jpg")
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    walks = count_walks(monkeypatch)
    run_folders([folder], tmp_path, cache)
    make_file(folder / "two.jpg")
    assert sorted(run_folders([folder], tmp_path, cache).index()) == ["one.jpg", "two.jpg"] and len(walks) == 2


def test_backups_and_other_folders_in_one_search_are_each_handled_their_own_way(tmp_path, monkeypatch):
    machine = backupdb(tmp_path)
    plain = tmp_path / "plain"
    make_file(plain / "one.jpg")
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([machine, plain], tmp_path, cache)
    walks = count_walks(monkeypatch)
    make_file(plain / "two.jpg")
    again = run_folders([machine, plain], tmp_path, cache)
    assert sorted(again.index()) == ["one.jpg", "p0.jpg", "p1.jpg", "p2.jpg", "p3.jpg", "two.jpg"]
    assert walks == [plain]  # only the plain folder was read


def test_libraries_that_could_not_be_read_are_remembered_with_the_backups(tmp_path):
    machine = tmp_path / "Backups.backupdb" / "Mac"
    snapshot = machine / "2018-01-01-000000" / "Pictures"
    hollow(snapshot, "empty", b"")
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    first = run_folders([machine], tmp_path, cache)
    again = rs.Folders([machine], tmp_path / "d.photoslibrary", "all", cache)
    again.index()
    assert first.unreadable == again.unreadable != [] and again.unreadable[0][1] == "empty database"


def test_refresh_reads_again_and_saves(mac, tmp_path, monkeypatch):
    placeholders(mac)
    machine = backupdb(tmp_path)
    make_file(machine / "2018-01-01-000000" / "Pictures" / "one.heic")
    walks = count_walks(monkeypatch)
    recover("--folders", str(machine), "--format", "csv")
    first = len(walks)
    recover("--folders", str(machine), "--format", "csv")
    assert len(walks) == first  # reused
    again = recover("--folders", str(machine), "--refresh", "--format", "csv")
    assert len(walks) > first and "Reusing" not in again.output
    walks_after = len(walks)
    assert "[cached 20" in recover("--folders", str(machine), "--format", "csv").output and len(walks) == walks_after


def test_a_cached_backup_and_a_folder_with_a_photos_library_in_one_search(mac, tmp_path):
    placeholders(mac)
    machine = backupdb(tmp_path)
    library = other_library(tmp_path, [(WHEN, 500, "one.heic")])
    options = ("--folders", str(machine), "--folders", str(tmp_path / "libraries"), "--format", "json")
    first = recover(*options)
    second = recover(*options)  # the backup now comes from the cache; the library is read after it
    assert second.exit_code == 0 and "Traceback" not in second.output
    assert json.loads(second.stdout) == json.loads(first.stdout)
    assert json.loads(second.stdout)[0]["library"] == str(library) and "[cached 20" in second.output


def test_each_path_given_is_one_search_with_one_result_line_cached_or_not(tmp_path):
    machine = tmp_path / "Backups.backupdb" / "Mac"
    other_library(machine / "2018-01-01-000000", [(WHEN, 500, "one.heic")], "inside", "Pictures")
    make_file(machine / "2018-06-01-000000" / "Pictures" / "two.jpg")
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    pattern = machine / "*" / "Pictures"
    plain = tmp_path / "plain"
    make_file(plain / "three.jpg")

    def lines(roots):
        said = io.StringIO()
        source = rs.Folders(roots, tmp_path / "d.photoslibrary", "all", cache)
        source.progress = progress_module.Progress(said)
        source.index()
        return said.getvalue().splitlines()

    for run in ("read", "cached"):
        shown = lines([pattern, plain])
        assert [line for line in shown if line.startswith("Searching")] == [f"Searching {pattern}", f"Searching {plain}"], run  # not one for each folder the pattern names
        result = shown[shown.index(f"Searching {pattern}") + 1]
        assert result.startswith("  2 files, 1 library (") and ("[cached " in result) == (run == "cached"), run  # and no "read" after libraries
        assert "read" not in result.replace("[cached", "")
    assert shown[-1].startswith("Indexed 3 files in ")  # the total over all the searches


def test_saved_times_are_iso_8601_without_a_zone():
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", rs.iso(1_700_000_000.4))


# The cache of ordinary folders ----------------------------------------------------------------------------------------

def count_listings(monkeypatch):
    listed = []
    real = rs.os.scandir
    monkeypatch.setattr(rs.os, "scandir", lambda path: listed.append(Path(path)) or real(path))
    return listed


def folder_tree(tmp_path):
    base = tmp_path / "pics"
    make_file(base / "one.jpg")
    make_file(base / "a" / "two.jpg")
    make_file(base / "a" / "b" / "three.jpg")
    make_file(base / "c" / "four.jpg")
    return base


def index_names(source) -> list:
    return sorted(source.index())


def test_an_unchanged_folder_is_not_listed_again(tmp_path, monkeypatch):
    base = folder_tree(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    listed = count_listings(monkeypatch)
    assert index_names(run_folders([base], tmp_path, cache)) == ["four.jpg", "one.jpg", "three.jpg", "two.jpg"]
    assert len(listed) == 4  # base, a, a/b, c
    listed.clear()
    again = run_folders([base], tmp_path, cache)
    assert index_names(again) == ["four.jpg", "one.jpg", "three.jpg", "two.jpg"] and listed == []
    found = again.index()["three.jpg"][0]
    assert found[1] == base / "a" / "b" / "three.jpg" and found[0] == unix(WHEN)  # the same file and capture time as before


def test_only_the_directories_that_changed_are_listed_again(tmp_path, monkeypatch):
    base = folder_tree(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([base], tmp_path, cache)
    listed = count_listings(monkeypatch)
    make_file(base / "a" / "b" / "five.jpg")  # a new file changes its directory, a/b, and nothing above it
    (base / "c" / "four.jpg").unlink()        # a removed one changes c
    (base / "new").mkdir()                    # a new directory changes the base
    make_file(base / "new" / "six.jpg")
    again = run_folders([base], tmp_path, cache)
    assert index_names(again) == ["five.jpg", "one.jpg", "six.jpg", "three.jpg", "two.jpg"]
    assert sorted(path.relative_to(base).as_posix() for path in listed) == [".", "a/b", "c", "new"]  # a was not listed


def test_what_is_said_about_a_folder_that_came_from_the_cache(tmp_path, monkeypatch):
    base = folder_tree(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([base], tmp_path, cache)
    make_file(base / "a" / "b" / "five.jpg")
    said = io.StringIO()
    again = rs.Folders([base], tmp_path / "d.photoslibrary", "all", cache)
    again.progress = progress_module.Progress(said)
    again.index()
    assert f"Searching {base}" in said.getvalue()
    assert "5 files (" in said.getvalue() and "[cached 20" in said.getvalue() and "; 1 of 4 folders read again]" in said.getvalue()
    quiet = io.StringIO()
    third = rs.Folders([base], tmp_path / "d.photoslibrary", "all", cache)
    third.progress = progress_module.Progress(quiet)
    third.index()
    assert "folders read again" not in quiet.getvalue() and "[cached 20" in quiet.getvalue()


def test_a_file_changed_in_place_is_not_noticed_until_a_refresh(tmp_path):
    base = folder_tree(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([base], tmp_path, cache)
    make_file(base / "one.jpg", "2019-01-01 00:00:00")  # the same file, written over: its folder does not change
    assert run_folders([base], tmp_path, cache).index()["one.jpg"][0][0] == unix(WHEN)
    refreshed = run_folders([base], tmp_path, cache_module.Cache(tmp_path / "c.sqlite", read=False))
    assert refreshed.index()["one.jpg"][0][0] == unix("2019-01-01 00:00:00")
    assert run_folders([base], tmp_path, cache).index()["one.jpg"][0][0] == unix("2019-01-01 00:00:00")  # and it was saved


def test_ordinary_folders_are_cached_separately_and_backups_are_not_listed_by_directory(tmp_path, monkeypatch):
    first, second = folder_tree(tmp_path), tmp_path / "other"
    make_file(second / "x.jpg")
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([first, second], tmp_path, cache)
    listed = count_listings(monkeypatch)
    run_folders([first, second], tmp_path, cache)
    assert listed == []
    machine = backupdb(tmp_path / "bk")
    run_folders([machine], tmp_path, cache)
    keys = [row[0] for row in cache.db().execute("select key from entries")]
    assert len(keys) == 3  # two ordinary folders and one group of backups


def test_a_folder_moved_aside_and_back_is_read_again_as_a_different_path(tmp_path, monkeypatch):
    base = folder_tree(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([base], tmp_path, cache)
    moved = tmp_path / "moved"
    base.rename(moved)
    listed = count_listings(monkeypatch)
    assert index_names(run_folders([moved], tmp_path, cache)) == ["four.jpg", "one.jpg", "three.jpg", "two.jpg"] and len(listed) == 4


def test_the_same_files_reached_by_two_cached_folders_are_still_indexed_once(tmp_path):
    base = folder_tree(tmp_path)
    cache = cache_module.Cache(tmp_path / "c.sqlite")
    run_folders([base, base / "a"], tmp_path, cache)
    again = run_folders([base, base / "a"], tmp_path, cache)
    assert len(again.index()["two.jpg"]) == 1


def test_the_cache_does_not_change_what_a_search_finds(mac, tmp_path):
    placeholders(mac)
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "deeper" / "two.heic", LATER)
    reports = [recover("--folders", str(folder), "--format", "json").stdout for _ in range(3)]
    assert reports[0] == reports[1] == reports[2] and [r["source"] for r in json.loads(reports[0])] == ["folder", "folder"]
    refreshed = recover("--folders", str(folder), "--refresh", "--format", "json")
    assert refreshed.stdout == reports[0] and "[cached" not in refreshed.output


def test_importing_from_a_list_with_nothing_to_search_is_a_plain_import(mac, monkeypatch, tmp_path):
    original = make_file(tmp_path / "mac" / "one.heic")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,folder,/nas,,/nas/one.heic", f"{LATER},two.heic,false,true,none,,,"])
    opened(monkeypatch, mac.libraries["Source"])
    imported = import_found(listing, "--map", f"/nas={tmp_path}/mac")
    assert imported.exit_code == 0 and "Imported 1 of 2 missing files; 0 errors, 1 skipped" in imported.output
    assert "[list only]" not in imported.output and without_timeouts(mac.calls("import-photos.applescript")) == [[[str(original)]]]
    report = import_found(listing, "--map", f"/nas={tmp_path}/mac", "--dry-run")
    assert "[dry run]" in report.output and "[list only]" not in report.output  # something is known, and --dry-run keeps it from being imported
    nothing = write_list(tmp_path / "n.csv", [f"{WHEN},one.heic,false,true,none,,,"])
    assert "[dry run]" not in import_found(nothing).output  # nothing known, nothing to import


def test_the_places_to_search_are_translated_like_the_paths_in_a_list(mac, tmp_path, monkeypatch):
    found = make_file(tmp_path / "mac" / "backups" / "2020" / "one.heic")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,false,none,,,"])
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_SEARCH", "folders=/nas/backups folders=/nas/*/2020")
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_MAPPINGS", f"/nas={tmp_path}/mac")
    result = recover("--list", str(listing), "--format", "csv", default=None)
    assert result.exit_code == 0 and rows_of(result)[0]["files"] == str(found)


def test_a_place_to_search_that_does_not_exist_here_is_an_error(mac, tmp_path):
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,false,,,,"])
    result = recover("--list", str(listing), "--folders", str(tmp_path / "gone"), default=None)
    assert result.exit_code != 0 and "does not exist" in result.output


def test_importing_a_list_searches_nothing(mac, tmp_path, monkeypatch):
    make_file(tmp_path / "mac" / "one.heic")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,false,folder,/nas,,/nas/one.heic"])
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_SEARCH", f"folders={tmp_path}/mac")
    monkeypatch.setattr(recover_module, "build_sources", lambda *a, **k: pytest.fail("nothing is searched"))
    result = import_found(listing, "--map", f"/nas={tmp_path}/mac", "--dry-run")
    assert result.exit_code == 0 and "Imported 0 of 1 missing files" in result.output


# Permission errors --------------------------------------------------------------------------------------------------------

needs_a_user = pytest.mark.skipif(os.geteuid() == 0, reason="root can read what is locked")


@pytest.fixture
def locked(tmp_path):
    """Makes paths unreadable (and restores them for the cleanup)."""
    paths = []

    def lock(path: Path) -> Path:
        path.chmod(0)
        paths.append(path)
        return path

    yield lock
    for path in paths:
        path.chmod(0o755)


@needs_a_user
def test_a_folder_that_cannot_be_listed_is_said_and_the_rest_is_searched(tmp_path, locked):
    make_file(tmp_path / "search" / "ok" / "one.heic")
    (tmp_path / "search" / "private").mkdir()
    locked(tmp_path / "search" / "private")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,"], header="date,name,hidden,shared,identifier")
    for _ in range(2):  # the second time the rest of the folder is cached, and the locked one is said again
        result = runner.invoke(app, ["photos", "find", str(listing), "--folders", str(tmp_path / "search"), "--format", "csv"])
        assert rows_of(result)[0]["source"] == "folder"
        assert "1 folder could not be searched (permission denied):" in result.output and str(tmp_path / "search" / "private") in result.output


@needs_a_user
def test_messages_attachments_that_cannot_be_read_are_an_error_naming_full_disk_access(tmp_path, locked, monkeypatch):
    folder = tmp_path / "Attachments"
    folder.mkdir()
    monkeypatch.setattr(rs, "messages_attachments", lambda: folder)  # Messages' own folder, which a Terminal without Full Disk Access cannot read
    locked(folder)
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,at_1"], header="date,name,hidden,shared,identifier")
    result = runner.invoke(app, ["photos", "find", str(listing), "--messages"])
    words = " ".join(result.output.replace("│", " ").split())  # the error is wrapped in a box
    assert result.exit_code != 0 and "permission denied" in words and "Full Disk Access" in words


@needs_a_user
def test_a_list_that_cannot_be_read_is_an_error_not_a_traceback(tmp_path, locked):
    listing = locked(write_list(tmp_path / "l.csv", [f"{WHEN},one.heic"], header="date,name"))
    for command in (["find", str(listing), "--folders", str(tmp_path)], ["import", str(listing), "Source", "--dry-run"]):
        result = runner.invoke(app, ["photos", *command])
        assert result.exit_code == 1 and "Cannot read" in result.output and "Traceback" not in result.output


@needs_a_user
def test_a_file_that_cannot_be_read_is_an_error_and_the_others_are_still_looked_at(tmp_path, locked):
    ok = make_file(tmp_path / "ok" / "one.heic")
    secret = make_file(tmp_path / "private" / "two.heic", LATER)
    locked(tmp_path / "private")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,folder,{tmp_path}/ok,,{ok}", f"{LATER},two.heic,false,true,folder,{tmp_path}/private,,{secret}"])
    result = import_found(listing, "--format", "csv", "--dry-run")
    assert result.exit_code == 1 and "1 file cannot be read (permission denied)" in result.output and str(secret) in result.output
    assert [r["source"] for r in rows_of(result)] == ["folder", "none"] and "1 error" in result.output


def test_a_place_with_wildcards_that_exists_as_written_is_not_translated(tmp_path, monkeypatch):
    """The settings are shared: on the machine the places were written for, the translations to another machine's paths must not apply."""
    make_file(tmp_path / "usb" / "Backups.backupdb" / "mac" / "2020" / "Pictures" / "one.heic")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},one.heic,false,true,"], header="date,name,hidden,shared,identifier")
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_SEARCH", f"folders='{tmp_path}/usb/Backups.backupdb/*/*/Pictures'")
    monkeypatch.setenv("APPLE_PHOTOS_RECOVER_MAPPINGS", f"{tmp_path}/usb=/Volumes/elsewhere")
    result = runner.invoke(app, ["photos", "find", str(listing), "--format", "csv"])
    assert result.exit_code == 0 and "matched no folder" not in result.output and rows_of(result)[0]["source"] == "folder"


def test_a_3g2_video_is_searched_for_by_name_and_time(tmp_path):
    make_file(tmp_path / "backup" / "clip.3g2")
    listing = write_list(tmp_path / "l.csv", [f"{WHEN},clip.3g2,false,false,"], header="date,name,hidden,shared,identifier")
    result = runner.invoke(app, ["photos", "find", str(listing), "--folders", str(tmp_path / "backup"), "--format", "csv"])
    assert rows_of(result)[0]["source"] == "folder"


def test_a_cached_directory_listing_keeps_each_files_size(tmp_path):
    make_file(tmp_path / "pics" / "a.jpg", size=321)
    make_file(tmp_path / "pics" / "sub" / "b.mov", LATER, size=77)
    remember = {}
    first = {entry.real.name: entry.status.st_size for entry in rs.walk(tmp_path / "pics", remember=remember) if not entry.is_directory}
    assert first == {"a.jpg": 321, "b.mov": 77}
    counts = {}
    cached = {entry.real.name: (entry.status.st_size, entry.status.st_mtime) for entry in rs.walk(tmp_path / "pics", listings=remember, remember={}, counts=counts) if not entry.is_directory}
    assert counts == {"reused": 2} and cached == {"a.jpg": (321, unix(WHEN)), "b.mov": (77, unix(LATER))}  # from the cache: the sizes are still there
    assert cache_module.VERSION >= 2  # an entry saved before sizes were kept is never used


def test_import_can_go_into_a_library_that_is_not_the_default_when_photos_has_it_open(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = found_folder(tmp_path)
    listing = found_list(tmp_path, "--folders", str(folder))
    opened(monkeypatch, mac.libraries["photos-2018"])
    result = import_found(listing, to="photos-2018")  # the default, Source, is not the one
    assert result.exit_code == 0 and "Importing 2 photos into photos-2018" in result.output and "Imported 2 of 2 missing files" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(folder / "one.heic"), str(folder / "two.heic")]]]


def test_import_into_another_library_refuses_while_photos_has_a_different_one_open(mac, monkeypatch, tmp_path):
    placeholders(mac)
    listing = found_list(tmp_path, "--folders", str(found_folder(tmp_path)))
    opened(monkeypatch, mac.libraries["Source"])  # the default is open, but the one asked for is not
    result = import_found(listing, to="photos-2018")
    words = " ".join(result.output.replace("│", " ").split())
    assert result.exit_code == 1 and "Photos did not open" in words and "photos-2018.photoslibrary" in words and "hold Option while starting Photos" in words
    assert without_timeouts(mac.calls("import-photos.applescript")) == []


def test_import_into_a_library_given_by_path_is_not_looked_up(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = found_folder(tmp_path)
    listing = found_list(tmp_path, "--folders", str(folder))
    opened(monkeypatch, mac.libraries["photos-2019"])
    result = import_found(listing, to=str(mac.libraries["photos-2019"]))
    assert result.exit_code == 0 and "Importing 2 photos into" in result.output and len(mac.calls("import-photos.applescript")) == 1


def test_import_needs_a_destination(mac, tmp_path):
    placeholders(mac)
    listing = found_list(tmp_path, "--folders", str(found_folder(tmp_path)))
    result = import_found(listing, to=None)
    assert result.exit_code == 2 and "Missing argument" in result.output



def test_import_of_a_list_that_says_nothing_about_originals_is_told_to_run_find_first(mac, tmp_path):
    listing = tmp_path / "diff.csv"
    listing.write_text("side,date,size,name\n<,2020-01-01 18:42:17,100,one.heic\n<,2020-01-02 18:42:17,100,two.heic\n")  # as `apple photos diff --format csv` writes it
    result = import_found(listing, to="photos-2018")
    words = " ".join(result.output.replace("│", " ").split())
    assert result.exit_code == 2 and "lists photos but not where their originals are" in words and "apple photos find" in words and f"found.csv" in words
    assert without_timeouts(mac.calls("import-photos.applescript")) == []
    missing = tmp_path / "missing.csv"
    missing.write_text("date,name,hidden,shared,identifier\n2020-01-01 18:42:17,one.heic,false,false,\n")  # as `apple photos missing` writes it
    assert import_found(missing).exit_code == 2


def test_import_of_a_list_whose_originals_were_all_searched_for_and_not_found_says_so(mac, tmp_path):
    listing = write_list(tmp_path / "found.csv", [f"{WHEN},one.heic,false,false,none,,,", f"{LATER},two.heic,false,false,none,,,"])  # find ran and found nothing
    result = import_found(listing)
    assert result.exit_code == 0 and "None of the 2 photos in" in result.output and "nothing to import" in result.output
    assert "Imported 0 of" not in result.output


def test_what_a_library_lacks_of_a_folder_is_imported_from_the_diff_of_the_two(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-01 10:00:00", 100, "a.jpg")])
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "sub" / "two.heic", LATER)
    make_file(folder / "a.jpg", "2018-03-01 10:00:00")  # the library has this one
    listing = tmp_path / "missing.csv"
    diffed = runner.invoke(app, ["photos", "diff", "Source", str(folder), "--only", "right", "--format", "csv"])
    listing.write_text(diffed.stdout)
    opened(monkeypatch, mac.libraries["photos-2018"])
    result = import_found(listing, to="photos-2018")
    assert result.exit_code == 0 and "Imported 2 of 2 missing files" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(folder / "one.heic"), str(folder / "sub" / "two.heic")]]]


def folder_with_a_library_photo(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-01 10:00:00", 100, "a.jpg")])
    folder = tmp_path / "backup"
    make_file(folder / "one.heic")
    make_file(folder / "sub" / "two.heic", LATER)
    make_file(folder / "a.jpg", "2018-03-01 10:00:00")  # the library has this one
    return folder


def test_import_from_a_folder_with_only_missing_imports_the_files_the_library_lacks(mac, monkeypatch, tmp_path):
    folder = folder_with_a_library_photo(mac, tmp_path)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(folder), "Source"])
    assert result.exit_code == 0 and "Imported 2 of 2 missing files" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(folder / "one.heic"), str(folder / "sub" / "two.heic")]]]


def test_import_from_a_folder_with_all_imports_every_file(mac, monkeypatch, tmp_path):
    folder = folder_with_a_library_photo(mac, tmp_path)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all"])
    assert result.exit_code == 0 and "Imported 3 of 3" in result.output


def test_import_from_a_folder_with_dry_run_changes_nothing(mac, tmp_path):
    folder = folder_with_a_library_photo(mac, tmp_path)
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run"])
    assert result.exit_code == 0 and "[dry run]" in result.output and without_timeouts(mac.calls("import-photos.applescript")) == []


def test_only_missing_judges_with_the_tolerances_and_strict_wants_exact(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-01 10:00:00", 100, "a.jpg")])
    folder = tmp_path / "backup"
    make_file(folder / "a.jpg", "2018-03-01 10:00:00", 101)
    loose = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run"])
    assert "Imported 0 of 0" in loose.output
    exact = runner.invoke(app, ["photos", "import", str(folder), "Source", "--diff-mode", "strict", "--dry-run"])
    assert "Imported 0 of 1" in exact.output and "[dry run]" in exact.output


def test_all_and_refresh_are_for_a_folder_and_a_bad_diff_mode_is_a_usage_error(mac, tmp_path):
    folder = tmp_path / "backup"
    make_file(folder / "a.jpg")
    listed = tmp_path / "x.csv"
    listed.write_text("date,name\n")
    for options, text in (
        ([str(listed), "Source", "--all"], "are for a folder"),
        ([str(listed), "Source", "--refresh"], "are for a folder"),
        ([str(listed), "Source", "--explain"], "are for a folder"),
        ([str(folder), "Source", "--diff-mode", "date-range=near"], "date-range="),
    ):
        result = runner.invoke(app, ["photos", "import", *options])
        assert result.exit_code == 2 and text in " ".join(result.output.replace("│", " ").split()), options


def test_import_asks_photos_to_open_the_library_and_waits_for_it(mac, monkeypatch, tmp_path):
    placeholders(mac)
    folder = found_folder(tmp_path)
    monkeypatch.setenv("FAKE_LSOF", "")
    asked = []
    monkeypatch.setattr(pp, "open_in_photos", lambda library: (asked.append(library), opened(monkeypatch, library)))
    result = import_found(found_list(tmp_path, "--folders", str(folder)))
    assert asked == [mac.libraries["Source"]] and "Opening" in result.output
    assert result.exit_code == 0 and "Imported 2 of 2" in result.output
    assert len(mac.calls("import-photos.applescript")) == 1 and mac.calls("quit-photos.applescript") == [[]]  # and closed again after


def test_a_library_photos_already_has_open_is_not_opened_again(mac, monkeypatch, tmp_path):
    placeholders(mac)
    asked = []
    monkeypatch.setattr(pp, "open_in_photos", lambda library: asked.append(library))
    opened(monkeypatch, mac.libraries["Source"])
    import_found(found_list(tmp_path, "--folders", str(found_folder(tmp_path))))
    assert asked == []
    assert mac.calls("quit-photos.applescript") == []  # it was the user's to keep open


def test_import_from_a_folder_reads_it_from_the_cache_until_refresh_reads_it_again(mac, tmp_path):
    folder = tmp_path / "backup"
    target = make_file(folder / "one.heic")
    options = ["photos", "import", str(folder), "Source", "--dry-run"]
    first = runner.invoke(app, options)
    assert "as cached" not in first.output
    stamp = target.stat().st_mtime
    target.write_bytes(b"x" * 250)  # written over in place: the folder's own time does not change
    os.utime(target, (stamp, stamp))
    assert "1 of 1 folders as cached" in runner.invoke(app, options).output
    assert "as cached" not in runner.invoke(app, [*options, "--refresh"]).output


def test_refresh_is_for_a_folder(mac, tmp_path):
    listed = tmp_path / "x.csv"
    listed.write_text("date,name\n")
    result = runner.invoke(app, ["photos", "import", str(listed), "Source", "--refresh", "--dry-run"])
    assert result.exit_code != 0 and "are for a folder" in " ".join(result.output.replace("│", " ").split())


def test_missing_lists_a_photo_once_however_its_copies_differ_under_the_diff_mode(mac):
    add_photos(mac.libraries["Source"], [
        (WHEN, 0, "one.heic", "shared"), ("2018-03-05 11:00:00", 0, "ONE.heic", "shared"),  # an hour later, another case
        (LATER, 0, "one.heic", "shared"),  # a day on: another photo
        (WHEN, 0, "two.heic", "shared"),
    ])
    result = missing("--format", "csv")
    assert [(r["date"], r["name"]) for r in rows_of(result)] == [(WHEN, "one.heic"), (WHEN, "two.heic"), (LATER, "one.heic")]
    assert "3 missing files (1 left out as the same photo as another" in result.output
    exact = missing("--format", "csv", "--diff-mode", "strict")
    assert len(rows_of(exact)) == 4 and "left out" not in exact.output
    assert len(rows_of(missing("--format", "csv", "--diff-mode", "date-range=within=3d"))) == 2  # the day on is the same photo too


def test_missing_keeps_a_shared_photo_s_messages_identifier_when_it_leaves_out_its_copy(mac):
    add_photos(mac.libraries["Source"], [(WHEN, 0, "one.heic", "shared"), ("2018-03-05 10:30:00", 0, "one.heic", "shared")])
    kept = rows_of(missing("--format", "csv"))
    assert len(kept) == 1 and kept[0]["identifier"]


def test_import_from_a_folder_takes_one_of_the_files_that_are_the_same_photo_under_the_diff_mode(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-01 10:00:00", 100, "other.jpg")])
    folder = tmp_path / "backup"
    make_file(folder / "IMAG0044.JPG")
    make_file(folder / "IMAG0044_ASLNFDmSOi1j8HVs5UVlqKvxeRlA.JPG")  # a copy a service gave a longer name
    make_file(folder / "IMAG0047.JPG", LATER)
    both = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run"])
    assert "Imported 0 of 3" in both.output  # these names differ, so by default they are three photos
    mode = "filename=ignore"  # the date and size of the pair agree
    for options in (["--all"], []):
        result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--diff-mode", mode, "--dry-run", *options])
        assert "Imported 0 of 2" in result.output and "1 left out as the same photo as another" in result.output, options
        assert "ASLN" not in result.stdout and "IMAG0044.JPG" in result.stdout
    opened(monkeypatch, mac.libraries["Source"])
    runner.invoke(app, ["photos", "import", str(folder), "Source", "--diff-mode", mode])
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(folder / "IMAG0044.JPG"), str(folder / "IMAG0047.JPG")]]]


def test_explain_says_why_a_file_is_not_matched_in_the_library(mac):
    add_photos(mac.libraries["Source"], [("2018-03-05 10:00:00", 100, "IMAG0044.JPG")])
    folder = mac.libraries["Source"].parent / "backup"
    make_file(folder / "IMAG0044_copy.JPG")  # the same date and size, another name
    make_file(folder / "IMAG0044.JPG", "2018-03-05 10:00:00", 500)  # the same name, a different size
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--explain", "--dry-run"])
    words = result.output
    assert "Why 2 photos did not match a photo of Source" in words
    assert "IMAG0044_copy.JPG" in words and "differs: name" in words and "within the mode: date the same, size the same" in words and "may call this a duplicate" in words
    assert "differs: size by +400 bytes (+80.0%)" in words and "within the mode: date the same" in words


def test_explain_does_not_call_it_a_duplicate_when_the_date_is_only_within_the_tolerance(mac):
    add_photos(mac.libraries["Source"], [("2018-03-05 10:00:36", 100, "IMAG0043.JPG")])
    folder = mac.libraries["Source"].parent / "backup"
    make_file(folder / "IMAG0044.JPG", "2018-03-05 10:00:00")  # the next shot, 36 seconds on, with the same size
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--explain", "--dry-run"])
    assert "closest: IMAG0043.JPG" in result.output and "differs: name" in result.output
    assert "within the mode: date by -36s, size the same" in result.output and "duplicate" not in result.output


def test_explain_is_not_for_all(mac, tmp_path):
    folder = tmp_path / "backup"
    make_file(folder / "a.jpg")
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all", "--explain", "--dry-run"])
    assert result.exit_code == 2 and "--explain, --ignore-trash and --prefer are about the files the destination lacks, which --all does not work out" in " ".join(result.output.replace("│", " ").split())


def test_diff_and_copy_explain_too(mac, tmp_path):
    add_photos(mac.libraries["Source"], [("2018-03-05 10:00:00", 100, "a.jpg"), ("2018-03-06 10:00:00", 100, "b.jpg")])
    add_photos(mac.libraries["photos-2018"], [("2018-03-05 10:00:00", 100, "a_copy.jpg")])
    diffed = runner.invoke(app, ["photos", "diff", "Source", "photos-2018", "--explain"])
    assert "did not match a photo of photos-2018" in diffed.output and "closest: a_copy.jpg" in diffed.output and "did not match a photo of Source" in diffed.output
    copied = runner.invoke(app, ["photos", "copy", "Source", "photos-2018", "--explain", "--dry-run"])
    assert "Why 2 photos did not match a photo of photos-2018" in copied.output and "closest: a_copy.jpg" in copied.output
    plain = runner.invoke(app, ["photos", "copy", "Source", "photos-2018", "--all", "--explain", "--dry-run"])
    assert plain.exit_code == 2


def test_explain_is_of_the_files_left_after_the_ones_that_are_the_same_photo_are_left_out(mac):
    add_photos(mac.libraries["Source"], [("2018-03-05 10:00:36", 100, "IMAG0043.JPG")])
    folder = mac.libraries["Source"].parent / "backup"
    make_file(folder / "IMAG0044.JPG", "2018-03-05 10:00:00")
    make_file(folder / "IMAG0044_ASLNFDmS.JPG", "2018-03-05 10:00:00")  # a copy under a longer name
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--explain", "--dry-run", "--diff-mode", "filename=ignore,date-range=within=5s"])
    assert "1 left out as the same photo as another" in result.output
    assert "Why 1 photo did not match" in result.output and "ASLN" not in result.output.split("Why 1 photo")[1].split("date  ")[0]


def explained(mac, in_library, files, *options):
    add_photos(mac.libraries["Source"], in_library)
    folder = mac.libraries["Source"].parent / "backup"
    for name, when, size in files:
        make_file(folder / name, when, size)
    return runner.invoke(app, ["photos", "import", str(folder), "Source", "--explain", "--dry-run", *options]).output


def test_explain_prefers_the_photo_of_the_same_name_to_a_neighbour_that_is_nearer(mac):
    output = explained(mac, [("2018-03-05 10:00:36", 100, "IMAG0043.JPG"), ("2018-03-20 09:00:00", 700, "IMAG0044.JPG")], [("IMAG0044.JPG", "2018-03-05 10:00:00", 100)])
    assert "closest: IMAG0044.JPG  2018-03-20 09:00:00  700" in output
    assert "differs: date by -14d 23h, size by -600 bytes (-85.7%)" in output and "IMAG0043" not in output
    assert "no photo of that name" not in output


def test_explain_says_when_the_library_has_no_photo_of_that_name(mac):
    output = explained(mac, [("2018-03-05 10:00:36", 100, "IMAG0043.JPG")], [("IMAG0044.JPG", "2018-03-05 10:00:00", 100)])
    assert "no photo of that name in Source" in output


def test_explain_shows_what_is_in_recently_deleted(mac):
    output = explained(mac, [("2018-03-05 10:00:36", 100, "IMAG0043.JPG"), ("2018-03-05 10:00:00", 100, "IMAG0044.JPG", "trashed")], [("IMAG0044.JPG", "2018-03-05 10:00:00", 100)], "--ignore-trash")
    assert "in Recently Deleted: IMAG0044.JPG  2018-03-05 10:00:00  100  (differs: nothing the mode looks at: Photos may count this one)" in output
    assert "no photo of that name in Source" in output  # the live library has none: only the trash does


def test_what_the_destination_holds_in_recently_deleted_is_not_listed_unless_ignore_trash(mac):
    in_library = [("2018-03-05 10:00:36", 100, "IMAG0043.JPG"), ("2018-03-05 10:00:00", 100, "IMAG0044.JPG", "trashed")]
    files = [("IMAG0044.JPG", "2018-03-05 10:00:00", 100), ("IMAG0045.JPG", "2018-03-06 10:00:00", 100)]
    output = explained(mac, in_library, files)
    assert "1 left out as the destination has them in Recently Deleted" in output and "Imported 0 of 1" in output
    listed = explained(mac, in_library, [], "--ignore-trash")
    assert "Imported 0 of 2" in listed and "left out" not in listed


def test_copy_leaves_out_what_the_destination_has_in_recently_deleted(mac):
    add_photos(mac.libraries["Source"], [("2018-03-05 10:00:00", 100, "a.jpg"), ("2018-03-06 10:00:00", 100, "b.jpg")])
    add_photos(mac.libraries["photos-2018"], [("2018-03-05 10:00:00", 100, "a.jpg", "trashed")])
    args = ["photos", "copy", "Source", "photos-2018", "--dry-run"]
    default = runner.invoke(app, args)
    assert "would copy 1 photos of Source that it lacks" in default.output and "1 left out as the destination has them in Recently Deleted" in default.output
    assert "would copy 2 photos" in runner.invoke(app, [*args, "--ignore-trash"]).output
    assert runner.invoke(app, ["photos", "copy", "Source", "photos-2018", "--all", "--ignore-trash", "--dry-run"]).exit_code == 2


def test_explain_gives_the_sign_of_a_date_and_a_size_that_are_within_the_mode(mac):
    add_photos(mac.libraries["Source"], [("2018-03-05 10:00:00", 1000, "IMAG0043.JPG")])
    folder = mac.libraries["Source"].parent / "backup"
    make_file(folder / "IMAG0044.JPG", "2018-03-05 11:00:00", size=1005)  # an hour later and 5 bytes larger, and under another name
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--explain", "--dry-run"])
    assert "within the mode: date by +1h, size by +5 bytes" in result.output


def test_import_says_when_the_folder_or_list_does_not_exist(mac, tmp_path):
    for options in ([], ["--all"], ["--refresh"]):
        result = runner.invoke(app, ["photos", "import", str(tmp_path / "nowhere"), "Source", *options])
        assert result.exit_code == 2 and "does not exist: give a folder of photos and videos (or a pattern for folders), or a list" in " ".join(result.output.replace("│", " ").split())  # the error box wraps
        assert "are for a folder" not in result.output


def year_folders(tmp_path):
    """by-date style folders: 2014 and 2015 each with a photo of its own, and 2016, which a pattern for 201[45] leaves out."""
    for year, name, when in (("2014", "one.heic", "2014-05-05 10:00:00"), ("2015", "two.heic", "2015-05-05 10:00:00"), ("2016", "three.heic", "2016-05-05 10:00:00")):
        make_file(tmp_path / "by-date" / year / "06" / name, when)
    return tmp_path / "by-date"


def test_import_takes_a_pattern_for_folders_and_reads_the_folders_it_matches_together(mac, monkeypatch, tmp_path):
    root = year_folders(tmp_path)
    add_photos(mac.libraries["Source"], [])
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(root / "201[45]"), "Source"])  # a pattern the shell did not expand
    assert result.exit_code == 0 and "Imported 2 of 2 missing files" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(root / "2014" / "06" / "one.heic")]], [[str(root / "2015" / "06" / "two.heic")]]]  # a folder at a time
    deeper = runner.invoke(app, ["photos", "import", str(root / "**" / "06"), "Source", "--dry-run"])
    assert "Imported 0 of 3 missing files" in deeper.output  # ** reaches every month folder


def test_import_takes_several_folders_as_a_shell_expands_a_pattern(mac, monkeypatch, tmp_path):
    root = year_folders(tmp_path)
    add_photos(mac.libraries["Source"], [])
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(root / "2014"), str(root / "2016"), "Source"])
    assert result.exit_code == 0 and "Imported 2 of 2 missing files" in result.output
    assert without_timeouts(mac.calls("import-photos.applescript")) == [[[str(root / "2014" / "06" / "one.heic")]], [[str(root / "2016" / "06" / "three.heic")]]]
    from apple.photos import folder_photos
    read = []
    real = folder_photos.folder_photos
    monkeypatch.setattr(folder_photos, "folder_photos", lambda folder, *args, **kwargs: read.append(folder.name) or real(folder, *args, **kwargs))
    once = runner.invoke(app, ["photos", "import", str(root / "2014"), str(root / "201*"), "Source", "--dry-run"])
    assert "Imported 0 of 3 missing files" in once.output and sorted(read) == ["2014", "2015", "2016"]  # 2014 matched twice and is read once


def test_the_folders_of_a_pattern_are_one_source_for_what_the_library_has_and_for_copies(mac, tmp_path):
    root = year_folders(tmp_path)
    add_photos(mac.libraries["Source"], [("2015-05-05 10:00:00", 100, "two.heic")])
    make_file(root / "2016" / "07" / "two.heic", "2015-05-05 10:00:00")  # the same photo in another folder
    result = runner.invoke(app, ["photos", "import", str(root / "201*"), "Source", "--dry-run"])
    assert "Imported 0 of 2 missing files" in result.output  # one and three; the two the library has, in either folder, are left out
    assert "two.heic" not in result.stdout


def test_a_pattern_that_matches_no_folder_or_a_list_among_folders_is_a_usage_error(mac, tmp_path):
    root = year_folders(tmp_path)
    none = runner.invoke(app, ["photos", "import", str(root / "19*"), "Source"])
    assert none.exit_code == 2 and "matches no folder" in " ".join(none.output.replace("│", " ").split())
    listed = tmp_path / "found.csv"
    listed.write_text("date,name\n")
    mixed = runner.invoke(app, ["photos", "import", str(root / "2014"), str(listed), "Source"])
    assert mixed.exit_code == 2 and "a list is imported on its own" in " ".join(mixed.output.replace("│", " ").split())
    only_files = runner.invoke(app, ["photos", "import", str(root / "2014" / "06" / "*.heic"), "Source"])
    assert only_files.exit_code == 2 and "matches no folder" in " ".join(only_files.output.replace("│", " ").split())  # files are not folders


def test_a_folder_named_with_brackets_is_a_folder_and_not_a_pattern(mac, tmp_path):
    add_photos(mac.libraries["Source"], [])
    odd = tmp_path / "photos [2014]"
    make_file(odd / "one.heic", "2014-05-05 10:00:00")
    result = runner.invoke(app, ["photos", "import", str(odd), "Source", "--dry-run"])
    assert result.exit_code == 0 and "Imported 0 of 1 missing files" in result.output


def test_a_pattern_that_matches_a_folder_and_the_folders_below_it_reads_the_tree_once_whatever_its_depth(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [])
    deep = tmp_path / "tree" / "a" / "b" / "c" / "d"
    make_file(deep / "deep.heic", "2014-05-05 10:00:00")
    make_file(tmp_path / "tree" / "top.heic", "2014-05-06 10:00:00")
    from apple.photos import folder_photos
    read = []
    real = folder_photos.folder_photos
    monkeypatch.setattr(folder_photos, "folder_photos", lambda folder, *args, **kwargs: read.append(folder) or real(folder, *args, **kwargs))
    result = runner.invoke(app, ["photos", "import", str(tmp_path / "tree" / "**"), "Source", "--dry-run"])
    assert "Imported 0 of 2 missing files" in result.output and read == [tmp_path / "tree"]  # the files five levels down too, and the tree once
    both = runner.invoke(app, ["photos", "import", str(tmp_path / "tree" / "a" / "**"), str(tmp_path / "tree"), "Source", "--dry-run"])
    assert "Imported 0 of 2 missing files" in both.output and read[1:] == [tmp_path / "tree"]


def many_files(tmp_path, count):
    folder = tmp_path / "batch-backup"
    for number in range(count):
        make_file(folder / f"IMG_{number:04d}.heic", f"2014-05-05 10:{number // 60:02d}:{number % 60:02d}")
    return folder


@pytest.fixture
def settled(monkeypatch):
    """Photos settles at once, and the waits for it are counted."""
    waits = []
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda library, *args: waits.append(library) or True)
    return waits


def test_a_folder_is_imported_in_batches_with_a_wait_for_the_library_to_settle_between_them(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = many_files(tmp_path, 5)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "2"])
    assert result.exit_code == 0 and "Imported 5 of 5 missing files; 0 errors, 0 skipped" in result.output
    calls = [[Path(path).name for path in call[0]] for call in mac.calls("import-photos.applescript")]
    assert calls == [["IMG_0000.heic", "IMG_0001.heic"], ["IMG_0002.heic", "IMG_0003.heic"], ["IMG_0004.heic"]]
    assert len(settled) == 2  # after the first and the second, not after the last
    assert "in 3 batches of at most 2" in result.output and "Batch 2 of 3: Photos imported 2 of 2 (4 of 5 photos so far)" in result.output


def test_batching_is_the_default_at_five_hundred_and_zero_is_one_go(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    helped = runner.invoke(app, ["photos", "import", "--help"])
    assert recover_module.BATCH_SIZE == "500" and "[default: 500]" in " ".join(helped.output.replace("│", " ").split())
    folder = many_files(tmp_path, 4)
    opened(monkeypatch, mac.libraries["Source"])
    once = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "0"])
    assert [len(call[0]) for call in mac.calls("import-photos.applescript")] == [4] and "batches" not in once.output and settled == []
    del settled[:]
    default = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all"])  # four files are well under 500: one batch, no wait
    assert [len(call[0]) for call in mac.calls("import-photos.applescript")][1:] == [4] and settled == []


def test_a_dry_run_says_how_many_batches_there_would_be(mac, tmp_path):
    add_photos(mac.libraries["Source"], [])
    folder = many_files(tmp_path, 5)
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run", "--batch-size", "2"])
    assert "Would import 5 photos in 3 batches of at most 2 photos, waiting for the library to settle after each [dry run]" in result.output
    assert "batches" not in runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run"]).output


def test_a_batch_photos_fails_stops_the_run_and_says_the_earlier_ones_are_in(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = many_files(tmp_path, 5)
    opened(monkeypatch, mac.libraries["Source"])
    real = recover_module.import_files
    calls = []

    def import_files(found, force=False, timeout=None):
        calls.append(len(found))
        if len(calls) == 2:
            raise pp.PowerPhotosError("Photos stopped")
        return real(found, force, timeout)

    monkeypatch.setattr(recover_module, "import_files", import_files)
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "2"])
    assert calls == [2, 2] and result.exit_code == 1
    assert "Photos failed to import: Photos stopped Stopped with 3 photos not imported; the batches before it are in the library" in " ".join(result.output.split())
    assert "Imported 2 of 5 missing files; 3 errors, 0 skipped" in result.output


def test_a_batch_that_never_settles_is_said_and_the_next_one_goes_anyway(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [])
    folder = many_files(tmp_path, 3)
    opened(monkeypatch, mac.libraries["Source"])
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda library, *args: False)
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "2"])
    assert result.exit_code == 0 and "The library was still changing after 5 minutes; going on with the next batch." in result.output
    assert [len(call[0]) for call in mac.calls("import-photos.applescript")] == [2, 1]


def test_the_library_is_settled_when_its_database_has_stayed_as_it_was(monkeypatch, tmp_path):
    changes = iter([("a",), ("b",), ("c",), ("c",), ("c",), ("c",)])
    monkeypatch.setattr(recover_module, "database_signature", lambda library: next(changes))
    clock = {"now": 0.0}
    monkeypatch.setattr(recover_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(recover_module.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    monkeypatch.setattr(recover_module, "SETTLE_QUIET_SECONDS", 4.0)
    monkeypatch.setattr(recover_module, "SETTLE_POLL_SECONDS", 2.0)
    assert recover_module.wait_until_settled(tmp_path) is True and clock["now"] == 8.0  # quiet from the third look (at 4) for four seconds
    always = iter(range(1000))
    monkeypatch.setattr(recover_module, "database_signature", lambda library: (next(always),))
    assert recover_module.wait_until_settled(tmp_path, 1 / 3) is False  # twenty seconds


def test_batches_of_splits_in_order_and_no_limit_is_one_batch():
    from apple.photos.recover_sources import Found
    items = [Found("folder", [f"/{n}"], size) for n, size in enumerate((5, 5, 5, 5, 5))]
    sizes = lambda runs: [[found.files[0][1:] for found in run] for run in runs]  # noqa: E731
    assert sizes(recover_module.batches_of(items, recover_module.BatchLimit(photos=2))) == [["0", "1"], ["2", "3"], ["4"]]
    assert len(recover_module.batches_of(items, recover_module.BatchLimit())) == 1 and recover_module.batches_of([], recover_module.BatchLimit(photos=2)) == []
    assert sizes(recover_module.batches_of(items, recover_module.BatchLimit(bytes=12))) == [["0", "1"], ["2", "3"], ["4"]]  # two fit in 12 bytes, three do not
    mixed = [Found("folder", [f"/{n}"], size) for n, size in enumerate((3, 30, 3, 3))]
    assert sizes(recover_module.batches_of(mixed, recover_module.BatchLimit(bytes=10))) == [["0"], ["1"], ["2", "3"]]  # a photo over the size is a batch of its own
    both = recover_module.BatchLimit(photos=1, bytes=100)
    assert len(recover_module.batches_of(items, both)) == 5


def importing_updates_the_library(monkeypatch, mac, fail_on=None):
    """The fake Photos imports nothing, so put the files it is given into the library's database, as Photos would; the calls are kept."""
    calls = []

    def import_files(found, force=False, timeout=None):
        calls.append([item.files[0] for item in found])
        if fail_on is not None and len(calls) == fail_on:
            raise pp.PowerPhotosError("Photos stopped")
        held = pp.library_photos(mac.libraries["Source"])
        have = [(key[0], int(key[1]), key[2]) for key in held.visible.elements()]
        for item in found:
            status = os.stat(item.files[0])
            when = datetime.fromtimestamp(int(status.st_mtime), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            have.append((when, status.st_size, Path(item.files[0]).name))
        add_photos(mac.libraries["Source"], have)
        return len(found)

    monkeypatch.setattr(recover_module, "import_files", import_files)
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda library, *args: True)
    return calls


def test_a_photo_two_folders_share_is_imported_from_the_first_and_found_in_the_library_for_the_second(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [])
    one, two = tmp_path / "one", tmp_path / "two"
    make_file(one / "shared.heic", "2014-05-05 10:00:00")
    make_file(two / "shared.heic", "2014-05-05 10:00:00")
    make_file(two / "own.heic", "2014-05-06 10:00:00")
    calls = importing_updates_the_library(monkeypatch, mac)
    waits = []
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda library, *args: waits.append(library) or True)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(one), str(two), "Source"])
    assert result.exit_code == 0, result.output
    assert calls == [[str(one / "shared.heic")], [str(two / "own.heic")]] and len(waits) == 1  # the library settled before the second folder was judged against it
    assert "Folder 1 of 2" in result.output and "Folder 2 of 2" in result.output and "Imported 2 of 2 missing files; 0 errors, 0 skipped" in result.output


def test_photos_is_opened_once_for_all_the_folders_and_put_away_once(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [])
    one, two = tmp_path / "one", tmp_path / "two"
    make_file(one / "a.heic", "2014-05-05 10:00:00")
    make_file(two / "b.heic", "2014-05-06 10:00:00")
    importing_updates_the_library(monkeypatch, mac)
    asked, quit_calls = [], []
    monkeypatch.setattr(pp, "open_in_photos", lambda library: (asked.append(library), opened(monkeypatch, library)))
    monkeypatch.setattr(pp, "quit_photos", lambda: quit_calls.append(1))
    result = runner.invoke(app, ["photos", "import", str(one), str(two), "Source"])
    assert result.exit_code == 0 and len(asked) == 1 and len(quit_calls) == 1


def test_a_folder_that_fails_stops_the_run_and_names_the_folders_not_reached(mac, monkeypatch, tmp_path):
    add_photos(mac.libraries["Source"], [])
    one, two = tmp_path / "one", tmp_path / "two"
    make_file(one / "a.heic", "2014-05-05 10:00:00")
    make_file(two / "b.heic", "2014-05-06 10:00:00")
    calls = importing_updates_the_library(monkeypatch, mac, fail_on=1)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(one), str(two), "Source"])
    assert result.exit_code == 1 and len(calls) == 1 and f"Stopped after folder 1 of 2, which had errors; not reached: {two}" in result.output


def test_a_file_that_is_gone_when_its_batch_is_reached_is_an_error_for_that_file_only(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = many_files(tmp_path, 3)
    opened(monkeypatch, mac.libraries["Source"])
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda library, *args: (folder / "IMG_0001.heic").unlink(missing_ok=True) or True)  # between the first batch and the second
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "1"])
    assert result.exit_code == 1 and "1 file not there to import when batch 2 was reached:" in result.output and "IMG_0001.heic" in result.output
    assert [[Path(path).name for path in call[0]] for call in mac.calls("import-photos.applescript")] == [["IMG_0000.heic"], ["IMG_0002.heic"]]
    assert "Imported 2 of 3 missing files; 1 error, 0 skipped" in result.output


def test_csv_for_several_folders_is_one_table(mac, tmp_path):
    add_photos(mac.libraries["Source"], [])
    one, two = tmp_path / "one", tmp_path / "two"
    make_file(one / "a.heic", "2014-05-05 10:00:00")
    make_file(two / "b.heic", "2014-05-06 10:00:00")
    result = runner.invoke(app, ["photos", "import", str(one), str(two), "Source", "--dry-run", "--format", "csv"])
    lines = result.stdout.splitlines()
    assert lines[0].startswith("date,size,name") and len(lines) == 3 and sum(1 for line in lines if line.startswith("date,")) == 1


def pattern_tree(tmp_path):
    for folder in ("a/b/c", "a/bb", "ab/c", "x/y/c", ".hidden/c", "a/.dot/c"):
        (tmp_path / "tree" / folder).mkdir(parents=True)
    (tmp_path / "tree" / "a" / "file.txt").write_text("x")
    (tmp_path / "tree" / "c").write_text("a file named like a folder")
    return tmp_path / "tree"


def test_a_pattern_for_folders_matches_as_a_shell_pattern_does_and_only_folders(tmp_path):
    import glob as globbing
    root = pattern_tree(tmp_path)
    for pattern in ("*", "a*", "a*/b*", "*/c", "a/b/c", "[ax]*/*", "?", "*/*/c", "**/c", "**/b*", "a/**/c", ".*/c", "a/*"):
        wanted = sorted(Path(found) for found in globbing.glob(str(root / pattern), recursive=True) if Path(found).is_dir())
        assert sorted(set(recover_module.folders_matching(str(root / pattern)))) == wanted, pattern


def test_a_trailing_double_star_is_the_folder_itself_and_no_file_is_looked_at(tmp_path, monkeypatch):
    import glob as globbing
    root = pattern_tree(tmp_path)
    monkeypatch.setattr(globbing, "glob", lambda *args, **kwargs: pytest.fail("the tree was globbed"))
    looked = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda folder: looked.append(Path(folder)) or real(folder))
    assert recover_module.folders_matching(str(root / "**")) == [root] and recover_module.folders_matching(str(root / "a" / "**" / "**")) == [root / "a"]
    assert looked == []  # nothing was listed: no walk at all
    assert recover_module.folders_matching(str(root / "*" / "**")) == [root / "a", root / "ab", root / "x"]


def test_a_pattern_says_it_is_being_expanded_and_what_it_matched(mac, tmp_path):
    add_photos(mac.libraries["Source"], [])
    root = year_folders(tmp_path)
    result = runner.invoke(app, ["photos", "import", str(root / "201*"), "Source", "--dry-run"])
    assert f"Expanding {root}/201* ..." in result.output and f"{root}/201* matches 3 folders" in result.output
    plain = runner.invoke(app, ["photos", "import", str(root / "2014"), "Source", "--dry-run"])
    assert "Expanding" not in plain.output


def test_the_wait_for_the_library_says_it_is_waiting_and_how_long_it_has_been(tmp_path, monkeypatch):
    always = iter(range(10000))
    monkeypatch.setattr(recover_module, "database_signature", lambda library: (next(always),))
    clock = {"now": 0.0}
    monkeypatch.setattr(recover_module.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(recover_module.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    said = []
    assert recover_module.wait_until_settled(tmp_path, 3, said.append) is False
    assert said[0].startswith("Waiting for the library to settle (up to 3 minutes") and said[1:] == [
        "  the library is still changing (1 of 3 minutes)", "  the library is still changing (2 of 3 minutes)", "  the library is still changing (3 of 3 minutes)"]


def test_no_wait_at_all_when_the_timeout_is_zero_and_the_option_reaches_the_wait(mac, monkeypatch, tmp_path):
    assert recover_module.wait_until_settled(tmp_path, 0) is True
    add_photos(mac.libraries["Source"], [])
    folder = many_files(tmp_path, 3)
    opened(monkeypatch, mac.libraries["Source"])
    asked = []
    monkeypatch.setattr(recover_module, "wait_until_settled", lambda library, minutes, say: asked.append(minutes) or True)
    runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "1", "--settle-timeout", "0.5"])
    assert asked == [0.5, 0.5]
    del asked[:]
    runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "1", "--all"])
    assert asked == [5.0, 5.0]  # the default


def test_the_batch_size_is_a_number_of_photos_or_a_size(mac):
    assert recover_module.parse_batch_size("500") == recover_module.BatchLimit(photos=500)
    assert recover_module.parse_batch_size(" 20GB ") == recover_module.BatchLimit(bytes=20 * 10**9)
    assert recover_module.parse_batch_size("1.5 tb") == recover_module.BatchLimit(bytes=15 * 10**11) and recover_module.parse_batch_size("0") == recover_module.BatchLimit()
    assert str(recover_module.BatchLimit(photos=500)) == "500 photos" and str(recover_module.BatchLimit(bytes=20 * 10**9)) == "20.0 GB"
    for bad in ("many", "-5", "20 gigs"):
        result = runner.invoke(app, ["photos", "import", "x", "Source", "--batch-size", bad])
        assert result.exit_code == 2 and "is not a number of photos, such as 500, or a size, such as 20GB" in " ".join(result.output.replace("│", " ").split()), bad


def test_a_folder_is_imported_in_batches_of_a_size(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "sized"
    for number, size in enumerate((100, 100, 100, 100, 100)):
        make_file(folder / f"IMG_{number:04d}.heic", f"2014-05-05 10:00:{number:02d}", size)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "250B"])
    assert result.exit_code == 0, result.output
    assert [len(call[0]) for call in mac.calls("import-photos.applescript")] == [2, 2, 1] and "in 3 batches of at most 250 B" in result.output
    dry = runner.invoke(app, ["photos", "import", str(folder), "Source", "--dry-run", "--batch-size", "300B"])
    assert "Would import 5 photos in 2 batches of at most 300 B" in dry.output


def test_a_batch_photos_does_not_finish_is_retried_in_halves_and_the_photo_it_cannot_import_is_skipped(monkeypatch):
    from apple.photos.recover_sources import Found
    found = [Found("folder", [f"/x/IMG_{number}.heic"], 1) for number in range(5)]
    tried, reopened = [], []

    def import_files(batch, force=False, timeout=None):
        tried.append([item.files[0][-6] for item in batch])
        if any(item.files[0].endswith("IMG_3.heic") for item in batch):
            raise pp.PowerPhotosError("AppleEvent timed out. (-1712)", -1712)
        return len(batch)

    class Session:
        def reopen_after_hang(self):
            reopened.append(True)

    monkeypatch.setattr(recover_module, "import_files", import_files)
    skipped = []
    assert recover_module.import_unstuck(found, Session(), skipped) == 4
    assert [item.files[0] for item in skipped] == ["/x/IMG_3.heic"]
    assert len(reopened) == 4 and tried[0] == ["0", "1", "2", "3", "4"]  # the whole batch, then the halves that held it


def test_an_import_error_that_is_not_a_timeout_is_not_retried(monkeypatch):
    from apple.photos.recover_sources import Found

    def import_files(batch, force=False, timeout=None):
        raise pp.PowerPhotosError("Photos got an error", -1728)

    monkeypatch.setattr(recover_module, "import_files", import_files)
    with pytest.raises(pp.PowerPhotosError):
        recover_module.import_unstuck([Found("folder", ["/x/a.heic"], 1), Found("folder", ["/x/b.heic"], 1)], object(), [])


def test_import_takes_the_two_files_of_a_live_photo_together_as_one_photo(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [(WHEN, 100, "IMG_9.HEIC")])
    folder = tmp_path / "backup"
    for name in ("IMG_1.HEIC", "IMG_1.MOV", "IMG_2.HEIC", "IMG_2.MOV", "IMG_9.HEIC", "IMG_9.MOV", "clip.mov"):
        make_file(folder / name)
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--batch-size", "1"])
    assert result.exit_code == 0 and "3 Live Photos: the video goes with its photo" in result.output
    calls = [[Path(path).name for path in call[0]] for call in mac.calls("import-photos.applescript")]
    assert calls == [["IMG_1.HEIC", "IMG_1.MOV"], ["IMG_2.HEIC", "IMG_2.MOV"], ["clip.mov"]]  # the library has IMG_9, so not its video either


def test_a_live_photo_asked_for_by_the_name_of_its_photo_brings_its_video(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "backup"
    for name in ("IMG_1.HEIC", "IMG_1.MOV", "IMG_2.HEIC", "IMG_2.MOV"):
        make_file(folder / name)
    opened(monkeypatch, mac.libraries["Source"])
    assert runner.invoke(app, ["photos", "import", str(folder), "Source", "--name", "IMG_1.HEIC"]).exit_code == 0
    assert [[Path(path).name for path in call[0]] for call in mac.calls("import-photos.applescript")] == [["IMG_1.HEIC", "IMG_1.MOV"]]


def test_an_empty_recording_is_left_out_of_the_import_and_does_not_stop_it(mac, monkeypatch, tmp_path, settled):
    from exif_files import video
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "backup"
    make_file(folder / "real.MOV")
    (folder / "real.MOV").write_bytes(video(0, media=40000))
    (folder / "failed.MOV").write_bytes(video(0, media=10))
    opened(monkeypatch, mac.libraries["Source"])
    result = runner.invoke(app, ["photos", "import", str(folder), "Source"])
    said = " ".join(result.output.split())
    assert result.exit_code == 0 and "1 empty video (a recording that failed: no picture in it) not imported" in said and "failed.MOV" in said
    assert [[Path(path).name for path in call[0]] for call in mac.calls("import-photos.applescript")] == [["real.MOV"]]
    assert "0 errors, 1 skipped" in said


def video_folder(tmp_path):
    """A folder of videos: a Video CD's MPEG, a camera's Motion JPEG AVI (Photos reads it), an AVI with an old codec, and a QuickTime file."""
    folder = tmp_path / "videos"
    for name, content, when in (("vcd.mpeg", b"\x00\x00\x01\xba vcd", "2003-10-04 08:00:00"), ("camera.avi", b"RIFF....AVI MJPG", WHEN),
                                ("old.avi", b"RIFF....AVI DIV3", LATER), ("phone.mov", __import__("exif_files").video(0, media=40000), WHEN)):
        make_file(folder / name, when)
        (folder / name).write_bytes(content)
        os.utime(folder / name, (unix(when), unix(when)))
    return folder


def photos_gets(monkeypatch):
    """What Photos is given: the name, bytes and modification time of each file, kept as it is handed over."""
    given = []

    def import_files(found, force=False, timeout=None):
        for item in found:
            path = Path(item.files[0])
            given.append((path.name, path.read_bytes(), int(path.stat().st_mtime)))
        return len(found)

    monkeypatch.setattr(recover_module, "import_files", import_files)
    return given


def test_a_video_photos_cannot_read_is_converted_into_mp4_dated_as_the_original(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = video_folder(tmp_path)
    opened(monkeypatch, mac.libraries["Source"])
    given = photos_gets(monkeypatch)
    monkeypatch.setenv("FAKE_FFMPEG_LOG", str(tmp_path / "ffmpeg.log"))
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all"])
    text = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert sorted(name for name, _, _ in given) == ["camera.avi", "old.mp4", "phone.mov", "vcd.mp4"]  # the Motion JPEG AVI Photos reads as it is
    assert dict((name, data) for name, data, _ in given)["vcd.mp4"] == b"MP4:\x00\x00\x01\xba vcd"
    assert dict((name, when) for name, _, when in given)["vcd.mp4"] == unix("2003-10-04 08:00:00")
    assert "Converted into MP4, as Photos cannot read them as they are" in text and "vcd.mpeg -> vcd.mp4" in text
    assert len((tmp_path / "ffmpeg.log").read_text().splitlines()) == 2 and "creation_time=2003-10-04T08:00:00Z" in (tmp_path / "ffmpeg.log").read_text()
    assert "-map_metadata 0" in (tmp_path / "ffmpeg.log").read_text() and "comment=converted from vcd.mpeg (8 bytes)" in (tmp_path / "ffmpeg.log").read_text()
    assert (folder / "vcd.mpeg").read_bytes() == b"\x00\x00\x01\xba vcd"  # the original as it was
    assert not list(recover_module.pp.SCRATCH_ROOT.glob("*/vcd.mp4"))  # the MP4 is gone once Photos has it


def test_with_no_convert_the_videos_go_as_they_are(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = video_folder(tmp_path)
    opened(monkeypatch, mac.libraries["Source"])
    given = photos_gets(monkeypatch)
    monkeypatch.setenv("FAKE_FFMPEG_LOG", str(tmp_path / "ffmpeg.log"))
    plain = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all", "--no-convert"])
    assert plain.exit_code == 0 and sorted(name for name, _, _ in given) == ["camera.avi", "old.avi", "phone.mov", "vcd.mpeg"]
    assert not (tmp_path / "ffmpeg.log").exists()


def test_a_video_ffmpeg_cannot_convert_is_named_and_given_to_photos_as_it_is(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "videos"
    make_file(folder / "bad.mpg")
    (folder / "bad.mpg").write_bytes(b"\x00\x00\x01\xba BROKEN")
    opened(monkeypatch, mac.libraries["Source"])
    given = photos_gets(monkeypatch)
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all"])
    assert result.exit_code == 0 and "bad.mpg: could not be converted (" in " ".join(result.output.split())
    assert [name for name, _, _ in given] == ["bad.mpg"]


def test_a_video_converted_and_imported_by_an_earlier_run_is_not_converted_again(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [("2003-10-04 08:00:00", 999, "vcd.mp4"), ("2005-01-01 00:00:00", 999, "old.mp4")])  # vcd.mp4 from a run before; old.mp4 another date
    folder = video_folder(tmp_path)
    opened(monkeypatch, mac.libraries["Source"])
    given = photos_gets(monkeypatch)
    monkeypatch.setenv("FAKE_FFMPEG_LOG", str(tmp_path / "ffmpeg.log"))
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all"])
    text = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert sorted(name for name, _, _ in given) == ["camera.avi", "old.mp4", "phone.mov"]  # old.avi's MP4 is not the one of that other date
    assert "1 video Photos cannot read as they are the library holds already as MP4 (converted by an earlier run): not imported again" in text
    assert len((tmp_path / "ffmpeg.log").read_text().splitlines()) == 1


def test_an_mp4_named_as_mpeg_is_rewrapped_not_encoded_again_and_one_ffmpeg_cannot_read_is_said(mac, monkeypatch, tmp_path, settled):
    add_photos(mac.libraries["Source"], [])
    folder = tmp_path / "videos"
    make_file(folder / "video000000.mpeg", "2025-03-24 03:39:06")
    (folder / "video000000.mpeg").write_bytes(__import__("exif_files").video(0, media=40000))  # an MP4, as an Android phone sends one
    os.utime(folder / "video000000.mpeg", (unix("2025-03-24 03:39:06"),) * 2)
    make_file(folder / "mystery.mpg")  # neither MPEG nor MP4 inside
    opened(monkeypatch, mac.libraries["Source"])
    given = photos_gets(monkeypatch)
    monkeypatch.setenv("FAKE_FFMPEG_LOG", str(tmp_path / "ffmpeg.log"))
    result = runner.invoke(app, ["photos", "import", str(folder), "Source", "--all"])
    text = " ".join(result.output.split())
    log = (tmp_path / "ffmpeg.log").read_text()
    assert result.exit_code == 0, result.output
    assert sorted(name for name, _, _ in given) == ["mystery.mpg", "video000000.mp4"]
    assert "-c copy" in log and "libx264" not in log and "creation_time=2025-03-24T03:39:06Z" in log and "comment=rewrapped from video000000.mpeg" in log
    assert "video000000.mpeg -> video000000.mp4 (an MP4 already, only named as MPEG: rewrapped, not encoded again)" in text
    assert "ffmpeg cannot read 1 video either, so they go to Photos as they are:" in text and "mystery.mpg" in text.split("cannot read")[1]
