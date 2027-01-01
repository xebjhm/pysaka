"""The media still owed is saved between runs (``SyncManager.save_owed_media`` and friends)."""

import errno
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs
from test_media_cursor import GROUP, KEY, MEMBER, START, T1, T2, T3, T4, _land, _photo, _sync, _text
from test_media_give_up import _session

import pysaka
import pysaka.manager as manager_module
from pysaka import url_lifetime_seconds
from pysaka.client import Client, Group
from pysaka.exceptions import StorageFullError
from pysaka.manager import MediaCursorTracker, MediaRun, SyncManager

T5 = "2026-01-05T00:00:00Z"
ROWS = [_photo(1, T1), _photo(2, T2), _photo(3, T3)]
NOTHING_OWED = {
    "items": [],
    "expired_items": [],
    "total": 0,
    "saved": 0,
    "expired": 0,
    "refused": 0,
    "complete": True,
}
REFUSED_ONE = {**NOTHING_OWED, "total": 1, "refused": 1, "complete": False}
GOOD = {"url": "https://cdn.example.com/1.jpg", "path": "messages/花子/1.jpg", "timestamp": None}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())


@pytest.fixture
def manager(tmp_path):
    return SyncManager(Client(Group.HINATAZAKA46, access_token="t"), tmp_path / "archive")


@pytest.fixture
async def queue(manager):
    manager.output_dir.mkdir(parents=True, exist_ok=True)
    return await _sync(manager, ROWS)


def _owed_file(manager):
    return manager.output_dir / SyncManager.OWED_MEDIA_FILE


def _write(manager, text):
    manager.output_dir.mkdir(parents=True, exist_ok=True)
    _owed_file(manager).write_text(text, encoding="utf-8")


def _write_items(manager, *items):
    _write(manager, json.dumps({"version": 1, "complete": True, "items": list(items)}, ensure_ascii=False))


def test_lifetime_reads_the_expires_value():
    assert url_lifetime_seconds("https://c/x.jpg?Expires=2000&Signature=s", now=1000.0) == 1000
    assert url_lifetime_seconds("https://c/x.jpg?Expires=400", now=1000.0) == -600
    assert url_lifetime_seconds("https://c/x.jpg?sig=a", now=1000.0) is None
    assert url_lifetime_seconds("https://c/x.jpg?Expires=abc", now=1000.0) is None
    assert url_lifetime_seconds("https://c/x.jpg?Expires=" + "9" * 400, now=1000.0) is None
    assert url_lifetime_seconds("http://[", now=1000.0) is None
    assert "url_lifetime_seconds" in pysaka.__all__


async def test_saved_list_comes_back_as_queue_items(manager, queue):
    assert manager.save_owed_media(queue) is True
    loaded = manager.load_owed_media()

    assert loaded["total"] == 3 and loaded["saved"] == 0
    assert loaded["items"][0].keys() == queue[0].keys()
    assert loaded["items"] == queue  # Path values included


def test_letter_card_item_without_member_dir_comes_back(manager):
    manager.output_dir.mkdir(parents=True)
    item = {
        "url": "https://cdn.example.com/c.jpg",
        "path": manager.output_dir / "messages" / "花子" / "letters" / "5.jpg",
        "timestamp": None,
        "media_type": "picture",
        "kind": "letter",
    }

    assert manager.save_owed_media([item]) is True
    assert manager.load_owed_media()["items"] == [item]


async def test_files_already_on_disk_are_counted_and_left_out(manager, queue):
    manager.save_owed_media(queue)
    _land(queue[0])

    loaded = manager.load_owed_media()

    assert (loaded["total"], loaded["saved"], loaded["items"]) == (3, 1, queue[1:])


async def test_links_past_their_time_are_left_out(manager, time_machine):
    time_machine.move_to(START, tick=False)
    manager.output_dir.mkdir(parents=True)
    past = int(START.timestamp()) - 1
    rows = [{**row, "file": f"{row['file']}?Expires={past}&Signature=s"} for row in ROWS]
    manager.save_owed_media(await _sync(manager, rows))

    loaded = manager.load_owed_media()

    assert (loaded["total"], loaded["expired"], loaded["items"], loaded["complete"]) == (3, 3, [], True)
    assert [item["message_id"] for item in loaded["expired_items"]] == [1, 2, 3]
    assert all(isinstance(item["path"], Path) for item in loaded["expired_items"])


