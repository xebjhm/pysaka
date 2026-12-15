import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from pysaka.client import Client, Group
from pysaka.exceptions import RefreshFailedError, SessionExpiredError
from pysaka.manager import SyncManager


@pytest.fixture
def mock_client():
    client = MagicMock(spec=Client)
    client.get_messages = AsyncMock()
    client.download_file = AsyncMock()
    # Set a valid group for GROUP_CONFIG lookup
    client.group = Group.NOGIZAKA46
    return client


@pytest.fixture
def sync_manager(mock_client, tmp_path):
    return SyncManager(mock_client, tmp_path)


class TestMergeMessages:
    """The re-fetch upsert must not drop locally-derived media metadata.

    Each sync re-fetches an overlapping window and rebuilds messages from the
    API (which never carries width/height/is_muted/media_duration). A naive
    whole-object upsert therefore erased is_muted/media_duration on every
    re-sync. _merge_messages must carry those forward from the stored record.
    """

    def test_preserves_local_derived_fields_when_api_omits_them(self):
        existing = [
            {
                "id": 1,
                "type": "video",
                "is_favorite": True,
                "width": 540,
                "height": 720,
                "is_muted": True,
                "media_duration": 2.4,
            }
        ]
        # Fresh API rebuild: server fields only, no locally-derived metadata.
        processed = [{"id": 1, "type": "video", "is_favorite": False}]

        merged = {m["id"]: m for m in SyncManager._merge_messages(existing, processed)}

        assert merged[1]["is_muted"] is True  # preserved
        assert merged[1]["media_duration"] == 2.4  # preserved
        assert merged[1]["width"] == 540 and merged[1]["height"] == 720
        assert merged[1]["is_favorite"] is False  # server field: fresh value wins

    def test_fresh_value_wins_when_present(self):
        existing = [{"id": 1, "type": "video", "is_muted": True}]
        processed = [{"id": 1, "type": "video", "is_muted": False}]  # re-derived

        merged = {m["id"]: m for m in SyncManager._merge_messages(existing, processed)}

        assert merged[1]["is_muted"] is False  # do not clobber a fresh derivation

    def test_new_message_passes_through_and_existing_untouched(self):
        existing = [{"id": 1, "type": "text", "content": "old"}]
        processed = [{"id": 2, "type": "text", "content": "new"}]

        merged = {m["id"]: m for m in SyncManager._merge_messages(existing, processed)}

        assert merged[1]["content"] == "old"
        assert merged[2]["content"] == "new"


@pytest.mark.asyncio
async def test_load_save_sync_state(sync_manager):
    sync_manager.sync_state = {"test_key": {"data": 123}}
    sync_manager.save_sync_state()

    # Verify file written
    assert sync_manager.state_file.exists()

    # Create new instance to test load
    new_manager = SyncManager(sync_manager.client, sync_manager.output_dir)
    assert new_manager.sync_state["test_key"]["data"] == 123


@pytest.mark.asyncio
async def test_update_sync_state(sync_manager):
    sync_manager.update_sync_state(1, 100, 500, 10)

    key = "1_100"
    assert key in sync_manager.sync_state
    assert sync_manager.sync_state[key]["last_message_id"] == 500
    assert sync_manager.sync_state[key]["total_messages"] == 10
    assert sync_manager.get_last_id(1, 100) == 500


@pytest.mark.asyncio
async def test_sync_member_no_messages(sync_manager):
    session = AsyncMock()
    group = {"id": 1, "name": "G"}
    member = {"id": 100, "name": "M"}
    media_queue = []

    sync_manager.client.get_messages.return_value = []

    count = await sync_manager.sync_member(session, group, member, media_queue)
    assert count == 0
    assert len(media_queue) == 0


@pytest.mark.asyncio
async def test_sync_member_flow(sync_manager):
    session = AsyncMock()
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    media_queue = []

    # Mock API response
    sync_manager.client.get_messages.return_value = [
        {"id": 101, "type": "text", "text": "Hello", "member_id": 10, "published_at": "2023-01-01T10:00:00Z"},
        {"id": 102, "type": "image", "file": "http://img.jpg", "member_id": 10, "published_at": "2023-01-01T11:00:00Z"},
    ]

    count = await sync_manager.sync_member(session, group, member, media_queue)

    assert count == 2

    # Check media queue
    assert len(media_queue) == 1
    assert media_queue[0]["url"] == "http://img.jpg"
    assert str(media_queue[0]["path"]).endswith(".jpg")

    # Check messages.json content
    # output_dir is already service-specific, so path is: messages/GID GName/MID MName
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    json_path = member_dir / "messages.json"
    assert json_path.exists()

    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
        assert len(data["messages"]) == 2
        assert data["messages"][0]["content"] == "Hello"
        assert data["messages"][1]["type"] == "picture"


@pytest.mark.asyncio
async def test_sync_member_renames_group_folder_when_room_renamed(sync_manager):
    old_dir = sync_manager.output_dir / "messages" / "1 Old" / "10 Mem"
    old_dir.mkdir(parents=True)
    (old_dir / "keep.txt").write_text("x", encoding="utf-8")
    sync_manager.client.get_messages.return_value = []

    await sync_manager.sync_member(AsyncMock(), {"id": 1, "name": "New"}, {"id": 10, "name": "Mem"}, [])

    assert [p.name for p in (sync_manager.output_dir / "messages").iterdir()] == ["1 New"]
    assert (sync_manager.output_dir / "messages" / "1 New" / "10 Mem" / "keep.txt").exists()


