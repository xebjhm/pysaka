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


def _streaming(chunks):
    """A 200 answer whose stream is the async generator function ``chunks``."""
    resp = stream_response(b"")
    resp.content.iter_chunked = lambda size: chunks()
    return resp


def _record_disk_calls(monkeypatch):
    """Records each fsync with the size the file has on disk at that moment."""
    calls: list = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        calls.append(("fsync", os.fstat(fd).st_size))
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


def _cancel_entries(logs):
    return [e for e in logs if e["event"] == "Download cancelled"]


async def test_cancel_while_streaming_leaves_no_part(client, target):
    started = asyncio.Event()

    async def chunks():
        yield b"wh"
        started.set()
        await asyncio.Event().wait()

    with capture_logs() as logs:
        task = asyncio.create_task(client.download_file(_session(_streaming(chunks)), URL, target))
        await started.wait()
        assert _part(target).exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert list(target.parent.iterdir()) == []
    (entry,) = _cancel_entries(logs)
    assert entry["attempt"] == 1 and "url" not in entry


async def test_cancel_during_the_retry_wait_leaves_no_part(client, target, monkeypatch):
    waiting = asyncio.Event()

    async def wait_for_ever(delay):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("asyncio.sleep", wait_for_ever)
    session = _session(_chunked([b"wh"], asyncio.TimeoutError()))

    with capture_logs() as logs:
        task = asyncio.create_task(client.download_file(session, URL, target))
        await waiting.wait()
        assert _part(target).exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert list(target.parent.iterdir()) == []
    (entry,) = _cancel_entries(logs)
    assert entry["attempt"] == 1 and "url" not in entry


async def test_second_download_to_one_path_that_breaks_leaves_the_finished_file_intact(client, target):
    first_half, second_half, first_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    parts: list = []

    async def first():
        yield b"wh"
        first_half.set()
        await second_half.wait()
        yield b"ole"

    async def second():
        yield b"xx"
        parts.extend(p.name for p in target.parent.glob("*.part"))
        second_half.set()
        await first_done.wait()
        raise asyncio.TimeoutError()

    one = asyncio.create_task(client.download_file(_session(_streaming(first)), URL, target))
    await first_half.wait()
    two = asyncio.create_task(client.download_file(_session(_streaming(second)), URL, target, retries=1))

    assert await one is True
    first_done.set()
    assert await two is False

    assert len(set(parts)) == 2 and _part(target).name in parts
    assert target.read_bytes() == b"whole"
    assert list(target.parent.iterdir()) == [target]


async def test_part_name_is_free_again_after_a_download(client, target):
    assert await client.download_file(_session(stream_response(b"whole")), URL, target) is True
    target.unlink()
    seen: list = []

    async def chunks():
        yield b"whole"
        seen.extend(p.name for p in target.parent.glob("*.part"))

    assert await client.download_file(_session(_streaming(chunks)), URL, target) is True
    assert seen == [_part(target).name]


async def test_part_file_left_by_a_killed_run_is_not_a_finished_file(client, target):
    _part(target).write_bytes(b"half")

    assert await client.download_file(_session(stream_response(b"whole")), URL, target) is True

    assert target.read_bytes() == b"whole"
    assert not _part(target).exists()


async def test_download_is_flushed_and_fsynced_before_the_rename(client, target, monkeypatch):
    calls = _record_disk_calls(monkeypatch)

    assert await client.download_file(_session(stream_response(b"whole")), URL, target) is True

    assert calls == [("fsync", len(b"whole")), "replace"]


def test_state_file_is_flushed_and_fsynced_before_the_rename(tmp_path, monkeypatch):
    calls = _record_disk_calls(monkeypatch)
    path = tmp_path / "sync_state.json"

    assert SyncManager._atomic_write_json(path, {"名前": "花子"}) is True

    assert calls == [("fsync", path.stat().st_size), "replace"]
    assert path.stat().st_size > 0


def _failing_fsync(monkeypatch, code):
    def fail(fd):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr("os.fsync", fail)


@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOTSUP])
async def test_file_system_without_fsync_is_written_to_anyway(client, target, tmp_path, monkeypatch, code):
    _failing_fsync(monkeypatch, code)
    state = tmp_path / "sync_state.json"

    with capture_logs() as logs:
        assert await client.download_file(_session(stream_response(b"whole")), URL, target) is True
        assert SyncManager._atomic_write_json(state, {"名前": "花子"}) is True

    assert target.read_bytes() == b"whole"
    assert state.exists()
    entries = [e for e in logs if e["event"] == "fsync_unsupported"]
    assert [(e["errno"], e["error_type"]) for e in entries] == [(code, "OSError")] * 2


async def test_any_other_fsync_error_still_fails(client, target, tmp_path, monkeypatch):
    _failing_fsync(monkeypatch, errno.EIO)

    assert await client.download_file(_session(*[stream_response(b"whole") for _ in range(3)]), URL, target) is False
    assert SyncManager._atomic_write_json(tmp_path / "sync_state.json", {}) is False

    assert list(tmp_path.iterdir()) == []


async def test_full_drive_at_fsync_raises_and_keeps_no_part(client, target, monkeypatch):
    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("os.fsync", full)
    session = _session(stream_response(b"whole"))

    with pytest.raises(StorageFullError):
        await client.download_file(session, URL, target)

    assert session.get.call_count == 1
    assert list(target.parent.iterdir()) == []