async def test_an_expired_file_keeps_the_cursor_held_while_the_others_arrive(manager, time_machine):
    time_machine.move_to(START, tick=False)
    manager.output_dir.mkdir(parents=True)
    past = int(START.timestamp()) - 1
    rows = [{**ROWS[0], "file": f"{ROWS[0]['file']}?Expires={past}"}, *ROWS[1:]]
    manager.save_owed_media(await _sync(manager, rows))
    again = SyncManager(manager.client, manager.output_dir)
    loaded = again.load_owed_media()
    assert loaded["complete"] is True
    tracker = MediaCursorTracker(again, loaded["items"] + loaded["expired_items"])

    await again.process_media_queue(_session(200, b"JPEG"), loaded["items"])

    assert tracker.settle(loaded["items"]) == {"advanced": 0, "released": 0, "held": 1}
    assert again.sync_state[KEY]["last_sync_ts"] == T1
    assert again.sync_state[KEY]["media_hold_release_ts"] == T3


async def test_lifetimes_are_logged_as_numbers_only(manager, queue, time_machine):
    time_machine.move_to(START, tick=False)
    now = int(START.timestamp())
    queue[0]["url"] += f"?Expires={now + 100}"
    queue[1]["url"] += f"?Expires={now + 500}"

    with capture_logs() as logs:
        manager.save_owed_media(queue)

    assert logs == [
        {"event": "media_url_lifetime", "log_level": "info", "min_seconds": 100, "max_seconds": 500, "unknown": 1}
    ]


async def test_stored_paths_hold_no_absolute_prefix(manager, queue):
    manager.save_owed_media(queue)
    text = _owed_file(manager).read_text(encoding="utf-8")

    assert str(manager.output_dir) not in text
    stored = json.loads(text)
    assert stored["version"] == 1 and stored["saved_at"]
    assert all(item["path"].startswith("messages/") for item in stored["items"])
    assert all(item["member_dir"].startswith("messages/") for item in stored["items"])


async def test_item_outside_the_output_directory_is_not_saved(manager, queue, tmp_path):
    queue[0]["path"] = tmp_path / "elsewhere.jpg"

    with capture_logs() as logs:
        assert manager.save_owed_media(queue) is True

    assert [(e["reason"], e["count"]) for e in logs if e["event"] == "owed_media_not_saved"] == [
        ("outside_output_dir", 1)
    ]
    loaded = manager.load_owed_media()
    assert loaded["items"] == queue[1:] and loaded["complete"] is False


async def test_items_without_a_usable_path_are_counted_by_reason(manager, queue):
    del queue[0]["path"]
    queue[1]["path"] = 5

    with capture_logs() as logs:
        manager.save_owed_media(queue)

    assert [(e["reason"], e["count"]) for e in logs if e["event"] == "owed_media_not_saved"] == [
        ("no_path", 1),
        ("bad_path", 1),
    ]
    assert manager.load_owed_media()["complete"] is False


@pytest.mark.parametrize("said", [{}, {"complete": False}, {"complete": "yes"}])
def test_list_that_does_not_say_it_is_complete_is_not(manager, said):
    _write(manager, json.dumps({"version": 1, "items": [], **said}))

    assert manager.load_owed_media() == {**NOTHING_OWED, "complete": False}


def test_duplicate_entries_are_both_kept(manager):
    # The queue comes back as it was saved; process_media_queue and the tracker take shared paths.
    _write_items(manager, GOOD, GOOD)

    loaded = manager.load_owed_media()

    assert len(loaded["items"]) == 2 and loaded["complete"] is True


async def _fetch_without_tracker(manager):
    loaded = manager.load_owed_media()
    assert loaded["complete"] is False  # so, as documented, no tracker is built
    await manager.process_media_queue(_session(200, b"JPEG"), loaded["items"])
    return loaded


async def test_list_older_than_the_hold_is_not_complete(manager, queue):
    manager.save_owed_media(queue)  # run 1 stops here
    second = SyncManager(manager.client, manager.output_dir)
    owed = second.load_owed_media()
    assert owed["complete"] is True
    await second.process_media_queue(_session(200, b"JPEG"), owed["items"][1:])  # the first one fails
    await _sync(second, [*ROWS, _photo(4, T4), _photo(5, T5)])  # killed before it saves its queue
    assert second.sync_state[KEY]["media_hold_release_ts"] == T5

    third = SyncManager(manager.client, manager.output_dir)
    await _fetch_without_tracker(third)

    assert third.sync_state[KEY]["last_sync_ts"] == T1