@pytest.mark.asyncio
async def test_sync_member_write_failure_does_not_advance_cursor(sync_manager, monkeypatch):
    """If the messages.json write fails, the cursor must NOT advance — otherwise the
    next sync would skip the unwritten messages permanently."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}

    sync_manager.client.get_messages.return_value = [
        {"id": 101, "type": "text", "text": "Hi", "member_id": 10, "published_at": "2023-01-01T10:00:00Z"},
    ]
    # Simulate a persistent write failure (e.g. Windows lock exhausting retries).
    write_mock = MagicMock(return_value=False)
    monkeypatch.setattr(SyncManager, "_atomic_write_json", staticmethod(write_mock))

    count = await sync_manager.sync_member(session, group, member, [])

    write_mock.assert_called_once()  # the write was actually attempted (not an early exit)
    assert count == 0  # member sync aborted, not reported as success
    assert "1_10" not in sync_manager.sync_state  # cursor was NOT advanced
    assert sync_manager.get_last_ts(1, 10) is None


@pytest.mark.asyncio
async def test_sync_member_get_messages_error_does_not_advance_cursor(sync_manager):
    """If get_messages raises (e.g. it fails closed on an incomplete pagination),
    the member sync must abort without advancing the cursor, so the next run
    re-fetches from the last good point instead of skipping the un-fetched gap."""
    from pysaka.exceptions import ApiError

    session = AsyncMock()
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}

    sync_manager.client.get_messages.side_effect = ApiError("pagination aborted before cursor")

    count = await sync_manager.sync_member(session, group, member, [])

    assert count == 0  # aborted, not reported as success
    assert "1_10" not in sync_manager.sync_state  # cursor was NOT advanced
    assert sync_manager.get_last_ts(1, 10) is None


@pytest.mark.asyncio
async def test_sync_member_prepare_failure_holds_cursor(sync_manager):
    """A message that fails to normalize must NOT let the cursor advance past it.
    The next sync fetches published_at >= cursor, so an un-clamped cursor would
    filter the failed message out permanently (silent data loss)."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    media_queue: list = []

    prefetched = [
        # Valid, newer message — normalizes fine.
        {"id": 101, "type": "text", "text": "Hi", "member_id": 10, "published_at": "2023-01-01T10:00:00Z"},
        # Malformed: a non-string media URL makes the row fail to prepare. Older timestamp.
        {"id": 102, "type": "picture", "file": 123, "member_id": 10, "published_at": "2023-01-01T09:00:00Z"},
    ]

    count = await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    # Only the valid message is persisted...
    assert count == 1
    # ...but the cursor is held at the FAILED message's timestamp, not the newer
    # valid one, so the failed message is re-fetched (>= cursor) on the next sync
    # instead of being skipped forever.
    assert sync_manager.get_last_ts(1, 10) == "2023-01-01T09:00:00Z"


@pytest.mark.asyncio
async def test_process_media_queue(sync_manager):
    session = AsyncMock()
    out = sync_manager.output_dir
    queue = [{"url": "u1", "path": out / "p1", "timestamp": "t1"}, {"url": "u2", "path": out / "p2", "timestamp": "t2"}]
    sync_manager.client.download_file.return_value = True

    callback = MagicMock()
    await sync_manager.process_media_queue(session, queue, concurrency=2, progress_callback=callback)

    assert sync_manager.client.download_file.call_count == 2
    assert callback.call_count == 2


@pytest.mark.asyncio
async def test_sync_member_prefetched_skips_api(sync_manager):
    """When prefetched_messages is provided, no API call is made."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    media_queue = []

    prefetched = [
        {"id": 201, "type": "text", "text": "Hi", "member_id": 10, "published_at": "2023-06-01T10:00:00Z"},
        {"id": 202, "type": "text", "text": "Bye", "member_id": 20, "published_at": "2023-06-01T11:00:00Z"},
    ]

    count = await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    assert count == 1  # Only member_id=10
    sync_manager.client.get_messages.assert_not_called()


@pytest.mark.asyncio
async def test_sync_member_prefetched_respects_last_id(sync_manager):
    """Prefetched path filters by this member's own last_id."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    # Pre-existing on-disk history matching the recorded count, so the
    # integrity check does not treat this as data loss (PY-I3 recovery).
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    (member_dir / "messages.json").write_text(
        json.dumps(
            {
                "messages": [
                    {
                        "id": i,
                        "type": "text",
                        "content": f"old{i}",
                        "timestamp": f"2023-01-01T0{i}:00:00Z",
                    }
                    for i in range(1, 6)
                ]
            }
        ),
        encoding="utf-8",
    )

    # Set last_ts cursor — messages with published_at < last_ts should be skipped
    sync_manager.update_sync_state(1, 10, 300, 5, last_ts="2023-01-01T03:00:00Z")

    prefetched = [
        {"id": 299, "type": "text", "text": "Old", "member_id": 10, "published_at": "2023-01-01T01:00:00Z"},
        {"id": 300, "type": "text", "text": "Boundary", "member_id": 10, "published_at": "2023-01-01T02:00:00Z"},
        {"id": 301, "type": "text", "text": "New", "member_id": 10, "published_at": "2023-01-01T03:00:00Z"},
        {"id": 302, "type": "text", "text": "Also new", "member_id": 10, "published_at": "2023-01-01T04:00:00Z"},
    ]

    count = await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    assert count == 2  # Only id=301 (>= last_ts) and id=302
    sync_manager.client.get_messages.assert_not_called()


@pytest.mark.asyncio
async def test_sync_member_prefetched_no_last_id_takes_all(sync_manager):
    """When last_id is None (first sync), all prefetched messages for the member are used."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    prefetched = [
        {"id": 1, "type": "text", "text": "First", "member_id": 10, "published_at": "2023-01-01T01:00:00Z"},
        {"id": 2, "type": "text", "text": "Second", "member_id": 10, "published_at": "2023-01-01T02:00:00Z"},
        {"id": 3, "type": "text", "text": "Other", "member_id": 99, "published_at": "2023-01-01T03:00:00Z"},
    ]

    count = await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    assert count == 2  # member_id=10 only, but all of them
    sync_manager.client.get_messages.assert_not_called()


@pytest.mark.asyncio
async def test_sync_member_prefetched_empty_returns_zero(sync_manager):
    """Prefetched with no matching messages returns 0."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    prefetched = [
        {"id": 100, "type": "text", "text": "Other member", "member_id": 20, "published_at": "2023-01-01T01:00:00Z"},
    ]

    count = await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    assert count == 0
    sync_manager.client.get_messages.assert_not_called()


