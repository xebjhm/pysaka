"""The one-time Chromium download reports its real result and does not block the loop (SDK-11).

Nothing is downloaded: both the subprocess and Playwright's own ``main`` are stubbed.
"""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from pysaka.auth import BrowserAuth


@pytest.fixture(autouse=True)
def start_process(monkeypatch):
    """Stub of ``asyncio.create_subprocess_exec``; set ``.return_value`` to a :func:`_process`."""
    start = AsyncMock()
    monkeypatch.setattr("asyncio.create_subprocess_exec", start)
    monkeypatch.setattr("playwright.__main__.main", MagicMock(side_effect=SystemExit(1)))
    return start


def _process(wait, returncode):
    process = MagicMock()
    process.wait = wait
    process.returncode = returncode
    return process


def _running_process():
    """A process that runs until it is killed; ``.reaped`` lists the exit codes read after that."""
    killed = asyncio.Event()
    process = _process(None, None)
    process.waited_for = asyncio.Event()
    process.reaped = []

    async def wait():
        process.waited_for.set()
        await killed.wait()
        process.reaped.append(-9)
        return -9

    process.wait = wait
    process.kill = MagicMock(side_effect=killed.set)
    return process


@pytest.mark.parametrize(("exit_code", "expected"), [(0, True), (1, False)])
async def test_install_reports_the_exit_code(start_process, exit_code, expected):
    start_process.return_value = _process(AsyncMock(return_value=exit_code), exit_code)

    with capture_logs() as logs:
        assert await BrowserAuth._install_bundled_chromium() is expected

    assert start_process.call_args.args[-2:] == ("install", "chromium")
    assert start_process.call_args.kwargs["env"]["PLAYWRIGHT_BROWSERS_PATH"] == os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    succeeded = [e for e in logs if e["event"] == "Playwright chromium installed successfully."]
    failed = [e for e in logs if e["event"] == "Playwright chromium install failed"]
    assert bool(succeeded) is expected
    assert [e["exit_code"] for e in failed] == ([] if expected else [exit_code])


async def test_other_tasks_run_during_the_install(start_process):
    started, done = asyncio.Event(), asyncio.Event()

    async def wait():
        started.set()
        await done.wait()
        return 0

    start_process.return_value = _process(wait, 0)
    install = asyncio.create_task(BrowserAuth._install_bundled_chromium())
    await asyncio.wait_for(started.wait(), timeout=5)
    assert not install.done()
    done.set()
    assert await install is True


async def test_install_that_takes_too_long_is_stopped(start_process, monkeypatch):
    monkeypatch.setattr("pysaka.auth._CHROMIUM_INSTALL_TIMEOUT", 0.01)
    process = start_process.return_value = _running_process()

    assert await BrowserAuth._install_bundled_chromium() is False

    process.kill.assert_called_once()
    assert process.reaped == [-9]


async def test_cancelled_install_stops_the_download(start_process):
    process = start_process.return_value = _running_process()
    install = asyncio.create_task(BrowserAuth._install_bundled_chromium())
    await asyncio.wait_for(process.waited_for.wait(), timeout=5)
    install.cancel()

    with pytest.raises(asyncio.CancelledError):
        await install
    process.kill.assert_called_once()
    assert process.reaped == [-9]


async def test_install_that_cannot_start_returns_false(start_process):
    start_process.side_effect = OSError("C:\\Users\\架空\\node.exe")

    with capture_logs() as logs:
        assert await BrowserAuth._install_bundled_chromium() is False

    assert "架空" not in repr(logs)
