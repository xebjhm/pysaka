"""Sign-in and silent refresh log no path, URL query or Playwright text (SDK-13)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from pysaka import Group
from pysaka.auth import BrowserAuth

USER = "架空ユーザー"
CODE = "SIGNINCODE"
PLAYWRIGHT_TEXT = (
    f"Launch failed: chrome.exe --user-data-dir=C:\\Users\\{USER}\\auth_data; "
    f'navigation to "https://example.com/callback?code={CODE}" was interrupted'
)


@pytest.fixture(autouse=True)
def no_download(monkeypatch):
    """No test here may run the Chromium installer."""
    monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(side_effect=OSError("blocked in tests")))


@pytest.fixture(autouse=True)
def playwright_objects():
    """Stubbed Playwright for every test here: ``(chromium, context, page)``; no browser is started."""
    page = MagicMock()
    page.goto = AsyncMock()
    page.evaluate = AsyncMock()
    context = MagicMock()
    context.pages = [page]
    context.add_init_script = AsyncMock()
    context.cookies = AsyncMock(return_value=[])
    context.close = AsyncMock()
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(return_value=context)
    with patch("pysaka.auth.async_playwright") as mock_pw:
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=MagicMock(chromium=chromium))
        manager.__aexit__ = AsyncMock(return_value=False)
        mock_pw.return_value = manager
        yield chromium, context, page


def _assert_clean(logs, tmp_path):
    text = repr(logs)
    assert USER not in text and CODE not in text and str(tmp_path) not in text


async def test_login_errors_log_the_type_only(playwright_objects, tmp_path):
    _, context, page = playwright_objects
    page.goto.side_effect = RuntimeError(PLAYWRIGHT_TEXT)
    context.close.side_effect = RuntimeError(PLAYWRIGHT_TEXT)

    with capture_logs() as logs, patch("asyncio.wait_for", side_effect=RuntimeError(PLAYWRIGHT_TEXT)):
        assert await BrowserAuth.login(Group.NOGIZAKA46, user_data_dir=str(tmp_path)) is None

    _assert_clean(logs, tmp_path)
    errors = {e["event"]: e.get("error_type") for e in logs}
    for event in (
        "Storage clear failed (non-fatal)",
        "Login navigation failed (ignoring)",
        "Login failed",
        "Browser close failed (non-fatal)",
    ):
        assert errors[event] == "RuntimeError"


async def test_silent_refresh_error_logs_the_type_only(playwright_objects, tmp_path):
    _, _, page = playwright_objects
    page.goto.side_effect = RuntimeError(PLAYWRIGHT_TEXT)

    with capture_logs() as logs:
        assert await BrowserAuth.refresh_token_headless(Group.NOGIZAKA46, tmp_path) is None

    _assert_clean(logs, tmp_path)
    assert any(e["event"] == "Headless refresh failed" and e["error_type"] == "RuntimeError" for e in logs)


async def test_browser_launch_failure_logs_channel_and_reason_only(playwright_objects, tmp_path):
    chromium, _, _ = playwright_objects
    chromium.launch_persistent_context.side_effect = RuntimeError(PLAYWRIGHT_TEXT)

    with capture_logs() as logs:
        assert await BrowserAuth.refresh_token_headless(Group.NOGIZAKA46, tmp_path, channel="chrome") is None

    _assert_clean(logs, tmp_path)
    failed = [e for e in logs if e["event"] == "Headless launch failed"]
    assert [(e["channel"], e["reason"]) for e in failed] == [("chrome", "launch_error"), ("msedge", "launch_error")]


def _response(url, headers):
    response = MagicMock(status=200)
    response.request.url = url
    response.request.headers = headers
    return response


async def test_captured_token_is_logged_without_the_url_query(playwright_objects, tmp_path):
    _, _, page = playwright_objects

    async def goto(*args, **kwargs):
        (handler,) = [c.args[1] for c in page.on.call_args_list if c.args[0] == "response"]
        url = f"https://api.message.nogizaka46.com/v2/groups?code={CODE}"
        await handler(_response(url, {"authorization": "Bearer tok"}))

    page.goto.side_effect = goto
    with capture_logs() as logs:
        creds = await asyncio.wait_for(BrowserAuth.refresh_token_headless(Group.NOGIZAKA46, tmp_path), timeout=5)

    assert creds is not None and creds["access_token"] == "tok"
    (entry,) = [e for e in logs if e["event"] == "Headless refresh captured token"]
    assert entry["capture_url"] == "https://api.message.nogizaka46.com/v2/groups"
    _assert_clean(logs, tmp_path)


async def test_unreadable_signin_answer_logs_the_type_only(playwright_objects, tmp_path):
    _, _, page = playwright_objects

    async def goto(*args, **kwargs):
        (handler,) = [c.args[1] for c in page.on.call_args_list if c.args[0] == "response"]
        response = _response("https://api.message.nogizaka46.com/v2/signin", {"authorization": "Bearer tok"})
        response.json = AsyncMock(side_effect=RuntimeError(PLAYWRIGHT_TEXT))
        await handler(response)

    page.goto.side_effect = goto
    with capture_logs() as logs:
        login = BrowserAuth.login(Group.NOGIZAKA46, user_data_dir=str(tmp_path))
        assert await asyncio.wait_for(login, timeout=5) is not None

    assert any(e["event"] == "Could not parse refresh_token from response" for e in logs)
    _assert_clean(logs, tmp_path)


async def test_relaunch_failure_after_the_install_logs_the_type_only(playwright_objects, tmp_path, monkeypatch):
    monkeypatch.delenv("PYSAKA_BROWSER_CHANNEL", raising=False)
    chromium, _, _ = playwright_objects
    chromium.launch_persistent_context.side_effect = [
        RuntimeError(f"Executable doesn't exist at C:\\Users\\{USER}"),
        RuntimeError(PLAYWRIGHT_TEXT),
    ]
    install = AsyncMock(return_value=True)
    with patch.object(BrowserAuth, "_install_bundled_chromium", install), capture_logs() as logs:
        assert await BrowserAuth.refresh_token_headless(Group.NOGIZAKA46, tmp_path) is None

    install.assert_awaited_once()
    assert [e["reason"] for e in logs if e["event"] == "Headless launch failed"] == ["browser_missing", "after_install"]
    _assert_clean(logs, tmp_path)


async def test_missing_auth_dir_is_logged_without_its_path(tmp_path):
    with capture_logs() as logs:
        assert await BrowserAuth.refresh_token_headless(Group.NOGIZAKA46, tmp_path / USER) is None

    _assert_clean(logs, tmp_path)
    assert [e.get("reason") for e in logs] == ["auth_dir_missing"]