async def test_list_saved_before_a_sync_with_the_same_release_value_is_not_complete(manager, queue):
    manager.save_owed_media(queue)
    await _sync(manager, ROWS)

    assert manager.sync_state[KEY]["media_hold_release_ts"] == T3
    assert manager.load_owed_media()["complete"] is False


async def test_incomplete_list_saved_again_stays_incomplete(manager, queue):
    manager.save_owed_media(queue)
    document = json.loads(_owed_file(manager).read_text(encoding="utf-8"))
    document["items"][0]["path"] = "../x"
    _write(manager, json.dumps(document, ensure_ascii=False))
    again = SyncManager(manager.client, manager.output_dir)
    loaded = again.load_owed_media()
    assert loaded["complete"] is False

    again.save_owed_media(loaded["items"])
    assert SyncManager(manager.client, manager.output_dir).load_owed_media()["complete"] is False

    again.clear_owed_media()
    fresh = await _sync(again, ROWS)
    again.save_owed_media(fresh)
    assert again.load_owed_media()["complete"] is True


def test_loaded_incomplete_marks_every_later_save_until_clear(manager):
    _write(manager, json.dumps({"version": 1, "items": []}))
    assert manager.load_owed_media()["complete"] is False

    manager.save_owed_media([])
    assert manager.load_owed_media()["complete"] is False

    manager.clear_owed_media()
    manager.save_owed_media([])
    assert manager.load_owed_media()["complete"] is True


async def test_save_without_a_file_that_holds_the_cursor_is_not_complete(manager, queue):
    with capture_logs() as logs:
        manager.save_owed_media(queue[1:])
    assert [e["unknown_members"] for e in logs if e["event"] == "owed_media_saved_incomplete"] == [1]
    assert manager.load_owed_media()["complete"] is False

    manager.clear_owed_media()
    _land(queue[0])  # on disk, so it holds nothing
    manager.save_owed_media(queue[1:])
    assert manager.load_owed_media()["complete"] is True


async def test_hold_this_manager_neither_queued_nor_loaded_is_not_complete(manager, queue):
    other = SyncManager(manager.client, manager.output_dir)
    other.save_owed_media(queue)
    assert other.load_owed_media()["complete"] is False


async def test_whole_list_loaded_and_saved_again_stays_complete(manager, queue):
    manager.save_owed_media(queue)
    again = SyncManager(manager.client, manager.output_dir)
    loaded = again.load_owed_media()

    again.save_owed_media(loaded["items"])
    assert again.load_owed_media()["complete"] is True

    again.save_owed_media(loaded["items"][1:])
    assert again.load_owed_media()["complete"] is False


async def test_member_that_finished_does_not_spoil_the_list_of_the_others(manager, queue):
    other = {"id": 43, "name": "架空 月子"}
    rows = [_photo(11, T1, 43), _photo(12, T2, 43), _text(13, T3, 43)]
    await _sync(manager, rows, member=other, queue=queue)  # three files of 42, then two of 43
    manager.save_owed_media(queue)
    tracker = MediaCursorTracker(manager, queue)
    await manager.process_media_queue(_session(200, b"JPEG"), queue[:3])
    assert tracker.settle(queue[:3]) == {"advanced": 1, "released": 1, "held": 0}  # stopped here

    again = SyncManager(manager.client, manager.output_dir)
    loaded = again.load_owed_media()

    assert (loaded["complete"], loaded["saved"], loaded["items"]) == (True, 3, queue[3:])
    tracker = MediaCursorTracker(again, loaded["items"] + loaded["expired_items"])
    await again.process_media_queue(_session(200, b"JPEG"), loaded["items"])
    assert tracker.settle(loaded["items"]) == {"advanced": 1, "released": 1, "held": 0}
    assert again.sync_state["7_43"]["last_sync_ts"] == T3


def test_entry_pointing_outside_the_archive_is_refused(manager):
    _write_items(manager, {**GOOD, "path": "../../x"})

    assert manager.load_owed_media() == REFUSED_ONE


