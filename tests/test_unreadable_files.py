"""Unreadable sync_state.json (SDK-6) and messages.json (SDK-4) are kept, never overwritten."""

import builtins
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from pysaka.client import Client, Group
from pysaka.manager import SyncManager

GROUP = {"id": 1, "name": "架空の部屋"}
MEMBER = {"id": 10, "name": "架空 花子"}
OTHER_ROOM = {"last_message_id": 9, "last_sync_ts": "2026-01-01T00:00:00Z", "total_messages": 9}
DAMAGED = '{"messages": [{"id": 1, "content": "取り消された文章 🎉"'
NOW = "2026-11-03T12:34:56Z"
STAMP = "20261103T123456Z"


@pytest.fixture
def client():
    mock = MagicMock(spec=Client)
    mock.group = Group.HINATAZAKA46
    mock.get_messages = AsyncMock(
        return_value=[
            {"id": 2, "type": "text", "text": "新しい", "member_id": 10, "published_at": "2026-02-01T00:00:00Z"}
        ]
    )
    return mock


def _write_state(tmp_path: Path, data) -> Path:
    path = tmp_path / "sync_state.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _fail_state_reads(monkeypatch, times):
    """Make the next ``times`` reads of sync_state.json fail as a Windows file lock does."""
    left = [times]

    def fake_open(file, mode="r", *args, **kwargs):
        if Path(file).name == "sync_state.json" and mode == "r" and left[0] > 0:
            left[0] -= 1
            raise PermissionError(13, "denied", str(file))
        return builtins.open(file, mode, *args, **kwargs)

    monkeypatch.setattr("pysaka.manager.open", fake_open, raising=False)
    monkeypatch.setattr("pysaka.manager.time.sleep", lambda seconds: None)


def test_unreadable_state_file_is_not_overwritten_by_the_next_save(client, tmp_path, monkeypatch):
    path = _write_state(tmp_path, {"3_30": OTHER_ROOM})
    _fail_state_reads(monkeypatch, times=100)

    with capture_logs() as logs:
        manager = SyncManager(client, tmp_path)
        manager.update_sync_state(1, 10, 2, 1, last_ts="2026-02-01T00:00:00Z")
        saved = manager.save_sync_state()

    assert json.loads(path.read_text(encoding="utf-8")) == {"3_30": OTHER_ROOM}
    assert saved is False
    assert manager.sync_state_problem == "unreadable"
    (err,) = [e for e in logs if e["event"] == "Failed to load sync state"]
    assert err["error_type"] == "PermissionError" and err["problem"] == "unreadable"
    assert any(e["event"] == "Sync state not saved" for e in logs)
    assert str(tmp_path) not in repr(logs)


def test_saving_works_again_once_the_state_file_was_read(client, tmp_path, monkeypatch):
    path = _write_state(tmp_path, {"3_30": OTHER_ROOM})
    _fail_state_reads(monkeypatch, times=3)
    manager = SyncManager(client, tmp_path)
    assert manager.sync_state_problem == "unreadable"

    manager.load_sync_state()
    manager.update_total_messages(1, 10, 5)

    assert manager.sync_state_problem is None
    assert json.loads(path.read_text(encoding="utf-8")) == {"3_30": OTHER_ROOM, "1_10": {"total_messages": 5}}


def test_short_lock_on_the_state_file_is_retried(client, tmp_path, monkeypatch):
    _write_state(tmp_path, {"3_30": OTHER_ROOM})
    _fail_state_reads(monkeypatch, times=2)

    manager = SyncManager(client, tmp_path)

    assert manager.sync_state == {"3_30": OTHER_ROOM}
    assert manager.sync_state_problem is None


def test_drive_that_is_not_ready_is_not_taken_for_a_missing_file(client, tmp_path, monkeypatch):
    """``Path.exists`` answers False for some errors other than absence."""
    path = _write_state(tmp_path, {"3_30": OTHER_ROOM})
    _fail_state_reads(monkeypatch, times=100)
    with monkeypatch.context() as patched:
        patched.setattr("pysaka.manager.Path.exists", lambda self: False)
        manager = SyncManager(client, tmp_path)
        manager.update_total_messages(1, 10, 5)

    assert manager.sync_state_problem == "unreadable"
    assert json.loads(path.read_text(encoding="utf-8")) == {"3_30": OTHER_ROOM}


def test_state_file_with_invalid_utf8_is_kept_aside(client, tmp_path):
    (tmp_path / "sync_state.json").write_bytes(b'{"3_30": "\xff\xfe')

    assert SyncManager(client, tmp_path).sync_state_problem == "corrupt"

    (kept,) = tmp_path.glob("sync_state.json.corrupt-*")
    assert kept.read_bytes() == b'{"3_30": "\xff\xfe'


def test_kept_state_copies_are_bounded(client, tmp_path, time_machine):
    for day in range(1, 9):
        time_machine.move_to(f"2026-11-0{day}T00:00:00Z", tick=False)
        (tmp_path / "sync_state.json").write_text(f"{{broken {day}", encoding="utf-8")
        SyncManager(client, tmp_path)

    assert len(list(tmp_path.glob("sync_state.json.corrupt-*"))) == 5


