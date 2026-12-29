"""A token refresh that could not be asked for is a passing failure, not a lost sign-in (SDK-1)."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from structlog.testing import capture_logs

import pysaka.client
from pysaka import ApiError, AuthError, Client, Group, RateLimitedError, RefreshFailedError, SessionExpiredError

SECRET = "SECRET-秘密"


@pytest.fixture(autouse=True)
def no_marks_from_other_tests(monkeypatch):
    """The memory of unanswered refreshes is process-wide; each test starts with an empty one."""
    # raising=False: on code without this memory each test still fails on its own assertion.
    monkeypatch.setattr("pysaka.client._UNSETTLED_REFRESHES", {}, raising=False)


def _answer(status, body=None, json_error=None):
    resp = MagicMock()
    resp.status = status
    resp.cookies = {}
    resp.headers = {"Retry-After": "30"} if status == 429 else {}
    resp.json = AsyncMock(return_value=body, side_effect=json_error)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _unreachable(exc):
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(side_effect=exc)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _content_type_error():
    return aiohttp.ContentTypeError(MagicMock(), (), status=200, message=SECRET)


@pytest.fixture(autouse=True)
def headless():
    """Stands in for the browser refresh in every test here, so none can start a real one."""
    with patch("pysaka.auth.BrowserAuth.refresh_token_headless", new=AsyncMock(return_value=None)) as mock:
        yield mock


@pytest.fixture(params=["refresh_token", "cookies"])
def client(request, tmp_path):
    credential = {"refresh_token": "rt"} if request.param == "refresh_token" else {"cookies": {"session": "old"}}
    return Client(Group.HINATAZAKA46, access_token="expired", auth_dir=tmp_path, **credential)


def _session(answer):
    session = MagicMock()
    session.post = MagicMock(return_value=answer)
    return session


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientConnectionError(SECRET),
        aiohttp.ServerDisconnectedError(SECRET),
        asyncio.TimeoutError(SECRET),
    ],
)
async def test_unreachable_service_is_a_passing_failure_without_a_browser(client, headless, exc):
    with capture_logs() as logs, pytest.raises(ApiError) as raised:
        await client.refresh_access_token(_session(_unreachable(exc)))

    assert not isinstance(raised.value, AuthError)
    headless.assert_not_awaited()
    assert SECRET not in repr(logs) and SECRET not in str(raised.value)
    (entry,) = [e for e in logs if e["event"] == "Token refresh unavailable"]
    assert entry["error_type"] == type(exc).__name__


@pytest.mark.parametrize("status", [500, 503])
async def test_server_error_is_a_passing_failure_without_a_browser(client, headless, status):
    with pytest.raises(ApiError) as raised:
        await client.refresh_access_token(_session(_answer(status)))

    assert raised.value.status_code == status
    headless.assert_not_awaited()


async def test_rate_limited_refresh_raises_rate_limited_without_a_browser(client, headless):
    with pytest.raises(RateLimitedError) as raised:
        await client.refresh_access_token(_session(_answer(429)))

    assert raised.value.retry_after == 30.0
    headless.assert_not_awaited()


@pytest.mark.parametrize("error", [_content_type_error(), ValueError(SECRET)])
async def test_unreadable_200_is_a_passing_failure(client, headless, error):
    """A maintenance or hotel login page: HTML, or marked as JSON without being it."""
    with pytest.raises(ApiError):
        await client.refresh_access_token(_session(_answer(200, json_error=error)))

    headless.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        _content_type_error(),
        json.JSONDecodeError("bad", SECRET, 0),
        UnicodeDecodeError("utf-8", SECRET.encode("utf-8"), 0, 1, "bad"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_unreadable_200_does_not_carry_the_parse_error(client, headless, error):
    """The parse error holds the answer (fresh tokens) or the request headers (the cookie)."""
    with capture_logs() as logs, pytest.raises(ApiError) as raised:
        await client.refresh_access_token(_session(_answer(200, json_error=error)))

    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert raised.value.status_code is None
    assert SECRET not in str(raised.value) and SECRET not in repr(logs)
    (entry,) = [e for e in logs if e["event"] == "Token refresh unavailable"]
    assert entry["error_type"] == type(error).__name__
    headless.assert_not_awaited()


@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError(SECRET), asyncio.TimeoutError(SECRET)])
async def test_unreachable_service_keeps_its_cause(client, error):
    with pytest.raises(ApiError) as raised:
        await client.refresh_access_token(_session(_unreachable(error)))
    assert raised.value.__cause__ is error


async def test_passing_failure_keeps_the_credentials_and_a_retry_succeeds(client, headless):
    before = (client.access_token, client.refresh_token, dict(client.cookies or {}))
    with pytest.raises(ApiError):
        await client.refresh_access_token(_session(_unreachable(aiohttp.ClientConnectionError())))
    assert (client.access_token, client.refresh_token, dict(client.cookies or {})) == before

    assert await client.refresh_access_token(_session(_answer(200, {"access_token": "fresh"}))) is True
    assert client.access_token == "fresh"


async def test_passing_failure_saves_nothing(client, headless):
    client.token_manager = MagicMock()
    with pytest.raises(ApiError):
        await client.refresh_access_token(_session(_answer(503)))

    client.token_manager.save_session.assert_not_called()


async def test_cookies_are_not_tried_after_the_refresh_token_met_a_passing_failure(tmp_path, headless):
    client = Client(
        Group.HINATAZAKA46, access_token="old", refresh_token="rt", cookies={"session": "old"}, auth_dir=tmp_path
    )
    session = _session(_answer(503))
    with pytest.raises(ApiError):
        await client.refresh_access_token(session)

    session.post.assert_called_once()


@pytest.mark.parametrize(("status", "body"), [(401, None), (403, None), (200, {})])
async def test_refused_refresh_still_tries_the_browser_and_raises_refresh_failed(client, headless, status, body):
    with pytest.raises(RefreshFailedError):
        await client.refresh_access_token(_session(_answer(status, body)))

    headless.assert_awaited_once()


@pytest.fixture
def cookie_client(tmp_path):
    return Client(Group.HINATAZAKA46, access_token="expired", cookies={"session": "old"}, auth_dir=tmp_path)


@pytest.mark.parametrize("error", [_content_type_error(), ValueError(SECRET)])
async def test_refused_cookie_with_unreadable_body_is_still_a_refusal(cookie_client, headless, error):
    with pytest.raises(RefreshFailedError):
        await cookie_client.refresh_access_token(_session(_answer(400, json_error=error)))

    headless.assert_awaited_once()


ENDED = {"code": "invalid_parameter", "message": SECRET}


async def _lose_the_answer(client):
    with pytest.raises(ApiError):
        await client.refresh_access_token(_session(_unreachable(asyncio.TimeoutError())))


async def test_session_ended_after_a_lost_answer_tries_the_browser(cookie_client, headless):
    """The lost answer may have carried the new cookie, so "ended" may only mean "old cookie"."""
    await _lose_the_answer(cookie_client)
    headless.return_value = {"access_token": "from-browser", "cookies": {"session": "new"}}

    assert await cookie_client.refresh_access_token(_session(_answer(400, ENDED))) is True

    headless.assert_awaited_once()
    assert (cookie_client.access_token, cookie_client.cookies) == ("from-browser", {"session": "new"})


async def test_session_ended_after_an_unparsable_answer_tries_the_browser(cookie_client, headless):
    """An answer that could not be parsed may have carried the new cookie as well."""
    with pytest.raises(ApiError):
        await cookie_client.refresh_access_token(_session(_answer(200, json_error=_content_type_error())))
    headless.return_value = {"access_token": "from-browser", "cookies": {"session": "new"}}

    assert await cookie_client.refresh_access_token(_session(_answer(400, ENDED))) is True

    headless.assert_awaited_once()


async def test_session_ended_is_final_when_the_browser_fails_too(cookie_client, headless):
    await _lose_the_answer(cookie_client)
    for _ in range(2):
        with pytest.raises(SessionExpiredError):
            await cookie_client.refresh_access_token(_session(_answer(400, ENDED)))

    headless.assert_awaited_once()  # one try after the lost answer, not one per refusal


async def test_session_ended_without_a_lost_answer_does_not_try_the_browser(cookie_client, headless):
    with pytest.raises(SessionExpiredError):
        await cookie_client.refresh_access_token(_session(_answer(400, ENDED)))

    headless.assert_not_awaited()


async def test_a_successful_refresh_settles_the_lost_answer(cookie_client, headless):
    await _lose_the_answer(cookie_client)
    await cookie_client.refresh_access_token(_session(_answer(200, {"access_token": "fresh"})))
    with pytest.raises(SessionExpiredError):
        await cookie_client.refresh_access_token(_session(_answer(400, ENDED)))

    headless.assert_not_awaited()


def _renewal_client(tmp_path, group=Group.HINATAZAKA46, **credential):
    """A new client per renewal, as an app that reloads the stored session builds it."""
    return Client(group, access_token="expired", auth_dir=tmp_path, **(credential or {"cookies": {"session": "old"}}))


async def _refused_as_ended(client):
    with pytest.raises(SessionExpiredError):
        await client.refresh_access_token(_session(_answer(400, ENDED)))


async def test_lost_answer_is_remembered_across_clients(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    headless.return_value = {"access_token": "from-browser", "cookies": {"session": "new"}}
    second = _renewal_client(tmp_path)

    assert await second.refresh_access_token(_session(_answer(400, ENDED))) is True

    headless.assert_awaited_once()
    assert second.access_token == "from-browser"


async def test_browser_is_tried_once_across_clients(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    for _ in range(2):
        await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_awaited_once()


async def test_browser_is_tried_once_by_concurrent_clients(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    refused = []
    others_refused = asyncio.Event()

    async def browser(*args, **kwargs):
        await asyncio.wait_for(others_refused.wait(), timeout=5)

    async def renew():
        await _refused_as_ended(_renewal_client(tmp_path))
        refused.append(True)
        if len(refused) == 2:
            others_refused.set()

    headless.side_effect = browser
    await asyncio.gather(*(renew() for _ in range(3)))

    headless.assert_awaited_once()


def _hang(reached):
    """A call that reports it was reached and then ends only by being cancelled."""

    async def call(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    return call


async def _cancel_when(reached, refresh):
    task = asyncio.create_task(refresh)
    await asyncio.wait_for(reached.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancelled_renewal_counts_as_a_lost_answer(tmp_path, headless):
    reached = asyncio.Event()
    session = _session(_unreachable(_hang(reached)))
    await _cancel_when(reached, _renewal_client(tmp_path).refresh_access_token(session))
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_awaited_once()


async def test_renewal_cancelled_during_the_browser_try_keeps_the_lost_answer(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    reached = asyncio.Event()
    headless.side_effect = _hang(reached)
    await _cancel_when(reached, _renewal_client(tmp_path).refresh_access_token(_session(_answer(400, ENDED))))

    headless.side_effect = None
    headless.return_value = {"access_token": "from-browser", "cookies": {"session": "new"}}
    client = _renewal_client(tmp_path)
    assert await client.refresh_access_token(_session(_answer(400, ENDED))) is True
    assert client.access_token == "from-browser"


async def test_lost_answer_outlives_a_ten_minute_retry_wait(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    marks = pysaka.client._UNSETTLED_REFRESHES
    for key in marks:
        marks[key] -= 900.0  # 15 minutes later: the wait, plus a late start
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_awaited_once()


async def test_client_that_cannot_use_the_browser_leaves_the_lost_answer_to_others(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    await _refused_as_ended(_renewal_client(None))
    headless.assert_not_awaited()
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_awaited_once()


async def test_refusal_of_another_kind_uses_up_the_lost_answer(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    with pytest.raises(RefreshFailedError):
        await _renewal_client(tmp_path).refresh_access_token(_session(_answer(401)))
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_awaited_once()  # by the 401, as always; not again


@pytest.mark.parametrize(
    "answer",
    [_answer(429), _unreachable(aiohttp.ClientConnectorError(MagicMock(), OSError(SECRET)))],
    ids=["rate_limited", "never_connected"],
)
async def test_request_the_service_did_not_process_is_not_a_lost_answer(tmp_path, headless, answer):
    with pytest.raises(ApiError):
        await _renewal_client(tmp_path).refresh_access_token(_session(answer))
    pysaka.client._REFRESH_BLOCKS.clear()  # as if the cooldown after the 429 had passed
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_not_awaited()


async def test_lost_answer_to_the_refresh_token_counts_for_the_cookies_sent_after_it(tmp_path, headless):
    credential = {"refresh_token": "rt", "cookies": {"session": "old"}}
    await _lose_the_answer(_renewal_client(tmp_path, **credential))
    await _refused_as_ended(_renewal_client(tmp_path, **credential))

    headless.assert_awaited_once()


@pytest.mark.parametrize(
    "other", [{"cookies": {"session": "another"}}, {"group": Group.NOGIZAKA46, "cookies": {"session": "old"}}]
)
async def test_lost_answer_does_not_count_for_another_credential_or_service(tmp_path, headless, other):
    await _lose_the_answer(_renewal_client(tmp_path))
    await _refused_as_ended(_renewal_client(tmp_path, **other))

    headless.assert_not_awaited()


async def test_lost_answer_is_forgotten_after_a_while(tmp_path, headless, monkeypatch):
    monkeypatch.setattr("pysaka.client.REFRESH_UNSETTLED_SECONDS", 0.0, raising=False)
    await _lose_the_answer(_renewal_client(tmp_path))
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_not_awaited()


async def test_successful_renewal_by_another_client_forgets_the_lost_answer(tmp_path, headless):
    await _lose_the_answer(_renewal_client(tmp_path))
    await _renewal_client(tmp_path).refresh_access_token(_session(_answer(200, {"access_token": "fresh"})))
    await _refused_as_ended(_renewal_client(tmp_path))

    headless.assert_not_awaited()


async def test_remembered_credential_is_neither_readable_nor_logged(tmp_path):
    with capture_logs() as logs:
        await _lose_the_answer(_renewal_client(tmp_path, cookies={"session": SECRET}))

    ((service, fingerprint),) = pysaka.client._UNSETTLED_REFRESHES
    assert service == "hinatazaka46" and SECRET not in fingerprint
    assert SECRET not in repr(logs) and fingerprint not in repr(logs)


@pytest.mark.parametrize("code", ["invalid_parameter", "other"])
async def test_body_of_a_400_is_not_logged(cookie_client, headless, code):
    body = {"code": code, "message": SECRET, "refresh_token": SECRET}
    with capture_logs() as logs, pytest.raises(AuthError):
        await cookie_client.refresh_access_token(_session(_answer(400, body)))

    assert SECRET not in repr(logs)
    (entry,) = [e for e in logs if e["event"] == "Cookie refresh returned 400"]
    assert entry["status"] == 400 and entry["body_length"] == len(str(body))


@pytest.mark.parametrize("call", ["fetch_json", "post_json", "delete_json"])
async def test_request_helpers_surface_the_passing_failure_after_a_401(client, headless, call):
    """delete_json must not turn it into False, nor fetch_json/post_json into None."""
    session = MagicMock()
    refresh_url = f"{client.api_base}/update_token"
    session.post = MagicMock(side_effect=lambda url, **kw: _answer(503) if url == refresh_url else _answer(401))
    session.get = MagicMock(return_value=_answer(401))
    session.delete = MagicMock(return_value=_answer(401))

    with pytest.raises(ApiError) as raised:
        await getattr(client, call)(session, "/messages/1/favorite")
    assert raised.value.status_code == 503


async def test_credential_store_error_text_is_not_logged(cookie_client):
    cookie_client.token_manager = MagicMock()
    cookie_client.token_manager.save_session.side_effect = OSError(SECRET)
    with capture_logs() as logs:
        assert await cookie_client.refresh_access_token(_session(_answer(200, {"access_token": "fresh"}))) is True

    assert SECRET not in repr(logs)
    (entry,) = [e for e in logs if e["event"] == "Failed to auto-save refreshed token"]
    assert entry["error_type"] == "OSError"


async def test_headless_refresh_error_text_is_not_logged(tmp_path, headless):
    headless.side_effect = Exception(f"--user-data-dir=C:\\Users\\{SECRET}\\auth_data")
    client = Client(Group.HINATAZAKA46, access_token="expired", auth_dir=tmp_path)

    with capture_logs() as logs, pytest.raises(RefreshFailedError):
        await client.refresh_access_token(MagicMock())

    assert SECRET not in repr(logs)
    assert any(e["event"] == "Headless refresh failed" and e["error_type"] == "Exception" for e in logs)
