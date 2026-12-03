"""`upgrade`: opens each library of a list in Photos in turn until its database has the reference version."""
import plistlib
import sqlite3

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import powerphotos as pp
from apple.photos import library_upgrade
from test_powerphotos import FAKES, mac, make_library, no_waiting, scratch_root  # noqa: F401

runner = CliRunner()


def set_version(library, version):
    connection = sqlite3.connect(library / "database" / "Photos.sqlite")
    connection.execute("update Z_METADATA set Z_PLIST = ?", (plistlib.dumps({"PLModelVersion": version}),))
    connection.commit()
    connection.close()


@pytest.fixture
def photos(mac, monkeypatch):
    """A Photos that upgrades a library to the newest version when it opens it, and says which libraries it has open."""
    monkeypatch.setattr(library_upgrade, "POLL_SECONDS", 0)
    monkeypatch.setattr(library_upgrade, "QUIT_WAIT_SECONDS", 0)
    state = {"open": [], "opened": [], "quit": 0, "upgrades": True, "newest": 19607}

    def open_in_photos(path, hidden=False):
        state["opened"].append(path)
        state.setdefault("hidden", []).append(hidden)
        state["open"] = [path]
        if state["upgrades"]:
            set_version(path, state["newest"])

    def quit_photos():
        state["quit"] += 1
        state["open"] = []

    monkeypatch.setattr(pp, "open_in_photos", open_in_photos)
    monkeypatch.setattr(pp, "quit_photos", quit_photos)
    monkeypatch.setattr(pp, "libraries_open_in_photos", lambda: list(state["open"]))
    return state


def old_libraries(mac, **versions):
    for name, version in versions.items():
        mac.make(name, version)


def test_each_library_of_the_list_is_opened_in_photos_in_turn_and_photos_is_quit_after_each(mac, photos):
    old_libraries(mac, **{"old-a": 15000, "old-b": 16000})
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-b", "old-a", "--against", "Source"])
    assert result.exit_code == 0, result.output
    assert photos["opened"] == [mac.libraries["old-b"], mac.libraries["old-a"]] and photos["quit"] == 2  # in the order given
    assert "old-b (1 of 2): version 16000, upgrading in Photos" in result.output and "old-a: upgraded to version 19607" in result.output
    assert pp.model_version(mac.libraries["old-a"]) == 19607


def test_a_library_that_is_current_is_left_alone(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "Source", "old-a", "--against", "Source"])
    assert "Source: already current (version 19607)" in result.output and photos["opened"] == [mac.libraries["old-a"]]


def test_outdated_adds_every_library_that_is_behind_and_a_group_stands_for_its_libraries(mac, photos, monkeypatch):
    old_libraries(mac, **{"old-a": 15000, "old-b": 16000, "old-c": 17000})
    monkeypatch.setenv("FAKE_LIBRARIES", "\n".join(
        f"{n}\t{p}/\t{'Old' if n in ('old-a', 'old-b') else ''}" for n, p in mac.libraries.items()))
    by_group = runner.invoke(app, ["photos", "libraries", "upgrade", "Old", "--against", "Source"])
    assert [p.name for p in photos["opened"]] == ["old-a.photoslibrary", "old-b.photoslibrary"], by_group.output
    del photos["opened"][:]
    rest = runner.invoke(app, ["photos", "libraries", "upgrade", "--outdated", "--against", "Source"])
    assert [p.name for p in photos["opened"]] == ["old-c.photoslibrary"] and rest.exit_code == 0


def test_the_reference_is_the_newest_library_or_the_one_given_with_against(mac, photos):
    old_libraries(mac, **{"old-a": 15000, "mid": 17000})
    photos["newest"] = 17000
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--against", "mid"])
    assert result.exit_code == 0 and pp.model_version(mac.libraries["old-a"]) == 17000
    photos["newest"] = 19607
    old_libraries(mac, **{"old-b": 15000})
    runner.invoke(app, ["photos", "libraries", "upgrade", "old-b", "--against", "Source"])
    assert pp.model_version(mac.libraries["old-b"]) == 19607  # the newest is photos-2018's 19607


def test_a_dry_run_opens_nothing_and_says_what_it_would_upgrade(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--dry-run", "--against", "Source"])
    assert "old-a: would upgrade from version 15000 to 19607 [dry run]" in result.output and photos["opened"] == [] and photos["quit"] == 0


def test_a_library_that_is_not_upgraded_in_time_stops_the_run_and_leaves_photos_open(mac, photos):
    old_libraries(mac, **{"old-a": 15000, "old-b": 16000})
    photos["upgrades"] = False
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "old-b", "--timeout", "0", "--against", "Source"])
    assert result.exit_code == 1 and "old-a: not upgraded within 0 minutes; Photos is left open on it" in result.output
    assert "Not reached: old-b" in result.output and photos["opened"] == [mac.libraries["old-a"]] and photos["quit"] == 0


def test_it_refuses_to_start_while_photos_is_open_and_needs_something_to_upgrade(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    photos["open"] = [mac.libraries["Source"]]
    refused = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--against", "Source"])
    assert refused.exit_code == 1 and "Photos is open on" in refused.output and photos["opened"] == []
    assert runner.invoke(app, ["photos", "libraries", "upgrade", "--against", "Source"]).exit_code == 2


def test_a_library_whose_version_cannot_be_read_is_named_and_left_alone(mac, photos, tmp_path):
    (mac.libraries["photos-2019"] / "database" / "Photos.sqlite").unlink()
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "photos-2019", "--against", "Source"])
    assert "photos-2019: its version cannot be read" in result.output and photos["opened"] == []