@pytest.mark.asyncio
async def test_cursor_held_behind_message_with_undownloaded_media(sync_manager):
    """A queued-but-not-downloaded image must hold the cursor behind it, even
    when a newer text message exists — so an interrupted media phase self-heals."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    queue: list = []
    prefetched = [
        {"id": 100, "type": "text", "text": "hi", "member_id": 10, "published_at": "2026-01-01T00:00:00Z"},
        {"id": 101, "type": "image", "file": "http://img.jpg", "member_id": 10, "published_at": "2026-01-02T00:00:00Z"},
        {"id": 102, "type": "text", "text": "newest", "member_id": 10, "published_at": "2026-01-03T00:00:00Z"},
    ]
    await sync_manager.sync_member(session, group, member, queue, prefetched_messages=prefetched)
    # Image 101 was queued (file absent) -> cursor clamped to its ts, NOT 102's.
    assert any(item["message_id"] == 101 for item in queue)
    assert sync_manager.get_last_ts(1, 10) == "2026-01-02T00:00:00Z"


@pytest.mark.asyncio
async def test_cursor_held_behind_zero_byte_media_stub(sync_manager):
    """A zero-byte stub for an image must be treated as missing and re-queued,
    holding the cursor behind it — consistent with scan_member_media and download_file."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    (member_dir / "picture").mkdir(parents=True)
    (member_dir / "picture" / "101.jpg").write_bytes(b"")  # Zero-byte stub (incomplete download)
    queue: list = []
    prefetched = [
        {"id": 101, "type": "image", "file": "http://img.jpg", "member_id": 10, "published_at": "2026-01-02T00:00:00Z"},
        {"id": 102, "type": "text", "text": "newer", "member_id": 10, "published_at": "2026-01-03T00:00:00Z"},
    ]
    await sync_manager.sync_member(session, group, member, queue, prefetched_messages=prefetched)
    # Image 101 zero-byte stub is re-queued despite the file existing.
    assert any(item["message_id"] == 101 for item in queue)
    # Cursor held behind the 0-byte stub, NOT at 102's timestamp.
    assert sync_manager.get_last_ts(1, 10) == "2026-01-02T00:00:00Z"


@pytest.mark.asyncio
async def test_cursor_advances_fully_when_all_media_present(sync_manager):
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    (member_dir / "picture").mkdir(parents=True)
    (member_dir / "picture" / "101.jpg").write_bytes(b"IMG")  # already on disk -> not queued
    queue: list = []
    prefetched = [
        {"id": 101, "type": "image", "file": "http://img.jpg", "member_id": 10, "published_at": "2026-01-02T00:00:00Z"},
        {"id": 102, "type": "text", "text": "later", "member_id": 10, "published_at": "2026-01-03T00:00:00Z"},
    ]
    await sync_manager.sync_member(session, group, member, queue, prefetched_messages=prefetched)
    assert queue == []
    assert sync_manager.get_last_ts(1, 10) == "2026-01-03T00:00:00Z"  # full advance


def test_scan_member_media_finds_absent_and_zero_byte(sync_manager):
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    (member_dir / "picture").mkdir(parents=True)
    # 101 present & non-empty; 102 zero-byte; 103 absent; 104 text (ignored)
    (member_dir / "picture" / "101.jpg").write_bytes(b"IMG")
    (member_dir / "picture" / "102.jpg").write_bytes(b"")
    (member_dir / "messages.json").write_text(
        json.dumps(
            {
                "messages": [
                    {"id": 101, "type": "picture", "media_file": "messages/1 Grp/10 Mem/picture/101.jpg"},
                    {"id": 102, "type": "picture", "media_file": "messages/1 Grp/10 Mem/picture/102.jpg"},
                    {"id": 103, "type": "picture", "media_file": "messages/1 Grp/10 Mem/picture/103.jpg"},
                    {"id": 104, "type": "text", "content": "hi"},
                ]
            }
        ),
        encoding="utf-8",
    )

    result = sync_manager.scan_member_media(member_dir)
    assert result["checked"] == 3
    assert sorted(d["message_id"] for d in result["missing"]) == [102, 103]
    assert all(isinstance(d["path"], Path) for d in result["missing"])
    assert result["unresolved"] == []
    # A readable manifest carries no error signal.
    assert result["error"] is None


def test_scan_member_media_counts_media_without_media_file_as_unresolved(sync_manager):
    """A media-type message with no recorded media_file (the media URL was absent
    at sync time — e.g. an expired-media stub) must be surfaced as `unresolved`,
    not silently ignored. Otherwise the check reports 'all media present' while
    such media is genuinely absent and unrecorded — a false completeness claim."""
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    (member_dir / "picture").mkdir(parents=True)
    (member_dir / "picture" / "201.jpg").write_bytes(b"IMG")
    (member_dir / "messages.json").write_text(
        json.dumps(
            {
                "messages": [
                    {"id": 201, "type": "picture", "media_file": "messages/1 Grp/10 Mem/picture/201.jpg"},
                    {"id": 202, "type": "video"},  # media type, no media_file (no url at sync)
                    {"id": 203, "type": "picture", "media_file": ""},  # empty media_file
                    {"id": 204, "type": "text", "content": "hi"},  # non-media, ignored
                ]
            }
        ),
        encoding="utf-8",
    )

    result = sync_manager.scan_member_media(member_dir)
    assert result["checked"] == 1  # only 201 has a checkable media_file
    assert result["missing"] == []  # 201 is present on disk
    # 202 and 203: media type but no usable media_file, reported with details
    assert sorted(u["message_id"] for u in result["unresolved"]) == [202, 203]
    assert {u["media_type"] for u in result["unresolved"]} == {"video", "picture"}


def test_scan_member_media_excludes_canceled_from_unresolved(sync_manager):
    """A withdrawn post (state 'canceled') legitimately has no media, so it must NOT
    be reported as unresolved — only genuinely-missing published media should be.
    The state stays recorded on disk."""
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True)
    (member_dir / "messages.json").write_text(
        json.dumps(
            {
                "messages": [
                    {"id": 301, "type": "video"},  # published (no state), no media_file -> unresolved
                    {"id": 302, "type": "video", "state": "canceled"},  # withdrawn -> excluded
                    {"id": 303, "type": "picture", "state": "canceled"},  # withdrawn -> excluded
                ]
            }
        ),
        encoding="utf-8",
    )

    result = sync_manager.scan_member_media(member_dir)
    assert [u["message_id"] for u in result["unresolved"]] == [301]


