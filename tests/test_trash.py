"""`trash list` and `trash open`: what libraries hold in Recently Deleted, and a walk through them in Photos to empty it."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from apple.cli import app
from apple.photos import powerphotos as pp
from apple.photos import trash as trash_module
from test_groups import grouped
from test_powerphotos import add_photos, mac, make_library, no_waiting, scratch_root  # noqa: F401

runner = CliRunner()
APPLE_EPOCH = 978307200


def said(result) -> str:
    return " ".join(result.output.replace("│", " ").split())


def deleted_on(library, when: datetime) -> None:
    """Gives the library's database the column Photos records the deletion in, set to when for everything in Recently Deleted."""
    db = sqlite3.connect(library / "database" / "Photos.sqlite")
    db.execute("alter table ZASSET add column ZTRASHEDDATE real")
    db.execute("update ZASSET set ZTRASHEDDATE = ? where ZTRASHEDSTATE != 0", (when.timestamp() - APPLE_EPOCH,))
    db.commit()
    db.close()


@pytest.fixture
def holder(tmp_path):
    """A folder of libraries, one with two items in Recently Deleted, one with none."""
    folder = tmp_path / "tom"
    folder.mkdir()
    add_photos(make_library(folder, "photos-2018", 19607), [("2018-06-01 12:00:00", 1000, "a.jpg", "trashed"), ("2018-06-02 12:00:00", 3000, "b.jpg", "trashed"),
                                                           ("2018-06-03 12:00:00", 500, "kept.jpg")])
    add_photos(make_library(folder, "photos-2019", 19607), [("2019-06-01 12:00:00", 500, "kept.jpg")])
    (folder / "stray.photoslibrary").write_bytes(b"")  # not a library
    return folder