@pytest.mark.parametrize(
    "bad",
    [
        "not an object",
        None,
        {},
        {"path": "a.jpg", "timestamp": None},
        {**GOOD, "url": 5},
        {**GOOD, "url": ""},
        {"url": GOOD["url"], "timestamp": None},
        {"url": GOOD["url"], "path": "a.jpg"},
        {**GOOD, "path": 5},
        {**GOOD, "path": "/etc/x"},
        {**GOOD, "path": "a/../../x"},
        {**GOOD, "path": "a/../b.jpg"},
        {**GOOD, "path": "."},
        {**GOOD, "path": "a\x00b"},
        {**GOOD, "path": "a\ud800b"},
        {**GOOD, "timestamp": 5},
        {**GOOD, "media_type": 5},
        {**GOOD, "message_id": "1"},
        {**GOOD, "message_id": True},
        {**GOOD, "message_id": 1, "member_dir": 5},
        {**GOOD, "message_id": 1, "member_dir": "../x"},
        {**GOOD, "member_dir": "messages"},
        {**GOOD, "state_key": "7_42"},
        {**GOOD, "message_id": 1, "state_key": 7},
        {**GOOD, "message_id": 1, "state_key": "room"},
        {**GOOD, "path": "sync_state.json"},
        {**GOOD, "path": "other/1.jpg"},
        {**GOOD, "path": "messages"},
        {**GOOD, "path": "messages/file/1.jpg"},  # "file" is a file
        {**GOOD, "path": "messages/file/deeper/1.jpg"},
        {**GOOD, "message_id": 1, "member_dir": "messages/other"},
        {**GOOD, "message_id": 1, "member_dir": GOOD["path"]},
        {**GOOD, "message_id": 1, "member_dir": "."},
        {**GOOD, "path": "C:/x.jpg"},
        {**GOOD, "path": "C:\\x.jpg"},
        {**GOOD, "path": "//server/share/x.jpg"},
        {**GOOD, "path": "\\\\server\\share\\x.jpg"},
    ],
)
def test_malformed_entry_is_refused_and_the_others_are_kept(manager, bad):
    (manager.output_dir / "messages").mkdir(parents=True)
    (manager.output_dir / "messages" / "file").write_bytes(b"x")
    # Written with ASCII escapes, so that a lone surrogate can be in the file.
    _write(manager, json.dumps({"version": 1, "complete": True, "items": [bad, GOOD]}))

    loaded = manager.load_owed_media()

    assert (loaded["total"], loaded["refused"], loaded["complete"]) == (2, 1, False)
    assert loaded["items"] == [{**GOOD, "path": manager.output_dir / GOOD["path"]}]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports an over-long name differently")
def test_folder_name_too_long_to_exist_is_refused(manager):
    (manager.output_dir / "messages").mkdir(parents=True)
    _write_items(manager, {**GOOD, "path": f"messages/{'a' * 300}/1.jpg"})

    assert manager.load_owed_media() == REFUSED_ONE


def test_path_that_leaves_through_a_link_is_refused(manager, tmp_path):
    (manager.output_dir / "messages").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    try:
        (manager.output_dir / "messages" / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    _write_items(
        manager, {**GOOD, "path": "messages/link/x.jpg"}, {**GOOD, "message_id": 1, "member_dir": "messages/link"}
    )

    assert manager.load_owed_media() == {**NOTHING_OWED, "total": 2, "refused": 2, "complete": False}


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("{", "not_json"),
        ("[" * 100_000, "not_json"),
        ("[]", "not_an_object"),
        ('{"version": 2, "items": []}', "version"),
        ('{"version": 1, "items": {}}', "no_item_list"),
    ],
)
def test_damaged_file_reads_as_no_list(manager, text, reason):
    _write(manager, text)

    with capture_logs() as logs:
        assert manager.load_owed_media() == NOTHING_OWED

    assert [(e["event"], e["reason"]) for e in logs] == [("owed_media_unreadable", reason)]


async def test_no_file_and_clear(manager, queue):
    assert manager.load_owed_media() == NOTHING_OWED
    manager.clear_owed_media()  # nothing to remove

    manager.save_owed_media(queue)
    manager.clear_owed_media()

    assert not _owed_file(manager).exists()