def test_scan_member_media_surfaces_unexpected_state_as_unresolved(sync_manager):
    """Only a genuinely-withdrawn state ('canceled') strips media legitimately. Any
    OTHER non-published state (e.g. a transient 'processing') on a media message with
    no media_file must STILL be surfaced as unresolved — otherwise an unexpected
    state would silently hide a real gap, overclaiming completeness."""
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True)
    (member_dir / "messages.json").write_text(
        json.dumps(
            {
                "messages": [
                    {"id": 401, "type": "video", "state": "processing"},  # unexpected -> surfaced
                    {"id": 402, "type": "picture", "state": "canceled"},  # withdrawn -> excluded
                ]
            }
        ),
        encoding="utf-8",
    )

    result = sync_manager.scan_member_media(member_dir)
    assert [u["message_id"] for u in result["unresolved"]] == [401]


def test_scan_member_media_missing_file_signals_absent_manifest(sync_manager):
    # An absent messages.json must be distinguishable from a fully-synced member
    # (checked=0, missing=[]): callers get a distinct 'manifest_missing' error id
    # rather than a result that looks identical to "all present".
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True)
    assert sync_manager.scan_member_media(member_dir) == {
        "checked": 0,
        "missing": [],
        "unresolved": [],
        "error": "manifest_missing",
    }


def test_scan_member_media_non_dict_json_signals_invalid_manifest(sync_manager):
    # A valid-but-non-dict messages.json (e.g. "[]" or "null") must degrade to an
    # empty result rather than raising AttributeError on data.get(...) — and now
    # carry a distinct 'manifest_invalid' error id so callers can tell it apart
    # from a genuinely-synced member.
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True)
    (member_dir / "messages.json").write_text(json.dumps([]), encoding="utf-8")

    assert sync_manager.scan_member_media(member_dir) == {
        "checked": 0,
        "missing": [],
        "unresolved": [],
        "error": "manifest_invalid",
    }


def test_scan_member_media_unreadable_manifest_signals_error(sync_manager):
    # A corrupt/unreadable messages.json (invalid JSON) must NOT be reported as an
    # empty-but-clean result — that would be indistinguishable from "fully synced".
    # It carries a distinct 'manifest_unreadable' error id so callers can surface it.
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True)
    (member_dir / "messages.json").write_text("{ this is not valid json", encoding="utf-8")

    result = sync_manager.scan_member_media(member_dir)
    assert result == {
        "checked": 0,
        "missing": [],
        "unresolved": [],
        "error": "manifest_unreadable",
    }


@pytest.mark.asyncio
async def test_reconcile_downloads_missing_from_timeline(sync_manager):
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    (member_dir / "picture").mkdir(parents=True)
    dest = member_dir / "picture" / "103.jpg"
    missing = [{"message_id": 103, "media_type": "picture", "path": dest, "timestamp": "2026-01-03T00:00:00Z"}]
    timeline = [
        {"id": 103, "file": "https://cdn.example.com/fresh-103.jpg", "type": "picture"},
        {"id": 999, "file": "https://cdn.example.com/other.jpg"},
    ]
    (member_dir / "messages.json").write_text(
        json.dumps(
            {"messages": [{"id": 103, "type": "picture", "media_file": "messages/1 Grp/10 Mem/picture/103.jpg"}]}
        ),
        encoding="utf-8",
    )

    async def fake_dl(session, url, path, timestamp=None, **kw):
        Path(path).write_bytes(b"FRESHIMG")
        return True

    sync_manager.client.download_file = AsyncMock(side_effect=fake_dl)

    report = await sync_manager.reconcile_member_media(AsyncMock(), member_dir, missing, timeline)
    assert report == {"repaired": 1, "failed": 0, "still_missing": 0}
    assert dest.read_bytes() == b"FRESHIMG"


@pytest.mark.asyncio
async def test_reconcile_no_timeline_match_is_still_missing(sync_manager):
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True)
    missing = [
        {"message_id": 103, "media_type": "picture", "path": member_dir / "picture" / "103.jpg", "timestamp": None}
    ]
    report = await sync_manager.reconcile_member_media(AsyncMock(), member_dir, missing, timeline_messages=[])
    assert report == {"repaired": 0, "failed": 0, "still_missing": 1}


