"""``BrowserAuth.login`` says why it returned ``None`` through ``on_failure``."""

import asyncio
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs
from test_auth import _authed_response, mock_playwright_env  # noqa: F401

from pysaka import Group
from pysaka.auth import BrowserAuth


@pytest.fixture
def playwright(mock_playwright_env):  # noqa: F811
    """The shared Playwright fake, with the page's event handlers kept by name."""
    chromium_owner, browser, context, page = mock_playwright_env
    handlers = {}
    page.on.side_effect = lambda event, callback: handlers.__setitem__(event, callback)
    return chromium_owner, browser, context, page, handlers


async def _login(**kwargs):
    reasons = []
    kwargs.setdefault("on_failure", reasons.append)
    result = await asyncio.wait_for(BrowserAuth.login(Group.NOGIZAKA46, **kwargs), timeout=5)
    return result, reasons


async def _run_out(future, timeout):
    """What ``asyncio.wait_for`` does when the time is up."""
    future.cancel()
    raise asyncio.TimeoutError


async def _login_that_times_out():
    reasons = []
    with patch("asyncio.wait_for", side_effect=_run_out):
        result = await BrowserAuth.login(Group.NOGIZAKA46, on_failure=reasons.append)
    return result, reasons


async def test_offline_when_the_sign_in_page_does_not_load(playwright):
    *_, page, _handlers = playwright
    page.goto.side_effect = RuntimeError("net::ERR_INTERNET_DISCONNECTED")

    result, reasons = await _login_that_times_out()

    assert result is None
    assert reasons == ["offline"]


async def test_offline_wins_over_closing_the_window_afterwards(playwright):
    *_, page, handlers = playwright

    def fail_then_close(*_args, **_kwargs):
        # Runs once login() is waiting for the token, i.e. after the load has failed.
        asyncio.get_running_loop().call_soon(handlers["close"])
        raise RuntimeError("net::ERR_INTERNET_DISCONNECTED")

    page.goto.side_effect = fail_then_close

    result, reasons = await _login()

    assert result is None
    assert reasons == ["offline"]


async def test_closed_when_the_window_is_closed(playwright):
    *_, page, handlers = playwright
    page.goto.side_effect = lambda *_args, **_kwargs: handlers["close"]()

    result, reasons = await _login()

    assert result is None
    assert reasons == ["closed"]


async def test_window_closed_while_loading_reports_closed(playwright):
    """Playwright makes the pending load raise; that does not mean the user is offline."""
    *_, page, handlers = playwright

    def close_while_loading(*_args, **_kwargs):
        handlers["close"]()
        raise RuntimeError("Target page, context or browser has been closed")

    page.goto.side_effect = close_while_loading

    result, reasons = await _login()

    assert result is None
    assert reasons == ["closed"]


async def test_window_closed_while_loading_reports_closed_before_the_close_event(playwright):
    """The load may raise before Playwright delivers the close event."""
    *_, page, _handlers = playwright
    page.goto.side_effect = RuntimeError("Target page, context or browser has been closed")
    page.is_closed.return_value = True

    result, reasons = await _login()

    assert result is None
    assert reasons == ["closed"]


async def test_page_that_cannot_tell_whether_it_is_closed_counts_as_open(playwright):
    *_, page, _handlers = playwright
    page.goto.side_effect = RuntimeError("net::ERR_INTERNET_DISCONNECTED")
    page.is_closed.side_effect = RuntimeError("dead page object")

    result, reasons = await _login_that_times_out()

    assert result is None
    assert reasons == ["offline"]


async def test_timeout_when_the_wait_runs_out(playwright):
    result, reasons = await _login_that_times_out()

    assert result is None
    assert reasons == ["timeout"]


async def test_closing_the_browser_during_cleanup_is_not_reported_as_closed(playwright):
    _, browser, _, _, handlers = playwright
    browser.close.side_effect = lambda: handlers["close"]()

    result, reasons = await _login_that_times_out()

    assert result is None
    assert reasons == ["timeout"]
    browser.close.assert_awaited_once()


async def test_error_when_the_session_cannot_be_read(playwright):
    """A token arrived, so a navigation that failed afterwards is not "offline"."""
    _, _, context, page, handlers = playwright
    context.cookies.side_effect = RuntimeError("no cookies")

    async def answer_then_fail(*_args, **_kwargs):
        await handlers["response"](_authed_response())
        raise RuntimeError("navigation interrupted")

    page.goto.side_effect = answer_then_fail

    result, reasons = await _login()

    assert result is None
    assert reasons == ["error"]


async def test_success_calls_nothing(playwright):
    *_, page, handlers = playwright

    async def answer(*_args, **_kwargs):
        await handlers["response"](_authed_response())

    page.goto.side_effect = answer

    result, reasons = await _login()

    assert result is not None and result["access_token"] == "AT"
    assert reasons == []


async def test_raising_callback_does_not_break_the_login_result(playwright):
    *_, page, handlers = playwright
    page.goto.side_effect = lambda *_args, **_kwargs: handlers["close"]()

    def on_failure(reason):
        raise ValueError("秘密の値")

    with capture_logs() as logs:
        result, _ = await _login(on_failure=on_failure)

    assert result is None
    (entry,) = [e for e in logs if e["event"] == "Login failure callback failed"]
    assert entry["error_type"] == "ValueError"
    assert "秘密の値" not in repr(logs)


async def test_the_reason_is_logged_without_a_callback(playwright):
    *_, page, handlers = playwright
    page.goto.side_effect = lambda *_args, **_kwargs: handlers["close"]()

    with capture_logs() as logs:
        result, _ = await _login(on_failure=None)

    assert result is None
    assert [e["reason"] for e in logs if e["event"] == "Login did not finish"] == ["closed"]


async def test_not_called_when_the_browser_cannot_be_launched(playwright):
    chromium_owner, *_ = playwright
    chromium_owner.chromium.launch.side_effect = RuntimeError("Executable doesn't exist")
    reasons = []

    with pytest.raises(RuntimeError):
        await BrowserAuth.login(Group.NOGIZAKA46, on_failure=reasons.append)

    assert reasons == []