def test_list_names_the_libraries_with_something_in_recently_deleted_and_counts_the_rest(holder):
    deleted_on(holder / "photos-2018.photoslibrary", datetime.now(timezone.utc) - timedelta(days=10))
    result = runner.invoke(app, ["photos", "trash", "list", str(holder)])
    text = said(result)
    assert result.exit_code == 0, result.output
    assert "tom/photos-2018 2 items 4.0 KB; due to be deleted for good from" in text and "photos-2019" not in result.stdout
    assert "2 items (4.0 KB) in Recently Deleted in 1 library; 1 have none there" in text
    assert "cannot be read" not in text and "stray" not in text  # a file named like a library is none
    due = (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%Y-%m-%d")
    assert due in text


def test_list_says_when_the_30_days_are_over_and_lists_the_items_with_photos(holder):
    deleted_on(holder / "photos-2018.photoslibrary", datetime(2020, 1, 1, tzinfo=timezone.utc))
    result = runner.invoke(app, ["photos", "trash", "list", str(holder), "--all"])
    text = said(result)
    assert "all past 30 days: Photos no longer shows them, and deletes them itself" in text and "due to be deleted" not in text
    assert "deleted 2020-01-01 taken 2018-06-01 1.0 KB a.jpg" in text and "kept.jpg" not in text


def test_list_takes_a_library_a_group_or_a_folder_and_refuses_a_folder_with_no_library(mac, monkeypatch, holder, tmp_path):
    add_photos(mac.libraries["photos-2018"], [("2018-01-01 00:00:00", 10, "x.jpg", "trashed")])
    grouped(mac, monkeypatch, **{"photos-2018": "Years"})
    group = runner.invoke(app, ["photos", "trash", "list", "Years"])
    assert group.exit_code == 0 and "Years/photos-2018" in group.stdout
    one = runner.invoke(app, ["photos", "trash", "list", str(holder / "photos-2018.photoslibrary")])
    assert one.exit_code == 0 and one.stdout.startswith("photos-2018")
    (tmp_path / "empty").mkdir()
    nothing = runner.invoke(app, ["photos", "trash", "list", str(tmp_path / "empty")])
    assert nothing.exit_code == 1 and "holds no Photos library" in said(nothing)


@pytest.fixture
def photos(mac, monkeypatch):
    """A Photos in which Delete All is chosen as soon as a library is opened (unless keep is set): its Recently Deleted empties."""
    monkeypatch.setattr(trash_module, "POLL_SECONDS", 0)
    monkeypatch.setattr(trash_module, "QUIT_WAIT_SECONDS", 0)
    state = {"opened": [], "quit": 0, "keep": False}

    def open_in_photos(path, hidden=False):
        state["opened"].append(path.name)
        if not state["keep"]:
            db = sqlite3.connect(path / "database" / "Photos.sqlite")
            db.execute("update ZASSET set ZTRASHEDSTATE = 0 where ZTRASHEDSTATE != 0")
            db.commit()
            db.close()

    monkeypatch.setattr(pp, "open_in_photos", open_in_photos)
    monkeypatch.setattr(pp, "quit_photos", lambda: state.__setitem__("quit", state["quit"] + 1))
    monkeypatch.setattr(pp, "libraries_open_in_photos", lambda: [])
    looks = {"n": 0}

    def enter_pressed():  # a test that waits on something that never comes fails (as "skipped") instead of hanging
        looks["n"] += 1
        return looks["n"] > 50

    monkeypatch.setattr(trash_module, "enter_pressed", enter_pressed)
    return state


def test_open_opens_only_the_libraries_with_something_in_recently_deleted_and_goes_on_once_it_is_empty(mac, holder, photos):
    result = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    text = said(result)
    assert result.exit_code == 0, result.output
    assert photos["opened"] == ["photos-2018.photoslibrary"] and photos["quit"] == 1
    assert "tom/photos-2018 (1 of 1): 2 items (4.0 KB) in Recently Deleted" in text and "tom/photos-2018: Recently Deleted is empty" in text
    again = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    assert again.exit_code == 0 and "Nothing in Recently Deleted" in said(again) and photos["opened"] == ["photos-2018.photoslibrary"]


def test_enter_skips_a_library_that_is_not_emptied(mac, holder, photos, monkeypatch):
    photos["keep"] = True
    monkeypatch.setattr(trash_module, "enter_pressed", lambda: True)
    result = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    assert result.exit_code == 0 and "tom/photos-2018: skipped" in said(result) and photos["quit"] == 1  # after the wait gives up


def test_open_is_for_macos_only(holder, monkeypatch):
    from apple import platform as apple_platform
    monkeypatch.setattr(apple_platform, "is_macos", lambda: False)
    result = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    assert result.exit_code == 2 and "macOS only" in result.output


def test_photos_or_videos_lists_only_that_kind(holder):
    add_photos(make_library(holder, "videos-2018", 19607), [("2018-07-01 12:00:00", 2000, "clip.mov", "trashed")])
    videos = runner.invoke(app, ["photos", "trash", "list", str(holder), "--videos"])
    text = said(videos)
    assert videos.exit_code == 0 and "tom/videos-2018 1 video" in text and "clip.mov" in text and "photos-2018" not in videos.stdout
    assert "1 video (2.0 KB) in Recently Deleted in 1 library; 2 have none there" in text
    photos = runner.invoke(app, ["photos", "trash", "list", str(holder), "--photos"])
    assert "a.jpg" in photos.stdout and "clip.mov" not in photos.stdout and "2 photos" in said(photos)
    plain = runner.invoke(app, ["photos", "trash", "list", str(holder)])
    assert "a.jpg" not in plain.stdout and "tom/videos-2018" in plain.stdout  # the libraries only, of every kind
    both = runner.invoke(app, ["photos", "trash", "list", str(holder), "--photos", "--videos"])
    assert both.exit_code == 2


def test_a_library_whose_items_are_all_past_30_days_is_not_opened(mac, holder, photos):
    deleted_on(holder / "photos-2018.photoslibrary", datetime(2020, 1, 1, tzinfo=timezone.utc))
    result = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    text = said(result)
    assert result.exit_code == 0, result.output
    assert photos["opened"] == [] and "tom/photos-2018: 2 items past 30 days, which Photos no longer shows and deletes itself: not opened" in text
    assert "Nothing in Recently Deleted that Photos shows: no library to open." in text


def test_items_past_30_days_do_not_hold_up_a_library_whose_others_are_emptied(mac, holder, photos, tmp_path):
    library = holder / "photos-2018.photoslibrary"
    deleted_on(library, datetime.now(timezone.utc) - timedelta(days=3))
    db = sqlite3.connect(library / "database" / "Photos.sqlite")  # one of the two deleted long ago
    db.execute("update ZASSET set ZTRASHEDDATE = ? where Z_PK = 1", (datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp() - APPLE_EPOCH,))
    db.commit()
    db.close()
    real = pp.open_in_photos

    def delete_all_shown(path, hidden=False):  # Delete All takes what Photos shows, not what it keeps past the 30 days
        photos["opened"].append(path.name)
        db = sqlite3.connect(path / "database" / "Photos.sqlite")
        db.execute("update ZASSET set ZTRASHEDSTATE = 0 where ZTRASHEDSTATE != 0 and Z_PK != 1")
        db.commit()
        db.close()

    pp.open_in_photos = delete_all_shown
    try:
        listed = runner.invoke(app, ["photos", "trash", "list", str(holder)])
        assert "1 past 30 days: Photos no longer shows them" in said(listed) and "due to be deleted for good from" in said(listed)
        result = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    finally:
        pp.open_in_photos = real
    text = said(result)
    assert "tom/photos-2018 (1 of 1): 1 item (3.0 KB) in Recently Deleted" in text
    assert "tom/photos-2018: Recently Deleted is empty (1 item past 30 days Photos deletes itself)" in text


def test_a_library_past_30_days_is_passed_over_in_its_turn(mac, holder, photos):
    add_photos(holder / "photos-2019.photoslibrary", [("2019-06-01 12:00:00", 500, "kept.jpg"), ("2019-06-02 12:00:00", 700, "new.jpg", "trashed")])
    deleted_on(holder / "photos-2018.photoslibrary", datetime(2020, 1, 1, tzinfo=timezone.utc))
    deleted_on(holder / "photos-2019.photoslibrary", datetime.now(timezone.utc) - timedelta(days=2))
    result = runner.invoke(app, ["photos", "trash", "open", str(holder)])
    lines = [line for line in result.output.splitlines() if line.startswith("tom/")]
    assert lines[0] == "tom/photos-2018 (1 of 2): 2 items past 30 days, which Photos no longer shows and deletes itself: not opened"
    assert lines[1].startswith("tom/photos-2019 (2 of 2): 1 item") and photos["opened"] == ["photos-2019.photoslibrary"]
