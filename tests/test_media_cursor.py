"""The cursor that queued media holds back moves on as the files land (``MediaCursorTracker``)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

import pysaka.manager as manager_module
from pysaka.client import Client, Group
from pysaka.config import MEDIA_GIVE_UP_TRIES
from pysaka.exceptions import StorageFullError
from pysaka.manager import MediaCursorTracker, MediaRun, SyncManager

GROUP = {"id": 7, "name": "架空 花子"}
MEMBER = {"id": 42, "name": "架空 花子"}
KEY = "7_42"
T1 = "2026-01-01T00:00:00Z"
T2 = "2026-01-02T00:00:00Z"
T3 = "2026-01-03T00:00:00Z"
T4 = "2026-01-04T00:00:00Z"
START = datetime(2026, 2, 1, tzinfo=timezone.utc)
NOTHING = {"advanced": 0, "released": 0, "held": 0}


def _text(i, ts, member_id=42):
    return {"id": i, "type": "text", "text": f"こんにちは {i} 🎉", "member_id": member_id, "published_at": ts}


def _photo(i, ts, member_id=42):
    return {**_text(i, ts, member_id), "type": "picture", "file": f"https://cdn.example.com/{i}.jpg"}


ROWS = [_photo(1, T1), _photo(2, T2), _text(3, T3)]


@pytest.fixture
def manager(tmp_path):
    client = MagicMock(spec=Client)
    client.group = Group.HINATAZAKA46
    return SyncManager(client, tmp_path)


async def _sync(manager, rows, *, member=MEMBER, queue=None, **kwargs):
    """The messages of one sync; returns the media it queued."""
    queue = [] if queue is None else queue
    await manager.sync_member(AsyncMock(), GROUP, member, queue, prefetched_messages=rows, **kwargs)
    return queue


def _land(*items):
    for item in items:
        item["path"].write_bytes(b"JPEG")


def _break_row(monkeypatch, message_id):
    """The row with this id fails to normalize."""
    original = manager_module.normalize_message

    def normalize(msg):
        if msg["id"] == message_id:
            raise ValueError("broken row")
        return original(msg)

    monkeypatch.setattr(manager_module, "normalize_message", normalize)


async def test_hold_is_recorded_with_the_value_to_release_to(manager):
    await _sync(manager, ROWS)

    entry = manager.sync_state[KEY]
    assert entry["last_sync_ts"] == T1 and entry["media_hold_release_ts"] == T3
    assert json.loads(manager.state_file.read_text(encoding="utf-8"))[KEY] == entry


async def test_no_hold_is_recorded_when_only_the_newest_message_waits_for_media(manager):
    queue = await _sync(manager, [_text(1, T1), _photo(2, T2)])

    assert manager.sync_state[KEY]["last_sync_ts"] == T2
    assert "media_hold_release_ts" not in manager.sync_state[KEY]
    _land(*queue)
    assert MediaCursorTracker(manager, queue).settle(queue) == NOTHING


async def test_next_sync_removes_a_hold_that_no_longer_applies(manager):
    _land(*await _sync(manager, ROWS))  # and no tracker

    assert await _sync(manager, ROWS) == []
    assert manager.sync_state[KEY]["last_sync_ts"] == T3
    assert "media_hold_release_ts" not in manager.sync_state[KEY]


async def test_recorded_and_dropped_holds_are_logged(manager):
    with capture_logs() as logs:
        queue = await _sync(manager, ROWS)
    line = {"event": "media_cursor_hold", "log_level": "info", "state_key": KEY}
    assert [e for e in logs if e["event"] == "media_cursor_hold"] == [{**line, "queued": 2, "held": True}]

    _land(*queue)
    with capture_logs() as logs:
        await _sync(manager, ROWS)
        await _sync(manager, ROWS)  # nothing held any more: no line
    assert [e for e in logs if e["event"] == "media_cursor_hold"] == [{**line, "queued": 0, "held": False}]


async def test_all_media_on_disk_releases_the_cursor_to_the_newest(manager):
    queue = await _sync(manager, ROWS)
    tracker = MediaCursorTracker(manager, queue)
    _land(*queue)

    with capture_logs() as logs:
        assert tracker.settle(queue) == {"advanced": 1, "released": 1, "held": 0}

    entry = manager.sync_state[KEY]
    assert entry["last_sync_ts"] == T3 and "media_hold_release_ts" not in entry
    assert entry["total_messages"] == 3
    assert json.loads(manager.state_file.read_text(encoding="utf-8"))[KEY] == entry
    assert logs == [{"event": "media_cursor_settled", "log_level": "info", "advanced": 1, "released": 1, "held": 0}]


async def test_cursor_stops_at_the_oldest_file_still_missing(manager):
    queue = await _sync(manager, ROWS)
    tracker = MediaCursorTracker(manager, queue)
    _land(queue[0])

    assert tracker.settle(queue) == {"advanced": 1, "released": 0, "held": 1}
    assert manager.sync_state[KEY]["last_sync_ts"] == T2
    assert manager.sync_state[KEY]["media_hold_release_ts"] == T3

    # Stopping at the missing file is enough for the next sync to ask for it again.
    assert [item["message_id"] for item in await _sync(manager, ROWS)] == [2]


async def test_empty_file_keeps_holding(manager):
    queue = await _sync(manager, ROWS)
    queue[0]["path"].write_bytes(b"")
    _land(queue[1])

    assert MediaCursorTracker(manager, queue).settle(queue) == {"advanced": 0, "released": 0, "held": 1}
    assert manager.sync_state[KEY]["last_sync_ts"] == T1


async def test_items_not_yet_processed_keep_holding(manager):
    queue = await _sync(manager, ROWS)
    tracker = MediaCursorTracker(manager, queue)
    _land(queue[1])

    assert tracker.settle([queue[1]]) == {"advanced": 0, "released": 0, "held": 1}
    assert manager.sync_state[KEY]["last_sync_ts"] == T1

    _land(queue[0])
    assert tracker.settle([queue[0]]) == {"advanced": 1, "released": 1, "held": 0}
    assert manager.sync_state[KEY]["last_sync_ts"] == T3


async def test_every_file_of_one_timestamp_must_land(manager):
    queue = await _sync(manager, [_photo(1, T1), _photo(2, T1), _text(3, T3)])
    tracker = MediaCursorTracker(manager, queue)

    _land(queue[0])
    assert tracker.settle([queue[0]]) == {"advanced": 0, "released": 0, "held": 1}
    assert manager.sync_state[KEY]["last_sync_ts"] == T1

    _land(queue[1])
    assert tracker.settle([queue[1]]) == {"advanced": 1, "released": 1, "held": 0}
    assert manager.sync_state[KEY]["last_sync_ts"] == T3


async def test_items_that_share_a_path_stop_holding_together(manager):
    queue = await _sync(manager, ROWS)
    whole = [*queue, dict(queue[0])]
    tracker = MediaCursorTracker(manager, whole)
    _land(*queue)

    assert tracker.settle(queue) == {"advanced": 1, "released": 1, "held": 0}
    assert tracker.settle([whole[-1]]) == NOTHING
    assert manager.sync_state[KEY]["last_sync_ts"] == T3


async def test_message_without_a_timestamp_keeps_the_cursor_at_the_start(manager):
    queue = await _sync(manager, [_photo(1, None), _photo(2, T2), _text(3, T3)])
    tracker = MediaCursorTracker(manager, queue)
    _land(queue[1])

    assert tracker.settle(queue) == {"advanced": 0, "released": 0, "held": 1}
    assert manager.sync_state[KEY]["last_sync_ts"] == ""


async def test_next_sync_reads_only_from_the_released_cursor(manager):
    queue = await _sync(manager, ROWS)
    _land(*queue)
    MediaCursorTracker(manager, queue).settle(queue)

    manager.client.get_messages = AsyncMock(return_value=[ROWS[2]])
    await _sync(manager, None)

    assert manager.client.get_messages.await_args.kwargs["since_ts"] == T3


async def test_cursor_never_passes_a_message_that_failed_to_normalise(manager, monkeypatch):
    _break_row(monkeypatch, 2)
    queue = await _sync(manager, [_photo(1, T1), _text(2, T2), _photo(3, T3), _text(4, T4)])
    tracker = MediaCursorTracker(manager, queue)
    _land(*queue)

    assert tracker.settle(queue) == {"advanced": 1, "released": 1, "held": 0}
    assert manager.sync_state[KEY]["last_sync_ts"] == T2


async def test_sync_that_was_not_written_cannot_release_the_hold_of_an_earlier_one(manager, monkeypatch):
    await _sync(manager, ROWS)
    _break_row(monkeypatch, 2)  # so its photo is not queued now, and is still missing
    monkeypatch.setattr(manager, "_locked_update", lambda path, mutate, **kwargs: (False, ([], [], False)))
    queue = await _sync(manager, ROWS)
    assert [item["message_id"] for item in queue] == [1]
    _land(*queue)

    assert MediaCursorTracker(manager, queue).settle(queue) == NOTHING
    assert manager.sync_state[KEY]["last_sync_ts"] == T1


async def test_settle_never_lowers_a_cursor_and_saves_once(manager):
    other = {"id": 43, "name": "架空 月子"}
    queue = await _sync(manager, ROWS)
    await _sync(manager, [_photo(11, T1, 43), _text(12, T2, 43)], member=other, queue=queue)
    tracker = MediaCursorTracker(manager, queue)
    _land(*queue)
    manager.sync_state[KEY]["last_sync_ts"] = T4
    manager.save_sync_state = MagicMock(return_value=True)

    assert tracker.settle(queue) == {"advanced": 1, "released": 2, "held": 0}
    assert manager.sync_state[KEY]["last_sync_ts"] == T4
    assert manager.sync_state["7_43"]["last_sync_ts"] == T2
    manager.save_sync_state.assert_called_once_with()

    assert tracker.settle(queue) == NOTHING
    manager.save_sync_state.assert_called_once_with()


async def test_settle_that_changes_nothing_does_not_save_or_log(manager):
    queue = await _sync(manager, ROWS)
    tracker = MediaCursorTracker(manager, queue)
    manager.save_sync_state = MagicMock(return_value=True)

    with capture_logs() as logs:
        assert tracker.settle(queue) == {"advanced": 0, "released": 0, "held": 1}
        assert tracker.settle([]) == NOTHING

    assert logs == []
    manager.save_sync_state.assert_not_called()


async def test_items_of_other_callers_are_left_alone(manager):
    queue = await _sync(manager, ROWS)
    unkeyed = {k: v for k, v in queue[0].items() if k != "state_key"}
    tracker = MediaCursorTracker(manager, [*queue, unkeyed])
    _land(*queue)

    assert tracker.settle([unkeyed]) == NOTHING
    assert MediaCursorTracker(manager, []).settle(queue) == NOTHING  # it knows nothing about these files
    assert manager.sync_state[KEY]["last_sync_ts"] == T1


async def test_full_drive_is_raised_by_settle(manager):
    queue = await _sync(manager, ROWS)
    _land(*queue)
    manager.save_sync_state = MagicMock(side_effect=StorageFullError("full"))

    with pytest.raises(StorageFullError):
        MediaCursorTracker(manager, queue).settle(queue)


@pytest.mark.parametrize(
    ("record", "url", "released"),
    [
        ({"reason": "http_404", "given_up_at": T4}, "https://cdn.example.com/1.jpg", True),
        ({"reason": "http_404", "given_up_at": None}, "https://cdn.example.com/1.jpg", False),
        ({"reason": "scheme", "given_up_at": T4}, "ftp://cdn.example.com/1.jpg", True),
        # Given up for its old URL, queued again for an acceptable one, and that download failed.
        ({"reason": "scheme", "given_up_at": T4}, "https://cdn.example.com/1.jpg", False),
    ],
)
async def test_given_up_file_stops_holding_by_the_rule_of_the_next_sync(manager, record, url, released):
    rows = [{**_photo(1, T1), "file": url}, _text(2, T2)]
    queue = await _sync(manager, rows)
    tracker = MediaCursorTracker(manager, queue)
    manager.sync_state[KEY]["unavailable_media"] = {"1": record}

    result = tracker.settle(queue)

    assert result == {"advanced": int(released), "released": int(released), "held": int(not released)}
    assert manager.sync_state[KEY]["last_sync_ts"] == (T2 if released else T1)
    assert await _sync(manager, rows) == ([] if released else queue)  # both places agree


async def test_file_given_up_by_the_media_queue_releases_the_cursor_in_the_same_sync(manager, time_machine):
    manager.client.download_file = AsyncMock(return_value=False)
    manager.client.take_unavailable_reason = MagicMock(return_value="http_404")
    rows = [_photo(1, T1), _text(2, T2)]

    for n in range(MEDIA_GIVE_UP_TRIES):
        time_machine.move_to(START + timedelta(days=n), tick=False)
        queue = await _sync(manager, rows)
        tracker = MediaCursorTracker(manager, queue)
        await manager.process_media_queue(MagicMock(), queue)
        last = n == MEDIA_GIVE_UP_TRIES - 1
        assert tracker.settle(queue) == {"advanced": int(last), "released": int(last), "held": int(not last)}

    assert manager.sync_state[KEY]["last_sync_ts"] == T2
    assert [item["message_id"] for item in manager.given_up_media()] == [1]


async def test_file_that_answers_403_releases_the_cursor_at_the_settle_after_the_run(manager, time_machine):
    """The order of docs/API.md: download, settle, ``settle_media_run``, settle the whole queue."""

    async def download(session, url, path, timestamp):
        if path.name.startswith("1."):
            return False
        path.write_bytes(b"JPEG")
        return True

    manager.client.download_file = AsyncMock(side_effect=download)
    manager.client.take_unavailable_reason = MagicMock(
        side_effect=lambda path, *, include_conditional=False: "http_403" if include_conditional else None
    )
    newest = "2026-01-20T00:00:00Z"
    rows = [_photo(1, T1), _text(99, newest)]

    for n in range(MEDIA_GIVE_UP_TRIES):
        time_machine.move_to(START + timedelta(days=n), tick=False)
        rows.append(_photo(10 + n, f"2026-01-{10 + n}T00:00:00Z"))  # the file this run fetches
        queue = await _sync(manager, rows)
        assert sorted(item["message_id"] for item in queue) == [1, 10 + n]
        tracker, run = MediaCursorTracker(manager, queue), MediaRun()

        await manager.process_media_queue(MagicMock(), queue, run=run)
        assert tracker.settle(queue) == {"advanced": 0, "released": 0, "held": 1}  # a 403 is only held so far
        assert manager.settle_media_run(run) == {"held": 1, "fetched": 1, "counted": 1}

        last = n == MEDIA_GIVE_UP_TRIES - 1
        assert tracker.settle(queue) == {"advanced": int(last), "released": int(last), "held": int(not last)}
        assert manager.sync_state[KEY]["last_sync_ts"] == (newest if last else T1)

    assert "media_hold_release_ts" not in manager.sync_state[KEY]
    assert [(item["message_id"], item["reason"]) for item in manager.given_up_media()] == [(1, "http_403")]
    assert await _sync(manager, rows) == []


async def test_file_older_than_the_cursor_does_not_hold_it_after_a_history_scan(manager):
    await _sync(manager, [_text(2, T2)])
    rows = [_photo(1, T1), _text(2, T2), _photo(3, T3), _text(4, T4)]
    queue = await _sync(manager, rows, ignore_cursor=True)
    assert [item["message_id"] for item in queue] == [1, 3]
    assert manager.sync_state[KEY]["last_sync_ts"] == T3  # message 1 does not count, see sync_member
    tracker = MediaCursorTracker(manager, queue)
    _land(queue[1])

    assert tracker.settle(queue) == {"advanced": 1, "released": 1, "held": 0}
    assert manager.sync_state[KEY]["last_sync_ts"] == T4


async def test_hold_of_a_later_sync_is_left_alone(manager):
    rows = [_photo(1, T1), _text(2, T2)]
    queue = await _sync(manager, rows)
    tracker = MediaCursorTracker(manager, queue)
    await _sync(manager, [*rows, _photo(3, T3), _text(4, T4)])  # its media is in another queue
    _land(*queue)

    with capture_logs() as logs:
        assert tracker.settle(queue) == NOTHING

    assert manager.sync_state[KEY]["last_sync_ts"] == T1
    assert manager.sync_state[KEY]["media_hold_release_ts"] == T4
    assert logs == [{"event": "media_cursor_skipped", "log_level": "debug", "reason": "hold_replaced", "count": 1}]


def test_tracker_is_exported_from_the_package():
    import pysaka

    assert pysaka.MediaCursorTracker is MediaCursorTracker
    assert "MediaCursorTracker" in pysaka.__all__
