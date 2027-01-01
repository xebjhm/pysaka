"""A full drive raises StorageFullError instead of looking like an ordinary failure."""

# ruff: noqa: F811  (the fixtures imported from test_media_give_up are test arguments)

import errno
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiofiles
import pytest
from structlog.testing import capture_logs
from test_media_give_up import GROUP, KEY, MEMBER, _answer, _rows, _session, _sync, manager, no_waiting  # noqa: F401

from pysaka import SakaError, StorageFullError
from pysaka.exceptions import is_disk_full
from pysaka.manager import SyncManager


def _no_space(*args, **kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


class _FullDiskFile:
    """A file opened for writing on a full drive: it is created, its write fails."""

    def __init__(self, path):
        self.path = Path(path)

    async def __aenter__(self):
        self.path.write_bytes(b"par")
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def write(self, data):
        _no_space()


@pytest.fixture
def full_disk_downloads(monkeypatch):
    real_open = aiofiles.open

    def fake_open(path, mode="r", *args, **kwargs):
        if mode == "wb":
            return _FullDiskFile(path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("aiofiles.open", fake_open)


def _picture_rows(count):
    return [
        {
            "id": 200 + n,
            "member_id": 134,
            "type": "picture",
            "file": f"https://cdn.example.com/{n}.jpg",
            "published_at": f"2026-01-0{n + 1}T00:00:00Z",
            "text": "こんにちは 🎉",
        }
        for n in range(count)
    ]


def _storage_full_logs(logs):
    return [(e["where"], e["log_level"]) for e in logs if e["event"] == "storage_full"]


async def test_download_raises_storage_full_and_keeps_no_part(manager, tmp_path, full_disk_downloads):
    session = _session(200, b"JPEG")
    target = tmp_path / "写真.jpg"

    with capture_logs() as logs, pytest.raises(StorageFullError) as err:
        await manager.client.download_file(session, "https://cdn.example.com/a.jpg", target)

    assert isinstance(err.value, SakaError)
    assert err.value.__cause__.errno == errno.ENOSPC
    assert not target.exists() and not target.with_name(target.name + ".part").exists()
    assert session.get.call_count == 1  # no second and third attempt
    assert _storage_full_logs(logs) == [("download", "error")]


@pytest.mark.parametrize("failing", ["os.replace", "json.dump"])
async def test_state_write_raises_storage_full_and_old_file_survives(manager, monkeypatch, failing):
    manager.update_sync_state(79, 134, 100, 1, last_ts="2026-01-01T00:00:00Z")
    before = manager.state_file.read_text(encoding="utf-8")
    manager.sync_state[KEY]["total_messages"] = 2
    write = MagicMock(side_effect=_no_space)
    monkeypatch.setattr(failing, write)

    with capture_logs() as logs, pytest.raises(StorageFullError) as err:
        manager.save_sync_state()

    assert err.value.__cause__.errno == errno.ENOSPC
    assert write.call_count == 1  # not retried like a file lock
    assert manager.state_file.read_text(encoding="utf-8") == before
    assert list(manager.state_file.parent.glob("*.tmp")) == []
    assert _storage_full_logs(logs) == [("state", "error")]


def test_other_write_errors_still_return_false(manager, monkeypatch):
    def denied(*args, **kwargs):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr("json.dump", denied)
    assert manager.save_sync_state() is False


def test_unreadable_file_is_put_back_when_the_drive_is_full(tmp_path, monkeypatch):
    path = tmp_path / "messages.json"
    path.write_text("{こわれた", encoding="utf-8")
    monkeypatch.setattr("json.dump", _no_space)

    with pytest.raises(StorageFullError):
        SyncManager._locked_update(path, lambda current: ({"messages": []}, None), on_corrupt="keep_on_write")

    assert path.read_text(encoding="utf-8") == "{こわれた"
    assert [p.name for p in tmp_path.iterdir()] == ["messages.json"]


async def test_sync_member_lets_storage_full_through(manager, monkeypatch):
    real_replace = os.replace

    def replace(src, dst):
        if Path(dst).name == "messages.json":
            _no_space()
        real_replace(src, dst)

    monkeypatch.setattr("os.replace", replace)

    with capture_logs() as logs, pytest.raises(StorageFullError):
        await _sync(manager, 200, b"JPEG")

    assert manager.get_last_ts(79, 134) is None
    assert _storage_full_logs(logs) == [("messages", "error")]
    assert not [e for e in logs if e["event"] == "Error syncing member"]


async def test_metadata_write_lets_storage_full_through(manager, monkeypatch):
    member_dir = manager._member_dir_path(GROUP, MEMBER)
    await manager.sync_member(MagicMock(), GROUP, MEMBER, [], prefetched_messages=_rows())
    monkeypatch.setattr("json.dump", _no_space)

    with pytest.raises(StorageFullError):
        await manager.update_message_metadata(member_dir / "messages.json", {101: {"width": 1}})


async def test_media_queue_stops_at_the_first_full_disk(manager, full_disk_downloads):
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_picture_rows(6))
    assert len(queue) == 6
    session = _session(200, b"JPEG")

    with pytest.raises(StorageFullError):
        await manager.process_media_queue(session, queue)

    assert session.get.call_count == 6  # one attempt each
    assert manager.given_up_media() == []  # nothing counted as unavailable
    assert not manager.sync_state[KEY].get("unavailable_media")
    assert list(manager.output_dir.rglob("*.part")) == []


async def test_media_queue_saves_the_counted_tries_before_raising(manager, full_disk_downloads):
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_picture_rows(2))
    session = MagicMock()
    session.get = MagicMock(side_effect=lambda url, **kw: _answer(404 if url.endswith("/0.jpg") else 200, b"JPEG"))

    with pytest.raises(StorageFullError):
        await manager.process_media_queue(session, queue)

    stored = json.loads(manager.state_file.read_text(encoding="utf-8"))
    assert list(stored[KEY]["unavailable_media"]) == ["200"]