@pytest.mark.parametrize("content", ['{"3_30": {"last_sync_ts": "壊れた', "[1, 2]"])
def test_corrupt_state_file_is_kept_aside_and_a_new_one_started(client, tmp_path, time_machine, content):
    time_machine.move_to(NOW, tick=False)
    path = tmp_path / "sync_state.json"
    path.write_text(content, encoding="utf-8")

    with capture_logs() as logs:
        manager = SyncManager(client, tmp_path)
    manager.update_total_messages(1, 10, 5)

    kept = tmp_path / f"sync_state.json.corrupt-{STAMP}"
    assert kept.read_text(encoding="utf-8") == content
    assert json.loads(path.read_text(encoding="utf-8")) == {"1_10": {"total_messages": 5}}
    assert manager.sync_state_problem == "corrupt"
    (err,) = [e for e in logs if e["event"] == "Failed to load sync state"]
    assert err["kept_as"] == kept.name and "壊れた" not in repr(logs)


def test_corrupt_state_file_that_cannot_be_moved_is_not_overwritten(client, tmp_path, monkeypatch):
    path = tmp_path / "sync_state.json"
    path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(SyncManager, "_move_corrupt_aside", staticmethod(MagicMock(side_effect=PermissionError())))

    manager = SyncManager(client, tmp_path)
    manager.update_total_messages(1, 10, 5)

    assert path.read_text(encoding="utf-8") == "{broken"
    assert manager.sync_state_problem == "unreadable"


def test_missing_state_file_is_no_problem(client, tmp_path):
    manager = SyncManager(client, tmp_path)
    assert manager.sync_state == {} and manager.sync_state_problem is None


def _messages_file(tmp_path: Path) -> Path:
    path = tmp_path / "messages" / "1 架空の部屋" / "10 架空 花子" / "messages.json"
    path.parent.mkdir(parents=True)
    return path


@pytest.mark.parametrize("content", [DAMAGED, "[1, 2]"])
async def test_rebuild_keeps_the_unreadable_messages_file_aside(client, tmp_path, time_machine, content):
    time_machine.move_to(NOW, tick=False)
    path = _messages_file(tmp_path)
    path.write_text(content, encoding="utf-8")

    with capture_logs() as logs:
        await SyncManager(client, tmp_path).sync_member(AsyncMock(), GROUP, MEMBER, [])

    kept = path.with_name(f"messages.json.corrupt-{STAMP}")
    assert kept.read_text(encoding="utf-8") == content
    assert [m["id"] for m in json.loads(path.read_text(encoding="utf-8"))["messages"]] == [2]
    assert "取り消された" not in repr(logs)


async def test_no_rebuild_leaves_the_unreadable_messages_file_in_place(client, tmp_path):
    path = _messages_file(tmp_path)
    path.write_text(DAMAGED, encoding="utf-8")
    client.get_messages.return_value = []

    await SyncManager(client, tmp_path).sync_member(AsyncMock(), GROUP, MEMBER, [])

    assert path.read_text(encoding="utf-8") == DAMAGED
    assert list(path.parent.glob("messages.json.corrupt-*")) == []


async def test_messages_file_that_cannot_be_kept_aside_is_not_overwritten(client, tmp_path, monkeypatch):
    path = _messages_file(tmp_path)
    path.write_text(DAMAGED, encoding="utf-8")
    monkeypatch.setattr(SyncManager, "_move_corrupt_aside", staticmethod(MagicMock(side_effect=PermissionError())))
    manager = SyncManager(client, tmp_path)

    assert await manager.sync_member(AsyncMock(), GROUP, MEMBER, []) == 0

    assert path.read_text(encoding="utf-8") == DAMAGED
    assert manager.get_last_ts(1, 10) is None


async def test_unreadable_messages_file_is_put_back_when_the_write_fails(client, tmp_path, monkeypatch):
    path = _messages_file(tmp_path)
    path.write_text(DAMAGED, encoding="utf-8")
    manager = SyncManager(client, tmp_path)
    monkeypatch.setattr(SyncManager, "_atomic_write_json", staticmethod(lambda target, data: False))

    assert await manager.sync_member(AsyncMock(), GROUP, MEMBER, []) == 0

    assert path.read_text(encoding="utf-8") == DAMAGED
    assert list(path.parent.glob("messages.json.corrupt-*")) == []


async def test_kept_copies_are_bounded_and_the_oldest_stays(client, tmp_path, time_machine):
    path = _messages_file(tmp_path)
    for day in range(1, 9):
        time_machine.move_to(f"2026-11-0{day}T00:00:00Z", tick=False)
        path.write_text(f"{{broken {day}", encoding="utf-8")
        await SyncManager(client, tmp_path).sync_member(AsyncMock(), GROUP, MEMBER, [])

    copies = sorted(path.parent.glob("messages.json.corrupt-*"))
    assert [c.read_text(encoding="utf-8") for c in copies] == [f"{{broken {d}" for d in (1, 5, 6, 7, 8)]
