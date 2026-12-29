"""The request helpers share one error contract: a failure raises, only a 404 is "nothing there"."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from structlog.testing import capture_logs

from pysaka import ApiError, AuthError, RateLimitedError, RefreshFailedError, SessionExpiredError

SECRET = "SECRET-秘密 🎉"
HELPERS = pytest.mark.parametrize("call", ["fetch_json", "post_json", "delete_json"])


def _answer(status, body=None, headers=None, json_error=None):
    resp = MagicMock()
    resp.status = status
    resp.headers = headers or {}
    resp.json = AsyncMock(return_value=body, side_effect=json_error)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _session(*answers):
    """Answers the requests in order, whatever their method."""
    session = MagicMock()
    session.get = session.post = session.delete = MagicMock(side_effect=list(answers))
    return session


@pytest.fixture(autouse=True)
def refresh(client):
    """Stands in for the token refresh, so no test here can start a real one."""
    client.refresh_access_token = AsyncMock(return_value=True)
    return client.refresh_access_token


@HELPERS
@pytest.mark.parametrize("status", [400, 403, 409, 302])
async def test_refused_request_raises_with_its_status(client, call, status):
    with capture_logs() as logs, pytest.raises(ApiError) as raised:
        await getattr(client, call)(_session(_answer(status)), "/messages/1/favorite")

    assert raised.value.status_code == status
    (entry,) = [e for e in logs if e["event"] == "API request refused"]
    assert entry["status"] == status and entry["log_level"] == "warning"


@HELPERS
async def test_401_that_outlives_the_refresh_raises_without_reporting_a_lost_sign_in(client, refresh, call):
    session = _session(_answer(401), _answer(401))
    with pytest.raises(ApiError) as raised:
        await getattr(client, call)(session, "/messages/1/favorite")

    assert raised.value.status_code == 401
    assert not isinstance(raised.value, AuthError)
    refresh.assert_awaited_once()
    assert session.get.call_count == 2


@HELPERS
async def test_401_without_a_new_token_is_not_sent_again(client, refresh, call):
    refresh.return_value = False
    session = _session(_answer(401))
    with pytest.raises(ApiError) as raised:
        await getattr(client, call)(session, "/messages/1/favorite")

    assert raised.value.status_code == 401
    assert session.get.call_count == 1


@HELPERS
@pytest.mark.parametrize("error", [SessionExpiredError("ended"), RefreshFailedError("refused")])
async def test_lost_sign_in_is_surfaced(client, refresh, call, error):
    refresh.side_effect = error
    with pytest.raises(type(error)):
        await getattr(client, call)(_session(_answer(401)), "/messages/1/favorite")


@HELPERS
@pytest.mark.parametrize("before", [[], [401]], ids=["first", "after_refresh"])
async def test_rate_limit_raises_with_the_wait(client, call, before):
    answers = [*(_answer(s) for s in before), _answer(429, headers={"Retry-After": "12"})]
    with pytest.raises(RateLimitedError) as raised:
        await getattr(client, call)(_session(*answers), "/messages/1/favorite")
    assert raised.value.retry_after == 12.0


@HELPERS
@pytest.mark.parametrize("before", [[], [401]], ids=["first", "after_refresh"])
async def test_server_error_raises_with_its_status(client, call, before):
    with pytest.raises(ApiError) as raised:
        await getattr(client, call)(_session(*(_answer(s) for s in [*before, 503])), "/messages/1/favorite")
    assert raised.value.status_code == 503


@HELPERS
@pytest.mark.parametrize("error", [asyncio.TimeoutError(SECRET), aiohttp.ClientError(SECRET), RuntimeError(SECRET)])
async def test_request_without_an_answer_raises_and_logs_the_type_only(client, call, error):
    session = MagicMock()
    session.get = session.post = session.delete = MagicMock(side_effect=error)
    with capture_logs() as logs, pytest.raises(ApiError) as raised:
        await getattr(client, call)(session, "/messages/1/favorite")

    assert raised.value.status_code is None
    assert SECRET not in str(raised.value) and SECRET not in repr(logs)
    (entry,) = [e for e in logs if e["log_level"] == "error"]
    assert entry["error_type"] == type(error).__name__


@pytest.mark.parametrize("call", ["fetch_json", "post_json"])
async def test_unreadable_body_raises(client, call):
    with pytest.raises(ApiError) as raised:
        await getattr(client, call)(_session(_answer(200, json_error=ValueError(SECRET))), "/account")
    assert SECRET not in str(raised.value)


UNPARSABLE = pytest.mark.parametrize(
    "error",
    [
        aiohttp.ContentTypeError(MagicMock(), (), status=200, message=SECRET),
        json.JSONDecodeError("bad", SECRET, 0),
        UnicodeDecodeError("utf-8", SECRET.encode("utf-8"), 0, 1, "bad"),
    ],
    ids=lambda error: type(error).__name__,
)


@UNPARSABLE
@pytest.mark.parametrize(("call", "status"), [("fetch_json", 200), ("post_json", 201)])
async def test_answer_that_cannot_be_parsed_raises_with_its_status(client, call, status, error):
    with capture_logs() as logs, pytest.raises(ApiError) as raised:
        await getattr(client, call)(_session(_answer(status, json_error=error)), "/account")

    assert raised.value.status_code == status
    # The parse error holds the body or the request headers, so it must not travel along.
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert SECRET not in str(raised.value) and SECRET not in repr(logs)
    (entry,) = [e for e in logs if e["log_level"] in ("warning", "error")]
    assert entry["event"] == "API answer unreadable" and entry["log_level"] == "warning"
    assert (entry["endpoint"], entry["status"], entry["error_type"]) == ("/account", status, type(error).__name__)


async def test_connection_error_has_no_status_and_keeps_its_cause(client):
    refused = aiohttp.ClientConnectionError(SECRET)
    lost = aiohttp.ClientPayloadError(SECRET)  # while the body of a 200 was read
    for answer, error in ((refused, refused), (_answer(200, json_error=lost), lost)):
        with pytest.raises(ApiError) as raised:
            await client.fetch_json(_session(answer), "/account")
        assert raised.value.status_code is None
        assert raised.value.__cause__ is error


@pytest.mark.parametrize("call", ["fetch_json", "post_json"])
async def test_empty_answer_is_not_mistaken_for_not_found(client, call):
    with pytest.raises(ApiError) as raised:
        await getattr(client, call)(_session(_answer(200, None)), "/account")
    assert raised.value.status_code == 200


async def test_post_accepts_created_and_no_content(client):
    assert await client.post_json(_session(_answer(201, {"id": 1})), "/messages/1/favorite") == {"id": 1}
    assert await client.post_json(_session(_answer(204)), "/messages/1/favorite") == {}
    assert await client.add_favorite(_session(_answer(204)), 1) is True


async def test_refused_timeline_with_a_cursor_is_not_nothing_new(client, refresh):
    with pytest.raises(ApiError) as raised:
        await client.get_messages(_session(_answer(403)), 43, since_ts="2026-01-01T00:00:00Z")
    assert raised.value.status_code == 403
    refresh.assert_not_awaited()


@pytest.mark.parametrize(("call", "expected"), [("fetch_json", None), ("post_json", None), ("delete_json", False)])
async def test_not_found_is_the_one_failure_that_returns(client, call, expected):
    assert await getattr(client, call)(_session(_answer(404)), "/messages/1/favorite") is expected


@pytest.mark.parametrize("answers", [[403], [401, 401], [404]])
async def test_refused_group_list_is_an_error_not_an_empty_list(client, answers):
    with pytest.raises(ApiError):
        await client.get_groups(_session(*(_answer(s) for s in answers)))


@pytest.mark.parametrize("body", [None, {}, {"message": SECRET}])
async def test_group_list_answer_that_is_no_list_is_an_error(client, body):
    with capture_logs() as logs, pytest.raises(ApiError) as raised:
        await client.get_groups(_session(_answer(200, body)))
    assert SECRET not in repr(logs) and SECRET not in str(raised.value)


async def test_account_without_groups_still_gets_an_empty_list(client):
    assert await client.get_groups(_session(_answer(200, []))) == []


async def test_member_list_is_empty_only_when_the_group_is_not_found(client):
    assert await client.get_members(_session(_answer(404)), 43) == []
    with pytest.raises(ApiError):
        await client.get_members(_session(_answer(403)), 43)


async def test_member_profile_the_server_does_not_show_is_none(client):
    """A room must not fail because one former member's profile is closed."""
    assert await client.get_member(_session(_answer(403)), 22) is None
    for answers in ([401, 401], [429], [500]):
        with pytest.raises(ApiError):
            await client.get_member(_session(*(_answer(s) for s in answers)), 22)


async def test_member_profile_with_an_empty_answer_is_none(client):
    assert await client.get_member(_session(_answer(200, None)), 22) is None


@UNPARSABLE
async def test_member_profile_that_cannot_be_parsed_is_none(client, error):
    assert await client.get_member(_session(_answer(200, json_error=error)), 22) is None


@pytest.mark.parametrize(
    ("answer", "status"),
    [(_answer(500), 500), (aiohttp.ClientConnectionError(SECRET), None), (asyncio.TimeoutError(), None)],
    ids=["server_error", "connection_error", "timeout"],
)
async def test_member_profile_that_could_not_be_asked_for_raises(client, answer, status):
    with pytest.raises(ApiError) as raised:
        await client.get_member(_session(answer), 22)
    assert raised.value.status_code == status


async def test_favorite_that_was_refused_raises(client):
    with pytest.raises(ApiError):
        await client.add_favorite(_session(_answer(403)), 1)
    with pytest.raises(ApiError):
        await client.remove_favorite(_session(_answer(403)), 1)