def test_clear_removes_the_temp_files_of_a_killed_save(manager):
    _write(manager, "{}")
    leftover = manager.output_dir / "media_owed.0123abcd.tmp"
    other = manager.output_dir / "sync_state.0123abcd.tmp"
    leftover.write_text("signed links", encoding="utf-8")
    other.write_text("x", encoding="utf-8")

    manager.clear_owed_media()

    assert not _owed_file(manager).exists() and not leftover.exists()
    assert other.exists()


def test_list_is_removed_when_the_temp_files_cannot_be_listed(manager, monkeypatch):
    _write(manager, "{}")
    monkeypatch.setattr("pathlib.Path.glob", MagicMock(side_effect=PermissionError("denied")))

    with capture_logs() as logs:
        manager.clear_owed_media()

    assert not _owed_file(manager).exists()
    assert [e["event"] for e in logs] == ["owed_media_not_cleared"]


def test_failed_write_read_and_removal_are_not_raised(manager):
    _owed_file(manager).mkdir(parents=True)  # a folder where the file belongs

    assert manager.save_owed_media([]) is False
    with capture_logs() as logs:
        assert manager.load_owed_media() == NOTHING_OWED
        manager.clear_owed_media()

    assert [e["event"] for e in logs] == ["owed_media_unreadable", "owed_media_not_cleared"]


def test_full_drive_is_raised_by_save(manager, monkeypatch):
    manager.output_dir.mkdir(parents=True)
    monkeypatch.setattr(manager_module, "fsync_if_supported", MagicMock(side_effect=OSError(errno.ENOSPC, "full")))

    with pytest.raises(StorageFullError):
        manager.save_owed_media([])

    assert not _owed_file(manager).exists()


async def test_dead_links_count_nothing_and_the_cursor_still_holds(manager, queue):
    manager.save_owed_media(queue)
    again = SyncManager(manager.client, manager.output_dir)
    loaded = again.load_owed_media()
    run = MediaRun()

    await again.process_media_queue(_session(403), loaded["items"], run=run)

    assert again.settle_media_run(run) == {"held": 3, "fetched": 0, "counted": 0}
    assert again.sync_state[KEY]["last_sync_ts"] == T1

    # The next history read starts there and queues the files again, with their fresh links.
    fresh = [{**row, "file": f"{row['file']}?sig=fresh"} for row in ROWS]
    again.client.get_messages = AsyncMock(return_value=fresh)
    requeued = await _sync(again, None)

    assert again.client.get_messages.await_args.kwargs["since_ts"] == T1
    assert [item["url"] for item in requeued] == [row["file"] for row in fresh]


async def test_folder_that_cannot_be_created_fails_only_its_own_item(manager, monkeypatch):
    monkeypatch.setattr(manager_module, "get_media_dimensions", lambda path, media_type: (10, 20))
    member_dir = manager.output_dir / "messages" / "花子"
    member_dir.mkdir(parents=True)
    (member_dir / "file").write_bytes(b"x")
    good = {
        "url": "https://cdn.example.com/1.jpg?sig=SECRET",
        "path": member_dir / "picture" / "1.jpg",
        "timestamp": T1,
        "message_id": 1,
        "media_type": "picture",
        "member_dir": member_dir,
    }
    bad = {**good, "path": member_dir / "file" / "2.jpg", "message_id": 2}
    done: list[bool] = []

    with capture_logs() as logs:
        metadata = await manager.process_media_queue(_session(200, b"JPEG"), [bad, good], item_callback=done.append)

    assert metadata == {member_dir: {1: {"width": 10, "height": 20}}}
    assert good["path"].read_bytes() == b"JPEG" and sorted(done) == [False, True]
    assert [e["event"] for e in logs] == ["Download folder not created"]
    assert "SECRET" not in str(logs)


async def test_owed_files_that_arrive_release_the_cursor(manager, queue):
    manager.save_owed_media(queue)
    again = SyncManager(manager.client, manager.output_dir)
    items = again.load_owed_media()["items"]
    tracker = MediaCursorTracker(again, items)

    await again.process_media_queue(_session(200, b"JPEG"), items)

    assert tracker.settle(items) == {"advanced": 1, "released": 1, "held": 0}
    assert again.sync_state[f"{GROUP['id']}_{MEMBER['id']}"]["last_sync_ts"] == T3