@pytest.mark.asyncio
async def test_sync_member_recovers_full_history_on_count_mismatch(sync_manager):
    """PY-I3: a count mismatch forces a full re-fetch (since_ts=None) so the
    complete history is recovered, not truncated to only the new messages."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    json_path = member_dir / "messages.json"

    # On-disk file is truncated: only 1 message, but state expects 3.
    json_path.write_text(
        json.dumps(
            {
                "messages": [
                    {"id": 3, "type": "text", "content": "C", "timestamp": "2023-01-03T00:00:00Z"},
                ]
            }
        ),
        encoding="utf-8",
    )
    sync_manager.update_sync_state(1, 10, 3, 3, last_ts="2023-01-03T00:00:00Z")

    full_history = [
        {"id": 1, "type": "text", "text": "A", "member_id": 10, "published_at": "2023-01-01T00:00:00Z"},
        {"id": 2, "type": "text", "text": "B", "member_id": 10, "published_at": "2023-01-02T00:00:00Z"},
        {"id": 3, "type": "text", "text": "C", "member_id": 10, "published_at": "2023-01-03T00:00:00Z"},
    ]

    async def fake_get_messages(sess, gid, since_ts=None, progress_callback=None):
        # Incremental fetch (bounded by cursor) returns nothing new; the full
        # re-fetch (since_ts=None) returns the entire history.
        if since_ts is None:
            return list(full_history)
        return [m for m in full_history if m["published_at"] >= since_ts]

    sync_manager.client.get_messages.side_effect = fake_get_messages

    on_new_messages = MagicMock()
    await sync_manager.sync_member(session, group, member, media_queue, on_new_messages=on_new_messages)

    # File must contain the COMPLETE history, not just the truncated single msg.
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    assert len(data["messages"]) == 3
    assert {m["id"] for m in data["messages"]} == {1, 2, 3}
    # A full re-fetch (since_ts=None) must have occurred.
    assert any(call.kwargs.get("since_ts") is None for call in sync_manager.client.get_messages.call_args_list)
    # Recovered state reflects the full count.
    assert sync_manager.sync_state["1_10"]["total_messages"] == 3
    # Recovery must not fire the new-messages callback.
    on_new_messages.assert_not_called()


@pytest.mark.asyncio
async def test_sync_member_recovers_on_corrupt_file(sync_manager):
    """PY-I3: a corrupt messages.json forces a full re-fetch to recover."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    json_path = member_dir / "messages.json"
    json_path.write_text("{ this is not valid json", encoding="utf-8")

    # Prior cursor so the incremental fetch would otherwise return nothing.
    sync_manager.update_sync_state(1, 10, 2, 2, last_ts="2023-01-02T00:00:00Z")

    full_history = [
        {"id": 1, "type": "text", "text": "A", "member_id": 10, "published_at": "2023-01-01T00:00:00Z"},
        {"id": 2, "type": "text", "text": "B", "member_id": 10, "published_at": "2023-01-02T00:00:00Z"},
    ]

    async def fake_get_messages(sess, gid, since_ts=None, progress_callback=None):
        if since_ts is None:
            return list(full_history)
        return [m for m in full_history if m["published_at"] >= since_ts]

    sync_manager.client.get_messages.side_effect = fake_get_messages

    await sync_manager.sync_member(session, group, member, media_queue)

    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    assert {m["id"] for m in data["messages"]} == {1, 2}


@pytest.mark.asyncio
async def test_sync_member_corrupt_file_logs_once(sync_manager):
    """The pre-read already reports a corrupt messages.json; the locked write
    that then discards it must not log the same event a second time."""
    from structlog.testing import capture_logs

    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    (member_dir / "messages.json").write_text("{ broken", encoding="utf-8")
    sync_manager.client.get_messages.return_value = [
        {"id": 1, "type": "text", "text": "A", "member_id": 10, "published_at": "2023-01-01T00:00:00Z"}
    ]

    with capture_logs() as logs:
        await sync_manager.sync_member(AsyncMock(), {"id": 1, "name": "Grp"}, {"id": 10, "name": "Mem"}, [])

    assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["corrupt_messages_file"]


@pytest.mark.asyncio
async def test_sync_member_logs_file_corrupted_after_pre_read(sync_manager, monkeypatch):
    """messages.json readable when sync_member first reads it but unreadable once
    the write lock is taken: the merge falls back to the pre-read copy (unchanged
    semantics) and the discard is logged, not silent."""
    from structlog.testing import capture_logs

    group, member = {"id": 1, "name": "Grp"}, {"id": 10, "name": "Mem"}
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    json_path = member_dir / "messages.json"
    old = {"id": 1, "type": "text", "text": "A", "member_id": 10, "timestamp": "2023-01-01T00:00:00Z"}
    json_path.write_text(json.dumps({"messages": [old]}), encoding="utf-8")
    sync_manager.client.get_messages.return_value = [
        {"id": 2, "type": "text", "text": "B", "member_id": 10, "published_at": "2023-01-02T00:00:00Z"}
    ]
    original = sync_manager.prepare_messages

    def corrupt_then_prepare(*args, **kwargs):
        json_path.write_text("{ broken 日本語", encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(sync_manager, "prepare_messages", corrupt_then_prepare)

    with capture_logs() as logs:
        await sync_manager.sync_member(AsyncMock(), group, member, [])

    with open(json_path, encoding="utf-8") as f:
        assert [m["id"] for m in json.load(f)["messages"]] == [1, 2]
    (entry,) = [e for e in logs if e["log_level"] == "warning"]
    assert entry["event"] == "messages.json unreadable at write time; merging the earlier read"
    assert entry["member_id"] == 10
    assert "日本語" not in repr(logs)


@pytest.mark.asyncio
async def test_sync_member_recovers_full_history_on_prefetched_branch(sync_manager):
    """PY-MGR-01: recovery must fetch TRUE full history from the API even when a
    prefetched (incremental-window) timeline was supplied. The prefetched slice
    cannot contain full history, so filtering IT during recovery truncates the
    archive. Also: a readable-but-short file must be preserved (add-only)."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    json_path = member_dir / "messages.json"

    # Readable file has 2 messages, but state expects 3 -> mismatch tripwire.
    json_path.write_text(
        json.dumps(
            {
                "messages": [
                    {"id": 2, "type": "text", "content": "B", "timestamp": "2023-01-02T00:00:00Z"},
                    {"id": 3, "type": "text", "content": "C", "timestamp": "2023-01-03T00:00:00Z"},
                ]
            }
        ),
        encoding="utf-8",
    )
    sync_manager.update_sync_state(1, 10, 3, 3, last_ts="2023-01-03T00:00:00Z")

    full_history = [
        {"id": 1, "type": "text", "text": "A", "member_id": 10, "published_at": "2023-01-01T00:00:00Z"},
        {"id": 2, "type": "text", "text": "B", "member_id": 10, "published_at": "2023-01-02T00:00:00Z"},
        {"id": 3, "type": "text", "text": "C", "member_id": 10, "published_at": "2023-01-03T00:00:00Z"},
    ]

    async def fake_get_messages(sess, gid, since_ts=None, progress_callback=None):
        if since_ts is None:
            return list(full_history)
        return [m for m in full_history if m["published_at"] >= since_ts]

    sync_manager.client.get_messages.side_effect = fake_get_messages

    # Prefetched timeline is ONLY the incremental window (the newest message) —
    # it does NOT contain the older history. Pre-fix, recovery filtered THIS and
    # truncated the archive to just id 3.
    prefetched = [
        {"id": 3, "type": "text", "text": "C", "member_id": 10, "published_at": "2023-01-03T00:00:00Z"},
    ]

    await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    # Full history recovered via the API, not truncated to the prefetched window.
    assert {m["id"] for m in data["messages"]} == {1, 2, 3}
    assert sync_manager.sync_state["1_10"]["total_messages"] == 3
    # Recovery must have reached the client with since_ts=None (true full fetch).
    assert any(call.kwargs.get("since_ts") is None for call in sync_manager.client.get_messages.call_args_list)


@pytest.mark.asyncio
async def test_sync_member_first_sync_uses_prefetched_not_api(sync_manager):
    """Guard against PY-MGR-01 regression: a first sync (no cursor) with a
    prefetched timeline must FILTER the prefetch, not fall back to a per-member
    API call — only recovery bypasses the prefetch. Both 'no cursor' and
    'recovery' previously collapsed to since_ts=None; they must stay distinct."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    prefetched = [
        {"id": 1, "type": "text", "text": "A", "member_id": 10, "published_at": "2023-01-01T00:00:00Z"},
        {"id": 2, "type": "text", "text": "B", "member_id": 99, "published_at": "2023-01-02T00:00:00Z"},
    ]

    await sync_manager.sync_member(session, group, member, media_queue, prefetched_messages=prefetched)

    # Prefetch supplied everything -> no per-member API call.
    sync_manager.client.get_messages.assert_not_called()
    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    with open(member_dir / "messages.json", encoding="utf-8") as f:
        data = json.load(f)
    assert {m["id"] for m in data["messages"]} == {1}  # only member 10's message


