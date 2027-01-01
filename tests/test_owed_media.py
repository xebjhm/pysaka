"""The media still owed is saved between runs (``SyncManager.save_owed_media`` and friends)."""

import errno
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs
from test_media_cursor import GROUP, KEY, MEMBER, START, T1, T2, T3, _land, _photo, _sync
from test_media_give_up import _session

import pysaka
import pysaka.manager as manager_module
from pysaka import url_lifetime_seconds
from pysaka.client import Client, Group
from pysaka.exceptions import StorageFullError
from pysaka.manager import MediaCursorTracker, MediaRun, SyncManager

ROWS = [_photo(1, T1), _photo(2, T2), _photo(3, T3)]
NOTHING_OWED = {"items": [], "total": 0, "saved": 0, "expired": 0, "refused": 0}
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
    _write(manager, json.dumps({"version": 1, "items": list(items)}, ensure_ascii=False))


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

    assert loaded == {**NOTHING_OWED, "total": 3, "expired": 3}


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

    assert [e["count"] for e in logs if e["event"] == "owed_media_not_saved"] == [1]
    assert manager.load_owed_media()["items"] == queue[1:]


def test_entry_pointing_outside_the_archive_is_refused(manager):
    _write_items(manager, {**GOOD, "path": "../../x"})

    assert manager.load_owed_media() == {**NOTHING_OWED, "total": 1, "refused": 1}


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
    ],
)
def test_malformed_entry_is_refused_and_the_others_are_kept(manager, bad):
    manager.output_dir.mkdir(parents=True)
    # Written with ASCII escapes, so that a lone surrogate can be in the file.
    _write(manager, json.dumps({"version": 1, "items": [bad, GOOD]}))

    loaded = manager.load_owed_media()

    assert (loaded["total"], loaded["refused"]) == (2, 1)
    assert loaded["items"] == [{**GOOD, "path": manager.output_dir / GOOD["path"]}]


def test_path_that_leaves_through_a_link_is_refused(manager, tmp_path):
    manager.output_dir.mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    try:
        (manager.output_dir / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    _write_items(manager, {**GOOD, "path": "link/x.jpg"}, {**GOOD, "message_id": 1, "member_dir": "link"})

    assert manager.load_owed_media() == {**NOTHING_OWED, "total": 2, "refused": 2}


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


async def test_owed_files_that_arrive_release_the_cursor(manager, queue):
    manager.save_owed_media(queue)
    again = SyncManager(manager.client, manager.output_dir)
    items = again.load_owed_media()["items"]
    tracker = MediaCursorTracker(again, items)

    await again.process_media_queue(_session(200, b"JPEG"), items)

    assert tracker.settle(items) == {"advanced": 1, "released": 1, "held": 0}
    assert again.sync_state[f"{GROUP['id']}_{MEMBER['id']}"]["last_sync_ts"] == T3