def test_it_runs_only_on_a_mac(monkeypatch):
    from apple import platform as apple_platform
    monkeypatch.setattr(apple_platform, "is_macos", lambda: False)
    assert runner.invoke(app, ["photos", "libraries", "upgrade", "x", "--against", "Source"]).exit_code != 0


def test_nothing_is_done_when_no_library_is_behind(mac, photos):
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "--outdated", "--against", "Source"])
    assert result.exit_code == 0 and "Nothing to upgrade: no library is behind version 19607, that of Source." in result.output and photos["opened"] == []


def test_a_library_that_takes_a_while_says_where_it_is(mac, photos, monkeypatch):
    old_libraries(mac, **{"old-a": 15000})
    photos["upgrades"] = False
    monkeypatch.setattr(library_upgrade, "POLL_SECONDS", 15)  # a look every 15 seconds: a line every 30
    monkeypatch.setattr(library_upgrade.time, "sleep", lambda seconds: None)
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--timeout", "0.01", "--against", "Source"])
    assert "still waiting (" in result.output and "old-a is at version 15000, needs 19607." in result.output and "click the button" not in result.output


def test_what_is_slow_says_what_it_is_doing_before_it_starts(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--dry-run", "--against", "Source"])
    assert "Reading the Photos version" not in result.output  # only the named library and the reference are read
    assert "Reference version 19607 (that of Source). Checking 1 library against it ..." in result.output
    both = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--outdated", "--dry-run", "--against", "Source"])
    assert "Reading the Photos version of each of the 4 libraries in PowerPhotos, to find which are behind version 19607 ..." in both.output
    assert "Checking 1 library against it: 1 named, 0 more behind it ..." in both.output


def test_the_reference_is_the_default_library_and_not_the_newest(mac, photos, monkeypatch):
    old_libraries(mac, **{"default": 17000, "ahead": 18000, "behind": 15000})
    photos["newest"] = 17000
    monkeypatch.setenv("APPLE_PHOTOS_DEFAULT_LIBRARY", "default")
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "ahead", "behind"])  # the default library's version, not photos-2018's 19607
    assert result.exit_code == 0, result.output
    assert "ahead: already current (version 18000)" in result.output and photos["opened"] == [mac.libraries["behind"]]
    assert "Reference version 17000 (that of default)" in result.output


def test_without_a_reference_it_says_what_to_give(mac, photos, monkeypatch):
    monkeypatch.delenv("APPLE_PHOTOS_DEFAULT_LIBRARY", raising=False)
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "photos-2019"])
    assert result.exit_code == 2 and "--against LIBRARY, or APPLE_PHOTOS_DEFAULT_LIBRARY" in " ".join(result.output.replace("│", " ").split())
    assert photos["opened"] == []


def test_the_reference_can_be_given_as_a_path(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    result = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--against", str(mac.libraries["Source"])])
    assert result.exit_code == 0 and "Reference version 19607 (that of" in result.output


def test_upgrade_is_a_subcommand_of_libraries_and_the_listing_options_are_not_for_it(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    listed = runner.invoke(app, ["photos", "libraries"])
    assert listed.exit_code == 0 and "old-a\t" in listed.output and photos["opened"] == []  # the listing changes nothing
    mixed = runner.invoke(app, ["photos", "libraries", "--outdated", "upgrade", "old-a", "--against", "Source"])
    assert mixed.exit_code == 2 and "give them to `upgrade` itself" in " ".join(mixed.output.replace("│", " ").split()) and photos["opened"] == []
    assert runner.invoke(app, ["photos", "upgrade", "old-a", "--against", "Source"]).exit_code == 2  # it is no longer a command of its own
    helped = runner.invoke(app, ["photos", "libraries", "upgrade", "--help"])
    assert helped.exit_code == 0 and "--timeout" in helped.output and "--dry-run" in helped.output


def test_photos_is_opened_hidden_unless_the_screen_is_asked_for(mac, photos):
    old_libraries(mac, **{"old-a": 15000, "old-b": 15000})
    runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--against", "Source"])
    runner.invoke(app, ["photos", "libraries", "upgrade", "old-b", "--against", "Source", "--visible"])
    assert photos["hidden"] == [True, False]


def test_a_library_not_upgraded_in_time_says_how_to_find_the_hidden_photos(mac, photos):
    old_libraries(mac, **{"old-a": 15000})
    photos["upgrades"] = False
    hidden = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--timeout", "0", "--against", "Source"])
    assert "Photos is left open on it (hidden: bring it forward from the Dock, or run again with --visible)" in hidden.output
    photos["open"] = []  # Photos was left open by the first run: the user quit it
    shown = runner.invoke(app, ["photos", "libraries", "upgrade", "old-a", "--timeout", "0", "--against", "Source", "--visible"])
    assert "Photos is left open on it (it may be waiting" in shown.output


def test_the_open_command_gets_the_background_flags_only_when_hidden(tmp_path, monkeypatch):
    log = tmp_path / "open.log"
    monkeypatch.setenv("FAKE_OPEN_LOG", str(log))
    monkeypatch.setenv("PATH", f"{FAKES}:{__import__('os').environ['PATH']}")
    pp.open_in_photos(tmp_path / "a.photoslibrary", hidden=True)
    pp.open_in_photos(tmp_path / "b.photoslibrary")
    assert log.read_text().splitlines() == [f"-g -j -a Photos {tmp_path}/a.photoslibrary", f"-a Photos {tmp_path}/b.photoslibrary"]
