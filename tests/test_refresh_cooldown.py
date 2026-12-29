"""After HTTP 429 on a token refresh, the service is not asked again before the wait is over."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

import pysaka.client
from pysaka import Client, Group, RateLimitedError


@pytest.fixture(autouse=True)
def headless():
    """Stands in for the browser refresh in every test here, so none can start a real one."""
    with patch("pysaka.auth.BrowserAuth.refresh_token_headless", new=AsyncMock(return_value=None)) as mock:
        yield mock


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(pysaka.client, "time", SimpleNamespace(monotonic=lambda: now.value))
    monkeypatch.setattr("pysaka.client._UNSETTLED_REFRESHES", {})
    return now


def _session(status, retry_after=None, body=None):
    resp = MagicMock()
    resp.status = status
    resp.cookies = {}
    resp.headers = {} if retry_after is None else {"Retry-After": retry_after}
    resp.json = AsyncMock(return_value=body)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(return_value=cm)
    return session


def _fresh():
    return _session(200, body={"access_token": "fresh"})


def _client(tmp_path, group=Group.HINATAZAKA46):
    return Client(group, access_token="expired", cookies={"session": "s"}, auth_dir=tmp_path)


async def _rate_limited(client, session):
    with pytest.raises(RateLimitedError) as raised:
        await client.refresh_access_token(session)
    return raised.value.retry_after


@pytest.mark.parametrize(
    ("header", "wait"),
    [("30", 30.0), ("900", 900.0), ("86400", 900.0), (None, 60.0), ("soon", 60.0), ("-5", 60.0)],
)
async def test_no_refresh_is_sent_until_the_wait_is_over(tmp_path, headless, clock, header, wait):
    await _rate_limited(_client(tmp_path), _session(429, header))

    clock.value += wait - 1
    other = _fresh()
    with capture_logs() as logs:
        remaining = await _rate_limited(_client(tmp_path), other)  # any client of the service
    assert remaining == pytest.approx(1.0)
    other.post.assert_not_called()
    headless.assert_not_awaited()
    assert [e for e in logs if e["event"] == "Token refresh not sent: rate limited"]

    clock.value += 1
    assert await _client(tmp_path).refresh_access_token(_fresh()) is True


async def test_first_error_reports_what_the_server_said(tmp_path):
    assert await _rate_limited(_client(tmp_path), _session(429)) is None


async def test_retry_after_zero_allows_the_next_refresh_at_once(tmp_path):
    assert await _rate_limited(_client(tmp_path), _session(429, "0")) == 0.0
    assert await _client(tmp_path).refresh_access_token(_fresh()) is True


async def test_other_services_are_not_held_back(tmp_path):
    await _rate_limited(_client(tmp_path), _session(429, "30"))
    assert await _client(tmp_path, Group.NOGIZAKA46).refresh_access_token(_fresh()) is True


async def test_a_shorter_wait_does_not_shorten_the_running_one(clock):
    pysaka.client._block_refresh("svc", 300.0)
    pysaka.client._block_refresh("svc", 5.0)
    clock.value += 299
    with pytest.raises(RateLimitedError):
        pysaka.client._raise_if_refresh_blocked("svc")
    clock.value += 1
    pysaka.client._raise_if_refresh_blocked("svc")


async def test_caller_waiting_for_the_first_refresh_sends_none_of_its_own(tmp_path):
    client = _client(tmp_path)
    session = _session(429, "30")
    answer = session.post.return_value.__aenter__.return_value
    both_started = asyncio.Event()

    async def answer_late():
        await both_started.wait()
        return answer

    session.post.return_value.__aenter__ = AsyncMock(side_effect=answer_late)
    first = asyncio.create_task(client.refresh_access_token(session))
    second = asyncio.create_task(client.refresh_access_token(session))
    for _ in range(5):
        await asyncio.sleep(0)  # the first is waiting for its answer, the second for the lock
    both_started.set()

    results = await asyncio.gather(first, second, return_exceptions=True)
    assert [type(r) for r in results] == [RateLimitedError, RateLimitedError]
    session.post.assert_called_once()


async def test_request_that_needs_a_refresh_during_the_wait_is_rate_limited(tmp_path):
    await _rate_limited(_client(tmp_path), _session(429, "30"))
    unauthorized = _session(401)
    unauthorized.get = unauthorized.post
    with pytest.raises(RateLimitedError):
        await _client(tmp_path).fetch_json(unauthorized, "/groups")
    unauthorized.get.assert_called_once()  # the request itself; no refresh
