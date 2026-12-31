from unittest.mock import AsyncMock, MagicMock

import pytest

from pysaka import Client, Group
from pysaka.client import GROUP_CONFIG


def test_client_sends_the_web_headers():
    c = Client(group=Group.NOGIZAKA46)
    assert c.api_base == "https://api.message.nogizaka46.com/v2"
    assert c.headers["x-talk-app-platform"] == "web"
    assert c.headers["user-agent"].startswith("Mozilla/5.0")
    assert c.headers["origin"] == "https://message.nogizaka46.com"
    assert c.headers["referer"] == "https://message.nogizaka46.com/"
    assert c.headers["accept-language"] == "ja,en-US;q=0.9,en;q=0.8"
    assert c.headers["accept"] == "application/json"
    assert c.headers["content-type"] == "application/json"


def test_every_group_uses_its_web_host_only():
    for group, config in GROUP_CONFIG.items():
        assert "mobile_api_base" not in config, group
        assert Client(group=group).api_base == config["api_base"]


def test_client_has_no_platform_switch():
    with pytest.raises(TypeError):
        Client(group=Group.NOGIZAKA46, platform="android")  # type: ignore[call-arg]
    assert not hasattr(Client(group=Group.NOGIZAKA46), "platform")


def test_token_sets_bearer():
    c = Client(group=Group.NOGIZAKA46, access_token="TKN")
    assert c.headers["Authorization"] == "Bearer TKN"


def test_explicit_user_agent_overrides_the_default():
    c = Client(group=Group.NOGIZAKA46, user_agent="Custom/1.0")
    assert c.headers["user-agent"] == "Custom/1.0"


@pytest.mark.asyncio
async def test_get_news_sends_platform_web():
    session = MagicMock()
    mock_resp = AsyncMock()
    session.get.return_value.__aenter__.return_value = mock_resp
    session.get.return_value.__aexit__.return_value = None
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value={"announcements": [{"id": 1}]})

    c = Client(group=Group.NOGIZAKA46, access_token="TKN")
    result = await c.get_news(session)

    assert session.get.call_args[1]["params"]["platform"] == "web"
    assert result == [{"id": 1}]