async def test_media_queue_still_raises_other_errors(manager):
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_rows())
    manager.client.download_file = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        await manager.process_media_queue(MagicMock(), queue)


def test_other_os_errors_stay_ordinary_failures():
    assert is_disk_full(OSError(errno.EACCES, "x")) is False
    assert is_disk_full(ValueError("x")) is False


def test_full_drive_and_full_quota_are_recognised():
    assert is_disk_full(OSError(errno.ENOSPC, "x")) is True
    if hasattr(errno, "EDQUOT"):
        assert is_disk_full(OSError(errno.EDQUOT, "x")) is True
    windows = OSError("x")
    windows.winerror = 112
    assert is_disk_full(windows) is True


PICTURE = {"id": 1, "type": "picture", "file": "https://cdn.example.com/a.jpg"}


@pytest.fixture
def full_disk_folders(manager, monkeypatch):
    """No folder can be created any more (asks for ``manager`` first, so its own exist)."""
    monkeypatch.setattr("pathlib.Path.mkdir", _no_space)


async def test_sync_member_folder_creation_raises_storage_full(manager, full_disk_folders):
    with capture_logs() as logs, pytest.raises(StorageFullError) as err:
        await manager.sync_member(MagicMock(), GROUP, MEMBER, [], prefetched_messages=_rows())

    assert err.value.__cause__.errno == errno.ENOSPC
    assert _storage_full_logs(logs) == [("messages", "error")]


async def test_sync_member_folder_rename_raises_storage_full(manager, monkeypatch):
    (manager._member_dir_path(GROUP, MEMBER).parent / "134 旧名").mkdir(parents=True)
    monkeypatch.setattr("pathlib.Path.rename", _no_space)

    with pytest.raises(StorageFullError):
        await manager.sync_member(MagicMock(), GROUP, MEMBER, [], prefetched_messages=_rows())


@pytest.mark.parametrize("call", ["download_file", "download_message_media"])
async def test_download_folder_creation_raises_storage_full(manager, tmp_path, full_disk_folders, call):
    session = _session(200, b"JPEG")

    with capture_logs() as logs, pytest.raises(StorageFullError):
        if call == "download_file":
            await manager.client.download_file(session, PICTURE["file"], tmp_path / "new" / "a.jpg")
        else:
            await manager.client.download_message_media(session, PICTURE, tmp_path)

    assert session.get.call_count == 0
    assert _storage_full_logs(logs) == [("download", "error")]


async def test_download_message_media_lets_storage_full_through(manager, tmp_path, full_disk_downloads):
    with capture_logs() as logs, pytest.raises(StorageFullError):
        await manager.client.download_message_media(_session(200, b"JPEG"), PICTURE, tmp_path)

    assert _storage_full_logs(logs) == [("download", "error")]
    assert not [e for e in logs if e["event"] == "Message media download error"]


async def test_media_queue_prefers_storage_full_over_another_error(manager):
    queue: list = []
    await manager.sync_member(MagicMock(), GROUP, MEMBER, queue, prefetched_messages=_picture_rows(2))
    manager.client.download_file = AsyncMock(side_effect=[RuntimeError("boom"), StorageFullError()])

    with pytest.raises(StorageFullError):
        await manager.process_media_queue(MagicMock(), queue)
