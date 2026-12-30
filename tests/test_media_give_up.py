"""Media that does not exist any more stops holding the cursor back, and stays visible."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from pysaka.client import Client, Group
from pysaka.config import MEDIA_GIVE_UP_INTERVAL, MEDIA_GIVE_UP_TRIES
from pysaka.manager import MediaRun, SyncManager

GROUP = {"id": 79, "name": "架空 花子"}
MEMBER = {"id": 134, "name": "架空 花子"}
KEY = "79_134"
PICTURE_TS = "2026-01-02T00:00:00Z"
NEWEST_TS = "2026-01-03T00:00:00Z"
START = datetime(2026, 2, 1, tzinfo=timezone.utc)
URL = "https://cdn.example.com/p.jpg?sig=SECRETURL"
OTHER_URL = "https://cdn.example.com/q.jpg?sig=SECRETURL"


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


# --- A 403 counts only beside a file that was fetched in the same sync (MediaRun) ---


def _session_by_file(**statuses):
    """Answers by the file name in the URL (``p=403, q=200``); a 200 carries a body."""

    def get(url, **_kwargs):
        status = statuses[url.split("?")[0].rsplit("/", 1)[-1].split(".")[0]]
        return _answer(status, b"JPEG" if status == 200 else b"")

    session = MagicMock()
    session.get = MagicMock(side_effect=get)
    return session


async def _queue(manager):
    """The messages of one sync; returns the media it queued (the picture of message 101)."""
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_rows())
    return queue


def _other_file(manager, name="q"):
    """A queue item for another file, as a caller adds its own: no ``state_key``."""
    return {
        "url": OTHER_URL,
        "path": manager.output_dir / "other" / f"{name}.jpg",
        "timestamp": None,
        "message_id": 900,
        "media_type": "picture",
    }


@pytest.mark.parametrize(("status", "held"), [(403, 1), (500, 0)])
async def test_403_in_a_run_that_fetched_nothing_never_counts(manager, time_machine, status, held):
    for n in range(MEDIA_GIVE_UP_TRIES * 2):
        time_machine.move_to(START + timedelta(days=n), tick=False)
        run = MediaRun()
        await manager.process_media_queue(_session(status), await _queue(manager), run=run)
        assert manager.settle_media_run(run) == {"held": held, "fetched": 0, "counted": 0}

    assert not manager.sync_state[KEY].get("unavailable_media")
    assert manager.get_last_ts(79, 134) == PICTURE_TS


async def test_403_beside_a_fetched_file_is_counted_and_given_up(manager, time_machine):
    session = _session_by_file(p=403, q=200)
    with capture_logs() as logs:
        for n in range(MEDIA_GIVE_UP_TRIES):
            time_machine.move_to(START + timedelta(days=n), tick=False)
            queue = await _queue(manager)
            assert [item["message_id"] for item in queue] == [101]  # still asked for
            run = MediaRun()
            await manager.process_media_queue(session, [*queue, _other_file(manager, f"q{n}")], run=run)
            assert manager.settle_media_run(run) == {"held": 1, "fetched": 1, "counted": 1}
            assert manager.sync_state[KEY]["unavailable_media"]["101"]["tries"] == n + 1

    counted = [e for e in logs if e["event"] in ("Media unavailable", "Media given up")]
    assert [e["event"] for e in counted] == ["Media unavailable"] * (MEDIA_GIVE_UP_TRIES - 1) + ["Media given up"]
    assert {(e["message_id"], e["reason"], e["log_level"]) for e in counted} == {(101, "http_403", "warning")}

    assert await _queue(manager) == []  # not asked for again
    assert manager.get_last_ts(79, 134) == NEWEST_TS
    (item,) = manager.given_up_media()
    assert (item["message_id"], item["reason"], item["tries"]) == (101, "http_403", MEDIA_GIVE_UP_TRIES)


async def test_403_tries_close_together_count_once(manager, time_machine):
    session = _session_by_file(p=403, q=200)
    for n, seconds in enumerate([0, 60, MEDIA_GIVE_UP_INTERVAL - 1]):
        time_machine.move_to(START + timedelta(seconds=seconds), tick=False)
        run = MediaRun()
        await manager.process_media_queue(session, [*await _queue(manager), _other_file(manager, f"q{n}")], run=run)
        assert manager.settle_media_run(run) == {"held": 1, "fetched": 1, "counted": 1 if n == 0 else 0}

    assert manager.sync_state[KEY]["unavailable_media"]["101"]["tries"] == 1
    assert manager.given_up_media() == []


@pytest.mark.parametrize("fetch_first", [False, True])
async def test_403_and_fetch_in_different_calls_of_one_run_count_at_the_settle(manager, time_machine, fetch_first):
    """SakaDesk hands the queue over in chunks: one call cannot know what another fetched."""
    time_machine.move_to(START, tick=False)
    session = _session_by_file(p=403, q=200)
    chunks = [await _queue(manager), [_other_file(manager)]]
    run = MediaRun()
    for chunk in reversed(chunks) if fetch_first else chunks:
        await manager.process_media_queue(session, chunk, run=run)
    assert not manager.sync_state[KEY].get("unavailable_media")  # nothing is counted before the settle

    with capture_logs() as logs:
        assert manager.settle_media_run(run) == {"held": 1, "fetched": 1, "counted": 1}
    (settled,) = [e for e in logs if e["event"] == "Media run settled"]
    assert settled == {"event": "Media run settled", "log_level": "info", "held": 1, "fetched": 1, "counted": 1}
    stored = json.loads(manager.state_file.read_text(encoding="utf-8"))
    record = stored[KEY]["unavailable_media"]["101"]
    assert (record["reason"], record["tries"], record["given_up_at"]) == ("http_403", 1, None)

    assert manager.settle_media_run(run) == {"held": 0, "fetched": 0, "counted": 0}  # the run was emptied


async def test_file_fetched_after_a_counted_403_drops_the_count(manager, time_machine):
    time_machine.move_to(START, tick=False)
    run = MediaRun()
    queue = [*await _queue(manager), _other_file(manager)]
    await manager.process_media_queue(_session_by_file(p=403, q=200), queue, run=run)
    manager.settle_media_run(run)
    assert manager.sync_state[KEY]["unavailable_media"]["101"]["tries"] == 1

    run = MediaRun()
    await manager.process_media_queue(_session(200, b"JPEG"), await _queue(manager), run=run)
    assert manager.settle_media_run(run) == {"held": 0, "fetched": 1, "counted": 0}
    assert manager.sync_state[KEY]["unavailable_media"] == {}
    assert manager.given_up_media() == []


async def test_file_held_and_then_fetched_in_the_same_run_is_not_counted(manager, time_machine):
    time_machine.move_to(START, tick=False)
    queue = await _queue(manager)
    run = MediaRun()
    await manager.process_media_queue(_session(403), queue, run=run)
    await manager.process_media_queue(_session(200, b"JPEG"), queue, run=run)

    assert manager.settle_media_run(run) == {"held": 0, "fetched": 1, "counted": 0}
    assert not manager.sync_state[KEY].get("unavailable_media")


async def test_run_dropped_without_a_settle_leaves_nothing_behind(manager, time_machine):
    """A sync that stops before its settle counts nothing, and says nothing about the next sync."""
    time_machine.move_to(START, tick=False)
    session = _session_by_file(p=403, q=200)
    dropped = MediaRun()
    await manager.process_media_queue(session, [*await _queue(manager), _other_file(manager)], run=dropped)
    del dropped
    assert not manager.sync_state[KEY].get("unavailable_media")

    # The next sync fetches nothing itself: the file the dropped run fetched does not count for it.
    run = MediaRun()
    await manager.process_media_queue(session, await _queue(manager), run=run)
    assert manager.settle_media_run(run) == {"held": 1, "fetched": 0, "counted": 0}

    # And a file held by a dropped run is not counted by a later run that fetched one.
    dropped = MediaRun()
    await manager.process_media_queue(session, await _queue(manager), run=dropped)
    del dropped
    run = MediaRun()
    await manager.process_media_queue(session, [_other_file(manager, "q2")], run=run)
    assert manager.settle_media_run(run) == {"held": 0, "fetched": 1, "counted": 0}
    assert not manager.sync_state[KEY].get("unavailable_media")


async def test_403_beside_a_fetched_file_never_counts_without_a_run(manager, time_machine):
    """Callers that pass no run (saka-cli) keep the behaviour they had."""
    session = _session_by_file(p=403, q=200)
    for n in range(MEDIA_GIVE_UP_TRIES * 2):
        time_machine.move_to(START + timedelta(days=n), tick=False)
        await manager.process_media_queue(session, [*await _queue(manager), _other_file(manager, f"q{n}")])

    assert not manager.sync_state[KEY].get("unavailable_media")
    assert manager.get_last_ts(79, 134) == PICTURE_TS


@pytest.mark.parametrize("case", ["already_on_disk", "no_url"])
async def test_file_that_the_run_did_not_download_does_not_speak_for_a_403(manager, time_machine, case):
    time_machine.move_to(START, tick=False)
    other = _other_file(manager)
    if case == "already_on_disk":
        other["path"].parent.mkdir(parents=True)
        other["path"].write_bytes(b"JPEG")
    else:
        other["url"] = ""
    run = MediaRun()
    await manager.process_media_queue(_session_by_file(p=403, q=200), [*await _queue(manager), other], run=run)

    assert manager.settle_media_run(run) == {"held": 1, "fetched": 0, "counted": 0}
    assert not manager.sync_state[KEY].get("unavailable_media")


async def test_with_a_run_a_404_is_still_counted_at_once(manager, time_machine):
    time_machine.move_to(START, tick=False)
    run = MediaRun()
    await manager.process_media_queue(_session(404), await _queue(manager), run=run)

    record = manager.sync_state[KEY]["unavailable_media"]["101"]
    assert (record["reason"], record["tries"]) == ("http_404", 1)
    assert manager.settle_media_run(run) == {"held": 0, "fetched": 0, "counted": 0}


async def test_client_tells_a_403_only_when_asked_for_it(client, tmp_path):
    target = tmp_path / "101.jpg"
    assert await client.download_file(_session(403), URL, target) is False
    assert client.take_unavailable_reason(target, include_conditional=True) == "http_403"
    assert client.take_unavailable_reason(target, include_conditional=True) is None  # taken once

    assert await client.download_file(_session(403), URL, target) is False
    assert client.take_unavailable_reason(target) is None  # a 403 alone may pass
    assert client.take_unavailable_reason(target, include_conditional=True) is None  # and was forgotten


async def test_file_fetched_by_another_item_of_the_same_call_is_not_counted(manager, time_machine):
    """The same path twice in one queue: the download that ends on 403 finishes after the one that fetched it."""
    time_machine.move_to(START, tick=False)
    (item,) = await _queue(manager)
    fetched = asyncio.Event()
    refused = _answer(403)
    answer = refused.__aenter__.return_value

    async def answer_once_the_file_is_there():
        await fetched.wait()
        return answer

    refused.__aenter__ = AsyncMock(side_effect=answer_once_the_file_is_there)
    session = MagicMock()
    session.get = MagicMock(side_effect=[refused, _answer(200, b"JPEG"), _answer(403), _answer(403)])

    def on_item(ok):
        if ok:
            fetched.set()

    run = MediaRun()
    await manager.process_media_queue(session, [item, item], item_callback=on_item, run=run)
    assert item["path"].read_bytes() == b"JPEG"
    assert list(run.held) == [item["path"]]  # held by the download that ended last

    assert manager.settle_media_run(run) == {"held": 1, "fetched": 1, "counted": 0}
    assert not manager.sync_state[KEY].get("unavailable_media")


async def test_held_file_fetched_later_through_an_item_without_state_key_is_not_counted(manager, time_machine):
    time_machine.move_to(START, tick=False)
    (item,) = await _queue(manager)
    run = MediaRun()
    await manager.process_media_queue(_session(403), [item], run=run)
    unkeyed = {k: v for k, v in item.items() if k != "state_key"}  # the same file, queued by another caller
    await manager.process_media_queue(_session(200, b"JPEG"), [unkeyed], run=run)

    assert manager.settle_media_run(run) == {"held": 1, "fetched": 1, "counted": 0}
    assert not manager.sync_state[KEY].get("unavailable_media")


async def test_403_on_an_item_without_state_key_is_not_held(manager, time_machine):
    """Callers add their own items to the queue (SakaDesk: backfill and letter media); those are never held."""
    time_machine.move_to(START, tick=False)
    run = MediaRun()
    queue = [*await _queue(manager), _other_file(manager)]
    await manager.process_media_queue(_session_by_file(p=200, q=403), queue, run=run)

    assert run.held == {}
    assert manager.settle_media_run(run) == {"held": 0, "fetched": 1, "counted": 0}
    assert not manager.sync_state[KEY].get("unavailable_media")


async def test_without_a_run_the_client_is_asked_with_the_path_alone(manager, time_machine, monkeypatch):
    """A hand-written stand-in for ``Client`` whose method takes the path only keeps working."""
    time_machine.move_to(START, tick=False)
    asked = []

    def take_unavailable_reason(path):
        asked.append(path)
        return "http_410"

    monkeypatch.setattr(manager.client, "take_unavailable_reason", take_unavailable_reason)
    queue = await _queue(manager)
    await manager.process_media_queue(_session(500), queue)

    assert asked == [queue[0]["path"]]
    assert manager.sync_state[KEY]["unavailable_media"]["101"]["reason"] == "http_410"


def test_settle_of_a_run_that_saw_nothing_logs_zeros(manager):
    with capture_logs() as logs:
        assert manager.settle_media_run(MediaRun()) == {"held": 0, "fetched": 0, "counted": 0}
    assert logs == [{"event": "Media run settled", "log_level": "info", "held": 0, "fetched": 0, "counted": 0}]


@pytest.mark.parametrize("counts", [{"fetched": 1}, {"held": {}}])
def test_run_takes_no_counts_from_its_caller(counts):
    with pytest.raises(TypeError):
        MediaRun(**counts)


def test_run_is_exported_from_the_package():
    import pysaka

    assert pysaka.MediaRun is MediaRun
    assert "MediaRun" in pysaka.__all__