def test_merge_preserves_media_file_when_url_stripped():
    """PY-MGR-02: a withdrawn post strips media_url, so the fresh record omits
    media_file; the merge must keep the pointer to the already-downloaded file
    (else the archived media is orphaned and unrecoverable — the URL is gone)."""
    existing = [{"id": 1, "type": "video", "media_file": "video/1.mp4", "is_muted": True, "width": 720}]
    # Fresh re-sync of the now-withdrawn post: no media_file / is_muted / width.
    processed = [{"id": 1, "type": "video", "content": "withdrawn"}]
    merged = SyncManager._merge_messages(existing, processed)
    m = {x["id"]: x for x in merged}[1]
    assert m["media_file"] == "video/1.mp4"
    assert m["is_muted"] is True
    assert m["width"] == 720
    assert m["content"] == "withdrawn"  # fresh data still wins for non-derived fields


def test_merge_fresh_media_file_wins():
    """A re-derived media_file (media replaced on the server) overrides the
    stored pointer — inheritance only fills a field the fresh record omits."""
    existing = [{"id": 1, "type": "video", "media_file": "video/old.mp4"}]
    processed = [{"id": 1, "type": "video", "media_file": "video/new.mp4"}]
    merged = SyncManager._merge_messages(existing, processed)
    assert {x["id"]: x for x in merged}[1]["media_file"] == "video/new.mp4"


@pytest.mark.asyncio
async def test_recovery_does_not_overwrite_when_full_fetch_is_empty(sync_manager):
    """Review follow-up to PY-MGR-01: an empty full-history re-fetch during
    recovery must NOT overwrite the file with an empty archive or advance the
    cursor. An empty result can be a transient API failure (get_messages returns
    [] on a first-page error), indistinguishable from a genuinely empty timeline
    — so recovery must fail closed and retry next sync, never truncate."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}
    media_queue = []

    member_dir = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem"
    member_dir.mkdir(parents=True, exist_ok=True)
    json_path = member_dir / "messages.json"
    corrupt = "{ not valid json"  # unreadable -> existing_msgs = [], corrupt=True
    json_path.write_text(corrupt, encoding="utf-8")
    sync_manager.update_sync_state(1, 10, 5, 5, last_ts="2023-01-05T00:00:00Z")

    # Both the incremental and the recovery full-history fetch return [] (a
    # transient failure get_messages cannot distinguish from an empty timeline).
    async def fake_get_messages(sess, gid, since_ts=None, progress_callback=None):
        return []

    sync_manager.client.get_messages.side_effect = fake_get_messages

    result = await sync_manager.sync_member(session, group, member, media_queue)

    assert result == 0
    # The corrupt file must be left untouched (NOT overwritten with an empty archive).
    assert json_path.read_text(encoding="utf-8") == corrupt
    # The cursor/count must NOT have advanced to an empty/normalized state.
    assert sync_manager.sync_state["1_10"]["total_messages"] == 5
    assert sync_manager.get_last_ts(1, 10) == "2023-01-05T00:00:00Z"


@pytest.mark.asyncio
async def test_sync_member_reraises_session_expired(sync_manager):
    """PY-I4: SessionExpiredError from get_messages must propagate, not be
    swallowed into a '0 new messages' result."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}

    sync_manager.client.get_messages.side_effect = SessionExpiredError("expired")

    with pytest.raises(SessionExpiredError):
        await sync_manager.sync_member(session, group, member, [])


@pytest.mark.asyncio
async def test_sync_member_reraises_refresh_failed(sync_manager):
    """PY-I4: RefreshFailedError from get_messages must propagate."""
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "Mem"}

    sync_manager.client.get_messages.side_effect = RefreshFailedError("failed")

    with pytest.raises(RefreshFailedError):
        await sync_manager.sync_member(session, group, member, [])


def _msg(i, ts, member_id=10, **kw):
    return {"id": i, "type": "text", "text": f"m{i}", "member_id": member_id, "published_at": ts, **kw}


