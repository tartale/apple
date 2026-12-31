"""PowerPhotos library groups: shown by `libraries`, and a group's name stands for its libraries as a source."""
import csv
import io
import os

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import powerphotos as pp
from test_powerphotos import A, B, C, D, add_photos, copying_updates_the_database, mac, make_library, no_waiting, scratch_root  # noqa: F401

runner = CliRunner()


def grouped(mac, monkeypatch, **groups):
    """Publishes the libraries again with each of them in the group it is given (name -> group)."""
    monkeypatch.setenv("FAKE_LIBRARIES", "\n".join(f"{n}\t{p}/\t{groups.get(n, '')}" for n, p in mac.libraries.items() if "/" not in n))
    for n, group in groups.items():  # the fake copies and trash read a library by the name the command gives, which a group qualifies
        mac.libraries[f"{group}/{n}"] = mac.libraries[n]


def two_members(mac, monkeypatch, first, second):
    mac.make("m1", 19607)
    mac.make("m2", 19607)
    add_photos(mac.libraries["m1"], first)
    add_photos(mac.libraries["m2"], second)
    grouped(mac, monkeypatch, m1="Years", m2="Years")


def rows_of(result):
    return list(csv.DictReader(io.StringIO(result.stdout)))


def test_libraries_names_the_group_of_a_library_in_a_fourth_column_and_leaves_the_others_as_they_were(mac, monkeypatch):
    grouped(mac, monkeypatch, **{"photos-2018": "Years"})
    lines = {line.split("\t")[0]: line.split("\t") for line in runner.invoke(app, ["photos", "libraries"]).output.splitlines()}
    assert lines["photos-2018"][3] == "Years" and len(lines["photos-2018"]) == 4
    assert len(lines["Source"]) == 3 and lines["Source"][2] == "19607"
    assert pp.groups() == {"Years": ["photos-2018"]}


def test_diff_takes_a_group_as_the_union_of_its_libraries(mac, monkeypatch):
    two_members(mac, monkeypatch, [A, B], [C])
    add_photos(mac.libraries["Source"], [A, B, C, D])
    result = runner.invoke(app, ["photos", "diff", "Source", "Years", "--only", "left", "--format", "csv", "--fields", "name"])
    assert [r["name"] for r in rows_of(result)] == ["d.jpg"]  # a and b are in m1, c in m2
    both = runner.invoke(app, ["photos", "match", "Years", "Source", "--format", "csv", "--fields", "left_name,right_name"])
    assert sorted(r["left_name"] for r in rows_of(both)) == ["a.jpg", "b.jpg", "c.mov"]


def test_a_photo_two_members_hold_is_counted_once_unless_every_copy_is_asked_for(mac, monkeypatch):
    two_members(mac, monkeypatch, [A], [A])
    add_photos(mac.libraries["Source"], [A])
    assert runner.invoke(app, ["photos", "diff", "Source", "Years"]).exit_code == 0
    counted = runner.invoke(app, ["photos", "diff", "Years", "Source", "--include-duplicates", "--only", "left", "--format", "csv", "--fields", "name"])
    assert [r["name"] for r in rows_of(counted)] == ["a.jpg"]  # the second copy has no partner


def test_missing_takes_a_group(mac, monkeypatch):
    two_members(mac, monkeypatch, [("2018-03-05 10:00:00", 0, "gone.heic", "shared")], [A])
    result = runner.invoke(app, ["photos", "missing", "--library", "Years", "--format", "csv"])
    assert [r["name"] for r in rows_of(result)] == ["gone.heic"]


def test_an_unknown_name_is_still_not_a_library(mac, monkeypatch):
    two_members(mac, monkeypatch, [A], [B])
    result = runner.invoke(app, ["photos", "diff", "Source", "Nope"])
    assert result.exit_code == 1 and "No library named Nope" in result.output


def test_a_name_that_is_a_library_and_a_group_is_refused(mac, monkeypatch):
    two_members(mac, monkeypatch, [A], [B])
    grouped(mac, monkeypatch, m1="Source", m2="Source")
    group_and_library = runner.invoke(app, ["photos", "diff", "Source", "Source"])
    assert group_and_library.exit_code == 1 and "both a library and a library group" in group_and_library.output


