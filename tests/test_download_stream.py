"""Media is streamed to disk, with a read timeout and an fsync before the rename."""

import asyncio
import errno
import os
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from conftest import stream_response
from structlog.testing import capture_logs

from pysaka import StorageFullError
from pysaka.config import MEDIA_CHUNK_BYTES
from pysaka.manager import SyncManager

URL = "https://cdn.example.com/a.jpg"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())


@pytest.fixture
def target(tmp_path):
    return tmp_path / "写真.jpg"


def _part(target):
    return target.with_name(target.name + ".part")


def _session(*responses):
    """A session whose successive GETs answer with ``responses``."""
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(side_effect=list(responses))
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    return session


def _chunked(chunks, error=None):
    """A 200 answer whose stream yields ``chunks`` and then raises ``error``, if one is given."""
    sizes = []

    async def iter_chunked(size):
        sizes.append(size)
        for chunk in chunks:
            yield chunk
        if error is not None:
            raise error

    resp = stream_response(b"")
    resp.content.iter_chunked = iter_chunked
    resp.read = AsyncMock()
    resp.sizes = sizes
    return resp


def _record_disk_calls(monkeypatch):
    calls: list = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        calls.append("fsync")
        real_fsync(fd)

    def replace(src, dst):
        calls.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr("os.fsync", fsync)
    monkeypatch.setattr("os.replace", replace)
    return calls


async def test_body_is_streamed_to_part_in_chunks(client, target):
    resp = _chunked([b"aaa", b"bbb", b"c"])

    assert await client.download_file(_session(resp), URL, target) is True

    resp.read.assert_not_called()
    assert resp.sizes == [MEDIA_CHUNK_BYTES]
    assert target.read_bytes() == b"aaa" + b"bbb" + b"c"
    assert not _part(target).exists()


async def test_request_uses_read_timeout_and_no_total(client, target):
    session = _session(stream_response(b"whole"))

    assert await client.download_file(session, URL, target) is True

    timeout = session.get.call_args.kwargs["timeout"]
    assert (timeout.total, timeout.sock_connect, timeout.sock_read) == (None, 30.0, 60.0)
    assert isinstance(timeout, aiohttp.ClientTimeout)


async def test_stream_that_breaks_leaves_no_file_and_is_retried(client, target):
    session = _session(_chunked([b"wh"], asyncio.TimeoutError()), stream_response(b"whole"))

    with capture_logs() as logs:
        assert await client.download_file(session, URL, target) is True

    assert session.get.call_count == 2
    assert target.read_bytes() == b"whole"
    assert not _part(target).exists()
    assert [e["error_type"] for e in logs if e["event"] == "Download error (will retry)"] == [
        asyncio.TimeoutError.__name__
    ]


async def test_stream_that_always_breaks_leaves_nothing(client, target):
    session = _session(*[_chunked([b"wh"], asyncio.TimeoutError()) for _ in range(3)])

    assert await client.download_file(session, URL, target) is False

    assert list(target.parent.iterdir()) == []


async def test_cancelled_download_leaves_no_part(client, target):
    session = _session(_chunked([b"wh"], asyncio.CancelledError()))

    with capture_logs() as logs, pytest.raises(asyncio.CancelledError):
        await client.download_file(session, URL, target)

    assert list(target.parent.iterdir()) == []
    assert [e["log_level"] for e in logs if e["event"] == "Download cancelled"] == ["info"]


async def test_part_file_left_by_a_killed_run_is_not_a_finished_file(client, target):
    _part(target).write_bytes(b"half")

    assert await client.download_file(_session(stream_response(b"whole")), URL, target) is True

    assert target.read_bytes() == b"whole"
    assert not _part(target).exists()


async def test_download_is_fsynced_before_the_rename(client, target, monkeypatch):
    calls = _record_disk_calls(monkeypatch)

    assert await client.download_file(_session(stream_response(b"whole")), URL, target) is True

    assert calls == ["fsync", "replace"]


def test_state_file_is_fsynced_before_the_rename(tmp_path, monkeypatch):
    calls = _record_disk_calls(monkeypatch)

    assert SyncManager._atomic_write_json(tmp_path / "sync_state.json", {"名前": "花子"}) is True

    assert calls == ["fsync", "replace"]


async def test_full_drive_at_fsync_raises_and_keeps_no_part(client, target, monkeypatch):
    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("os.fsync", full)
    session = _session(stream_response(b"whole"))

    with pytest.raises(StorageFullError):
        await client.download_file(session, URL, target)

    assert session.get.call_count == 1
    assert list(target.parent.iterdir()) == []