@pytest.mark.asyncio
async def test_on_new_messages_receives_only_genuinely_new(sync_manager):
    session = AsyncMock()
    group = {"id": 1, "name": "Grp"}
    member = {"id": 10, "name": "メンバー", "phone_image": "https://cdn.example.com/x/phone.jpg"}
    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]
    await sync_manager.sync_member(session, group, member, [])

    # Second sync re-fetches the overlap (101) plus one new message (102).
    sync_manager.client.get_messages.return_value = [
        _msg(101, "2023-01-01T10:00:00Z"),
        _msg(102, "2023-01-01T11:00:00Z", type="voice", file="https://cdn.example.com/v.m4a"),
    ]
    calls = []

    async def on_new(info, msgs):
        calls.append((info, [m["id"] for m in msgs]))

    count = await sync_manager.sync_member(session, group, member, [], on_new_messages=on_new)

    assert count == 2  # unchanged contract: processed, not new
    assert len(calls) == 1
    info, ids = calls[0]
    assert ids == [102]
    assert info["group_id"] == 1 and info["member_id"] == 10
    assert info["member_name"] == "メンバー"
    assert info["phone_image"] == "https://cdn.example.com/x/phone.jpg"
    assert info["member_dir"] == sync_manager.output_dir / "messages" / "1 Grp" / "10 メンバー"


@pytest.mark.asyncio
async def test_on_new_messages_flags_initial_sync(sync_manager):
    session = AsyncMock()
    group, member = {"id": 1, "name": "G"}, {"id": 10, "name": "M"}
    infos = []

    def on_new(info, msgs):
        infos.append(info["initial_sync"])

    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]
    await sync_manager.sync_member(session, group, member, [], on_new_messages=on_new)
    sync_manager.client.get_messages.return_value = [_msg(102, "2023-01-01T11:00:00Z")]
    await sync_manager.sync_member(session, group, member, [], on_new_messages=on_new)

    assert infos == [True, False]


@pytest.mark.asyncio
async def test_on_new_messages_not_called_when_nothing_new(sync_manager):
    session = AsyncMock()
    group, member = {"id": 1, "name": "G"}, {"id": 10, "name": "M"}
    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]
    await sync_manager.sync_member(session, group, member, [])
    called = MagicMock()
    await sync_manager.sync_member(session, group, member, [], on_new_messages=called)
    called.assert_not_called()


@pytest.mark.asyncio
async def test_on_new_messages_sync_callable_and_exception_swallowed(sync_manager):
    session = AsyncMock()
    group, member = {"id": 1, "name": "G"}, {"id": 10, "name": "M"}
    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]

    def boom(info, msgs):
        raise RuntimeError("consumer bug")

    count = await sync_manager.sync_member(session, group, member, [], on_new_messages=boom)
    assert count == 1
    assert sync_manager.get_last_ts(1, 10) == "2023-01-01T10:00:00Z"  # cursor still advanced


@pytest.mark.asyncio
async def test_on_new_messages_failure_logs_error_type_only(sync_manager):
    """The exception text (and its traceback) may quote message text: log only
    the exception type."""
    from structlog.testing import capture_logs

    group, member = {"id": 1, "name": "G"}, {"id": 10, "name": "M"}
    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]

    def boom(info, msgs):
        raise ValueError("leaked: 秘密のメッセージ")

    with capture_logs() as logs:
        await sync_manager.sync_member(AsyncMock(), group, member, [], on_new_messages=boom)

    (entry,) = [e for e in logs if e["event"] == "on_new_messages callback failed"]
    assert entry["error_type"] == "ValueError"
    assert "error" not in entry and "exc_info" not in entry
    assert "秘密" not in repr(logs)


@pytest.mark.asyncio
async def test_sync_merge_keeps_concurrent_favorite(sync_manager, monkeypatch):
    """A favorite written between sync's pre-read and its write must survive:
    the merge happens under the lock against the file as it is at write time."""
    session = AsyncMock()
    group, member = {"id": 1, "name": "G"}, {"id": 10, "name": "M"}
    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]
    await sync_manager.sync_member(session, group, member, [])
    path = sync_manager.output_dir / "messages" / "1 G" / "10 M" / "messages.json"

    original_prepare = sync_manager.prepare_messages

    def prepare_then_favorite(messages, member_dir, queue, **kwargs):
        # Runs after sync's pre-read and before its write.
        def fav(current):
            current["messages"][0]["local_note"] = "kept"
            return current, None

        SyncManager._locked_update(path, fav)
        return original_prepare(messages, member_dir, queue, **kwargs)

    monkeypatch.setattr(sync_manager, "prepare_messages", prepare_then_favorite)
    sync_manager.client.get_messages.return_value = [_msg(102, "2023-01-01T11:00:00Z")]
    await sync_manager.sync_member(session, group, member, [])

    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    by_id = {m["id"]: m for m in data["messages"]}
    assert set(by_id) == {101, 102}
    assert by_id[101]["local_note"] == "kept"


@pytest.mark.asyncio
async def test_on_new_messages_not_fired_during_recovery(sync_manager):
    session = AsyncMock()
    group, member = {"id": 1, "name": "G"}, {"id": 10, "name": "M"}
    member_dir = sync_manager.output_dir / "messages" / "1 G" / "10 M"
    member_dir.mkdir(parents=True)
    (member_dir / "messages.json").write_text("{corrupt", encoding="utf-8")
    sync_manager.client.get_messages.return_value = [_msg(101, "2023-01-01T10:00:00Z")]
    called = MagicMock()

    count = await sync_manager.sync_member(session, group, member, [], on_new_messages=called)

    assert count == 1
    called.assert_not_called()


def test_update_sync_state_preserves_unowned_keys(sync_manager):
    sync_manager.sync_state["1_100"] = {"past_backfilled_at": "2026-11-03T00:00:00Z"}
    sync_manager.update_sync_state(1, 100, 500, 10, last_ts="2026-11-03T01:00:00Z")
    entry = sync_manager.sync_state["1_100"]
    assert entry["past_backfilled_at"] == "2026-11-03T00:00:00Z"
    assert entry["last_message_id"] == 500 and entry["total_messages"] == 10


@pytest.mark.asyncio
async def test_update_message_metadata_goes_through_lock(sync_manager, tmp_path):
    p = tmp_path / "messages.json"
    p.write_text(json.dumps({"messages": [{"id": 1}, {"id": 2}]}), encoding="utf-8")
    await sync_manager.update_message_metadata(p, {1: {"width": 10, "height": None}})
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["messages"][0]["width"] == 10 and "height" not in data["messages"][0]
    before = p.stat().st_mtime_ns
    await sync_manager.update_message_metadata(p, {99: {"width": 1}})  # no match: no write
    assert p.stat().st_mtime_ns == before