def test_copy_from_a_group_copies_each_member_in_turn_and_a_photo_two_hold_once(mac, monkeypatch):
    copying_updates_the_database(monkeypatch, mac)
    two_members(mac, monkeypatch, [A, B], [B, C])
    add_photos(mac.libraries["photos-2018"], [])
    result = runner.invoke(app, ["photos", "copy", "Years", "photos-2018"])
    assert result.exit_code == 0, result.output
    calls = mac.calls("copy-ids.applescript")
    assert [call[0] for call in calls] == ["Years\tm1", "Years\tm2"]  # a library of a group is named to the script with its group
    assert calls[0][2] == ["UUID1", "UUID2"] and calls[1][2] == ["UUID2"]  # b is in m1 and was brought by then; m2 adds only c
    assert "Years: Years/m1" in result.output and "Years: Years/m2" in result.output


def test_copy_into_a_group_is_refused_and_says_to_name_a_library(mac, monkeypatch):
    two_members(mac, monkeypatch, [A], [B])
    result = runner.invoke(app, ["photos", "copy", "Source", "Years"])
    assert result.exit_code == 2 and "is a PowerPhotos library group: name the one library to copy into" in " ".join(result.output.replace("│", " ").split())
    assert mac.calls("copy-ids.applescript") == []


def test_split_into_a_group_uses_only_the_libraries_the_group_holds(mac, monkeypatch):
    add_photos(mac.libraries["Source"], [A])
    grouped(mac, monkeypatch, **{"photos-2019": "Years"})  # photos-2018 is not in the group
    result = runner.invoke(app, ["photos", "split", "Source", "Years", "--media", "photos", "--years", "2018", "--dry-run"])
    assert "photos-2018: library missing" in result.output and mac.calls("copy-ids.applescript") == []
    grouped(mac, monkeypatch, **{"photos-2018": "Years"})
    result = runner.invoke(app, ["photos", "split", "Source", "Years", "--media", "photos", "--years", "2018", "--dry-run"])
    assert "library missing" not in result.output and "photos-2018" in result.output


def test_split_takes_no_group_as_its_source(mac, monkeypatch):
    two_members(mac, monkeypatch, [A], [B])
    result = runner.invoke(app, ["photos", "split", "Years", "--media", "photos", "--years", "2018"])
    assert result.exit_code == 2 and "is a PowerPhotos library group: split takes one library as its source" in " ".join(result.output.replace("│", " ").split())


def test_merge_photos_adds_the_counts_and_keeps_every_file_where_it_is(tmp_path, mac):
    add_photos(mac.libraries["photos-2018"], [A, B])
    add_photos(mac.libraries["photos-2019"], [B, D])
    merged = pp.merge_photos([pp.library_photos(mac.libraries["photos-2018"]), pp.library_photos(mac.libraries["photos-2019"])])
    assert sum(merged.visible.values()) == 4 and merged.visible[("2018-03-02 11:00:00", "100", "b.jpg")] == 2
    key = ("2018-03-02 11:00:00", "100", "b.jpg")
    assert len(merged.files[key]) == 2 and all(os.path.isabs(path) and os.path.exists(path) for path in merged.files[key])
    assert not merged.original_missing(key)


def namespaces(mac, monkeypatch):
    """Two groups that each hold a photos-2018, and one library of that name that is in no group."""
    for name in ("one-2018", "two-2018"):
        mac.make(name, 19607)
    monkeypatch.setenv("FAKE_LIBRARIES", "\n".join([
        f"Source\t{mac.libraries['Source']}/\t",
        f"photos-2018\t{mac.libraries['one-2018']}/\tOne",
        f"photos-2018\t{mac.libraries['two-2018']}/\tTwo",
    ]))
    mac.libraries["One/photos-2018"] = mac.libraries["one-2018"]
    mac.libraries["Two/photos-2018"] = mac.libraries["two-2018"]


def test_a_group_is_a_namespace_two_groups_can_each_hold_a_library_of_one_name(mac, monkeypatch):
    namespaces(mac, monkeypatch)
    found = pp.libraries()
    assert found["One/photos-2018"] == mac.libraries["one-2018"] and found["Two/photos-2018"] == mac.libraries["two-2018"]
    assert "photos-2018" not in found and found.ambiguous == {"photos-2018": ["One/photos-2018", "Two/photos-2018"]}
    assert pp.script_name(found, "Two/photos-2018") == "Two\tphotos-2018" and pp.plain_name(found, "Two/photos-2018") == "photos-2018"
    said = runner.invoke(app, ["photos", "diff", "Source", "photos-2018"])
    assert said.exit_code == 1 and "photos-2018 is the name of libraries in several library groups: say which, as One/photos-2018 or Two/photos-2018" in said.output


