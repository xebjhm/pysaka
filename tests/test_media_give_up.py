"""Media that does not exist any more stops holding the cursor back, and stays visible."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from pysaka.client import Client, Group
from pysaka.config import MEDIA_GIVE_UP_INTERVAL, MEDIA_GIVE_UP_TRIES
from pysaka.manager import SyncManager

GROUP = {"id": 79, "name": "架空 花子"}
MEMBER = {"id": 134, "name": "架空 花子"}
KEY = "79_134"
PICTURE_TS = "2026-01-02T00:00:00Z"
NEWEST_TS = "2026-01-03T00:00:00Z"
START = datetime(2026, 2, 1, tzinfo=timezone.utc)
URL = "https://cdn.example.com/p.jpg?sig=SECRETURL"


def _rows(url=URL):
    base = {"member_id": 134, "text": "こんにちは 🎉"}
    return [
        {"id": 100, "type": "text", "published_at": "2026-01-01T00:00:00Z", **base},
        {"id": 101, "type": "picture", "file": url, "published_at": PICTURE_TS, **base},
        {"id": 102, "type": "text", "published_at": NEWEST_TS, **base},
    ]


def _answer(status, body=b""):
    resp = MagicMock()
    resp.status = status
    resp.headers = {}
    resp.read = AsyncMock(return_value=body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _session(status, body=b""):
    session = MagicMock()
    session.get = MagicMock(side_effect=lambda *a, **kw: _answer(status, body))
    return session


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())


@pytest.fixture
def manager(tmp_path):
    return SyncManager(Client(Group.HINATAZAKA46, access_token="t"), tmp_path)


async def _sync(manager, status, body=b"", url=URL):
    """One sync: the messages, then their media. Returns how many files were asked for."""
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_rows(url))
    await manager.process_media_queue(_session(status, body), queue)
    return len(queue)


async def _try_until_given_up(manager, time_machine, status=404, url=URL):
    for n in range(MEDIA_GIVE_UP_TRIES):
        time_machine.move_to(START + timedelta(days=n), tick=False)
        assert await _sync(manager, status, url=url) == 1
        assert manager.get_last_ts(79, 134) == PICTURE_TS  # still held


@pytest.mark.parametrize(
    ("status", "url", "reason"),
    [(404, URL, "http_404"), (410, URL, "http_410"), (200, "ftp://cdn.example.com/p.jpg", "scheme")],
)
async def test_media_that_never_arrives_is_given_up_and_the_cursor_moves_on(manager, time_machine, status, url, reason):
    with capture_logs() as logs:
        await _try_until_given_up(manager, time_machine, status, url)
    (entry,) = [e for e in logs if e["event"] == "Media given up"]
    assert entry["message_id"] == 101 and entry["reason"] == reason and entry["log_level"] == "warning"

    assert await _sync(manager, status, url=url) == 0  # not asked for again
    assert manager.get_last_ts(79, 134) == NEWEST_TS

    (item,) = manager.given_up_media()
    assert (item["group_id"], item["member_id"], item["message_id"]) == (79, 134, 101)
    assert (item["reason"], item["tries"], item["timestamp"]) == (reason, MEDIA_GIVE_UP_TRIES, PICTURE_TS)
    assert item["given_up_at"]


async def test_given_up_media_survives_a_restart_and_is_still_listed_as_missing(manager, time_machine):
    await _try_until_given_up(manager, time_machine)
    await _sync(manager, 404)

    again = SyncManager(manager.client, manager.output_dir)
    assert [i["message_id"] for i in again.given_up_media()] == [101]
    scan = again.scan_member_media(again._member_dir_path(GROUP, MEMBER))
    assert [m["message_id"] for m in scan["missing"]] == [101]
    assert "SECRETURL" not in again.state_file.read_text(encoding="utf-8")


async def test_tries_close_together_count_once(manager, time_machine):
    time_machine.move_to(START, tick=False)
    for _ in range(MEDIA_GIVE_UP_TRIES * 3):
        await _sync(manager, 404)
    time_machine.move_to(START + timedelta(seconds=MEDIA_GIVE_UP_INTERVAL - 1), tick=False)
    await _sync(manager, 404)

    assert manager.sync_state[KEY]["unavailable_media"]["101"]["tries"] == 1
    assert manager.given_up_media() == []
    assert manager.get_last_ts(79, 134) == PICTURE_TS


@pytest.mark.parametrize("status", [403, 500, 503])
async def test_failure_that_may_pass_never_counts(manager, time_machine, status):
    for n in range(MEDIA_GIVE_UP_TRIES * 2):
        time_machine.move_to(START + timedelta(days=n), tick=False)
        assert await _sync(manager, status) == 1

    assert not manager.sync_state[KEY].get("unavailable_media")
    assert manager.get_last_ts(79, 134) == PICTURE_TS


async def test_media_given_up_for_its_url_is_asked_for_again_with_a_good_one(manager, time_machine):
    await _try_until_given_up(manager, time_machine, url="ftp://cdn.example.com/p.jpg")
    assert await _sync(manager, 404) == 1  # the row came back with an acceptable URL
    record = manager.sync_state[KEY]["unavailable_media"]["101"]
    assert (record["reason"], record["tries"], record["given_up_at"]) == ("http_404", 1, None)

    await _sync(manager, 200, b"JPEG")
    assert manager.sync_state[KEY]["unavailable_media"] == {}
    assert manager.given_up_media() == []


async def test_refused_redirect_counts_as_a_try(manager, time_machine):
    time_machine.move_to(START, tick=False)
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_rows())
    cm = _answer(302)
    cm.__aenter__.return_value.headers = {"Location": "http://10.0.0.1/login"}
    session = MagicMock()
    session.get = MagicMock(return_value=cm)
    await manager.process_media_queue(session, queue)
    assert manager.sync_state[KEY]["unavailable_media"]["101"]["reason"] == "redirect_ip_literal"


@pytest.mark.parametrize(
    ("headers", "reason"),
    [({"Location": "http://10.0.0.1/login"}, "redirect_ip_literal"), ({}, "redirect_without_location")],
)
async def test_media_behind_a_refused_redirect_is_given_up(manager, time_machine, headers, reason):
    answer = _answer(302)
    answer.__aenter__.return_value.headers = headers
    session = MagicMock()
    session.get = MagicMock(return_value=answer)

    for n in range(MEDIA_GIVE_UP_TRIES):
        time_machine.move_to(START + timedelta(seconds=n * MEDIA_GIVE_UP_INTERVAL), tick=False)
        assert manager.given_up_media() == []
        queue: list = []
        await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_rows())
        assert [item["message_id"] for item in queue] == [101]
        await manager.process_media_queue(session, queue)
        assert manager.sync_state[KEY]["unavailable_media"]["101"]["tries"] == n + 1

    (item,) = manager.given_up_media()
    assert (item["message_id"], item["reason"], item["tries"]) == (101, reason, MEDIA_GIVE_UP_TRIES)
    queue = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_rows())
    assert queue == []
    assert manager.get_last_ts(79, 134) == NEWEST_TS


async def test_counted_try_is_saved_without_another_sync(manager, time_machine):
    """The sync saves before the media are asked for, so the media phase must save its count."""
    time_machine.move_to(START, tick=False)
    await _sync(manager, 404)

    stored = json.loads(manager.state_file.read_text(encoding="utf-8"))
    record = stored[KEY]["unavailable_media"]["101"]
    assert (record["reason"], record["tries"]) == ("http_404", 1)


async def test_late_success_drops_the_count(manager, time_machine):
    time_machine.move_to(START, tick=False)
    await _sync(manager, 404)
    await _sync(manager, 200, b"JPEG")

    stored = json.loads(manager.state_file.read_text(encoding="utf-8"))
    assert stored[KEY]["unavailable_media"] == {}
    await _sync(manager, 404)
    assert manager.get_last_ts(79, 134) == NEWEST_TS


async def test_file_repaired_after_it_was_given_up_is_no_longer_reported(manager, time_machine):
    await _try_until_given_up(manager, time_machine)
    file = manager._member_dir_path(GROUP, MEMBER) / "picture" / "101.jpg"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"JPEG")
    assert manager.given_up_media() == []


@pytest.mark.parametrize(
    "damaged",
    ["text", {"101": "text"}, {"x": {}}, {"101": {"tries": "many", "last_try_at": 5}}, {"101": {"tries": 3}}],
)
async def test_damaged_record_starts_a_new_count(manager, time_machine, damaged):
    time_machine.move_to(START, tick=False)
    await _sync(manager, 404)
    manager.sync_state[KEY]["unavailable_media"] = damaged
    assert manager.given_up_media() == []
    await _sync(manager, 404)
    assert manager.sync_state[KEY]["unavailable_media"]["101"]["tries"] == 1


async def test_client_forgets_why_a_download_failed_once_it_succeeds(client, tmp_path):
    target = tmp_path / "101.jpg"
    assert await client.download_file(_session(404), URL, target) is False
    assert await client.download_file(_session(200, b"JPEG"), URL, target) is True
    assert client.take_unavailable_reason(target) is None