@pytest.mark.asyncio
async def test_update_message_metadata_ignores_non_dict_file(sync_manager, tmp_path):
    p = tmp_path / "messages.json"
    p.write_text("[]", encoding="utf-8")
    await sync_manager.update_message_metadata(p, {1: {"width": 10}})
    assert p.read_text(encoding="utf-8") == "[]"


@pytest.mark.asyncio
async def test_update_message_metadata_logs_when_write_fails(sync_manager, tmp_path, monkeypatch):
    p = tmp_path / "messages.json"
    p.write_text(json.dumps({"messages": [{"id": 1}]}), encoding="utf-8")
    monkeypatch.setattr(SyncManager, "_atomic_write_json", staticmethod(lambda target, data: False))
    await sync_manager.update_message_metadata(p, {1: {"width": 10}})  # must not raise
    data = json.loads(p.read_text(encoding="utf-8"))
    assert "width" not in data["messages"][0]


def test_member_dir_path_matches_sync_layout(sync_manager):
    group, member = {"id": 1, "name": "G/rp"}, {"id": 10, "name": "メ:ンバー"}
    path = sync_manager._member_dir_path(group, member)
    assert path == sync_manager.output_dir / "messages" / "1 G_rp" / "10 メ_ンバー"


def _two_messages() -> list[dict]:
    return [
        {"id": 101, "type": "text", "text": "Hello", "member_id": 10, "published_at": "2023-01-01T10:00:00Z"},
        {"id": 102, "type": "text", "text": "Bye", "member_id": 10, "published_at": "2023-01-01T11:00:00Z"},
    ]


@pytest.mark.asyncio
async def test_sync_member_no_change_does_not_rewrite_messages_json(sync_manager):
    """The cursor filter is inclusive, so every sync re-reads the newest message.
    When nothing in the archive changed, messages.json must stay untouched: a
    rewrite with only a new ``exported_at`` changes the file's mtime, which
    readers (e.g. a stat-based HTTP ETag) take as new content."""
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    sync_manager.client.get_messages.return_value = _two_messages()
    assert await sync_manager.sync_member(AsyncMock(), group, member, []) == 2
    path = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem" / "messages.json"
    before = (path.stat().st_mtime_ns, path.read_bytes())
    state_before = dict(sync_manager.sync_state["1_10"])

    await sync_manager.sync_member(AsyncMock(), group, member, [])

    assert (path.stat().st_mtime_ns, path.read_bytes()) == before
    assert sync_manager.sync_state["1_10"]["last_message_id"] == state_before["last_message_id"]
    assert sync_manager.sync_state["1_10"]["total_messages"] == 2


@pytest.mark.asyncio
async def test_sync_member_changed_message_still_rewrites_messages_json(sync_manager):
    """A re-read message whose server fields changed must still be written."""
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    sync_manager.client.get_messages.return_value = _two_messages()
    await sync_manager.sync_member(AsyncMock(), group, member, [])
    path = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem" / "messages.json"

    changed = _two_messages()
    changed[1]["is_favorite"] = True
    sync_manager.client.get_messages.return_value = changed
    await sync_manager.sync_member(AsyncMock(), group, member, [])

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["messages"][1]["is_favorite"] is True


@pytest.mark.asyncio
async def test_sync_member_changed_member_block_still_rewrites_messages_json(sync_manager):
    """A new portrait URL (member block) is a change even with no message change."""
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    sync_manager.client.get_messages.return_value = _two_messages()
    await sync_manager.sync_member(AsyncMock(), group, {"id": 10, "name": "Mem", "portrait": "a"}, [])
    path = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem" / "messages.json"

    await sync_manager.sync_member(AsyncMock(), group, {"id": 10, "name": "Mem", "portrait": "b"}, [])

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["member"]["portrait"] == "b"


@pytest.mark.asyncio
async def test_sync_member_new_message_after_a_skipped_write_is_written_and_notified(sync_manager):
    """A skipped write must not swallow the next real change, nor notify on a no-op."""
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    notify = MagicMock()
    sync_manager.client.get_messages.return_value = _two_messages()
    await sync_manager.sync_member(AsyncMock(), group, member, [], on_new_messages=notify)
    assert notify.call_count == 1 and notify.call_args.args[0]["initial_sync"] is True

    await sync_manager.sync_member(AsyncMock(), group, member, [], on_new_messages=notify)  # no-op
    assert notify.call_count == 1

    grown = _two_messages() + [
        {"id": 103, "type": "text", "text": "New", "member_id": 10, "published_at": "2023-01-01T12:00:00Z"}
    ]
    sync_manager.client.get_messages.return_value = grown
    await sync_manager.sync_member(AsyncMock(), group, member, [], on_new_messages=notify)

    path = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem" / "messages.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert [m["id"] for m in stored["messages"]] == [101, 102, 103]
    assert stored["total_messages"] == 3
    assert sync_manager.sync_state["1_10"]["last_message_id"] == 103
    assert notify.call_count == 2
    info, new = notify.call_args.args
    assert info["initial_sync"] is False and [m["id"] for m in new] == [103]


@pytest.mark.asyncio
async def test_sync_member_keeps_local_media_metadata_without_rewriting(sync_manager):
    """Fields only the app derives (width/height) are carried over by the merge, so a
    sync after they were stored still sees an unchanged archive and leaves it alone."""
    group = {"id": 1, "name": "Grp", "subscription": {"state": "active"}}
    member = {"id": 10, "name": "Mem", "portrait": "url"}
    sync_manager.client.get_messages.return_value = _two_messages()
    await sync_manager.sync_member(AsyncMock(), group, member, [])
    path = sync_manager.output_dir / "messages" / "1 Grp" / "10 Mem" / "messages.json"
    assert SyncManager.update_message_fields_sync(path, 102, {"width": 640, "height": 480})
    before = (path.stat().st_mtime_ns, path.read_bytes())

    await sync_manager.sync_member(AsyncMock(), group, member, [])

    assert (path.stat().st_mtime_ns, path.read_bytes()) == before
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["messages"][1]["width"] == 640