def test_a_library_in_no_group_keeps_the_plain_name_when_a_group_has_one_of_the_same_name(mac, monkeypatch):
    mac.make("loose-2018", 19607)
    monkeypatch.setenv("FAKE_LIBRARIES", "\n".join([f"photos-2018\t{mac.libraries['loose-2018']}/\t", f"photos-2018\t{mac.libraries['photos-2018']}/\tOne"]))
    found = pp.libraries()
    assert found["photos-2018"] == mac.libraries["loose-2018"] and found["One/photos-2018"] == mac.libraries["photos-2018"]
    assert found.specs["photos-2018"] == "photos-2018" and found.specs["One/photos-2018"] == "One\tphotos-2018" and not found.ambiguous


def test_two_libraries_of_one_name_in_one_group_are_still_a_clash(mac, monkeypatch):
    monkeypatch.setenv("FAKE_LIBRARIES", "\n".join([f"x\t{mac.libraries['Source']}/\tG", f"x\t{mac.libraries['photos-2018']}/\tG"]))
    with pytest.raises(pp.PowerPhotosError, match="share a name"):
        pp.libraries()


def test_split_into_a_group_files_each_year_into_the_group_s_library_of_that_name(mac, monkeypatch):
    namespaces(mac, monkeypatch)
    add_photos(mac.libraries["Source"], [A])
    add_photos(mac.libraries["one-2018"], [])
    add_photos(mac.libraries["two-2018"], [])
    copying_updates_the_database(monkeypatch, mac)
    result = runner.invoke(app, ["photos", "split", "Source", "Two", "--media", "photos", "--years", "2018"])
    assert result.exit_code == 0, result.output
    assert [call[1] for call in mac.calls("copy-ids.applescript")] == ["Two\tphotos-2018"] and "Two/photos-2018" in result.output
    slashed = runner.invoke(app, ["photos", "split", "Source", "Two/", "--media", "photos", "--years", "2018"])
    assert slashed.exit_code == 0 and "Two/photos-2018: up to date" in slashed.output  # a `/` at the end is still the group
    spelled = runner.invoke(app, ["photos", "split", "Source", "One/{media}-{year}", "--media", "photos", "--years", "2018"])
    assert spelled.exit_code == 0 and [call[1] for call in mac.calls("copy-ids.applescript")][-1] == "One\tphotos-2018"


def test_the_scripts_take_a_library_with_its_group():
    copy_ids = (pp.APPLESCRIPTS / "copy-ids.applescript").read_text()
    copy_photos = (pp.APPLESCRIPTS / "copy-photos.applescript").read_text()
    trash = (pp.APPLESCRIPTS / "trash-ids.applescript").read_text()
    for script in (copy_ids, copy_photos):
        assert "return library (item 2 of nameParts) of library group (item 1 of nameParts)" in script and "my libraryNamed(sourceName)" in script
    assert 'return "library " & my asLiteral(item 2 of parts) & " of library group " & my asLiteral(item 1 of parts)' in trash
    assert "my libraryReference(libraryName)" in trash


def test_the_listing_script_reads_the_group_of_each_library():
    script = (pp.APPLESCRIPTS / "libraries.applescript").read_text()
    assert "name of (library group of library i)" in script and "& tab & theGroup" in script


def test_libraries_of_one_name_in_different_groups_are_no_clash(mac, monkeypatch):
    mac.make("photos-2018-b", 15000)
    monkeypatch.setenv("FAKE_LIBRARIES", "\n".join([f"photos-2018\t{mac.libraries['photos-2018']}/\tTom", f"photos-2018\t{mac.libraries['photos-2018-b']}/\tMarissa",
                                                      f"Source\t{mac.libraries['Source']}/\t"]))
    listing = runner.invoke(app, ["photos", "libraries"])
    assert listing.exit_code == 0 and "share a name" not in listing.output and listing.stdout.count("photos-2018\t") == 2
    outdated = runner.invoke(app, ["photos", "libraries", "--outdated"])
    assert outdated.exit_code == 0 and outdated.stdout.startswith("Marissa/photos-2018\t") and "Tom/photos-2018" not in outdated.stdout
