from unittest.mock import AsyncMock, MagicMock

import pytest

from pysaka import Client, Group


@pytest.fixture
def mock_session():
    session = MagicMock()
    # Mock context manager
    session.get.return_value.__aenter__.return_value = AsyncMock()
    session.get.return_value.__aexit__.return_value = None
    session.post.return_value.__aenter__.return_value = AsyncMock()
    session.post.return_value.__aexit__.return_value = None
    return session


@pytest.fixture(autouse=True)
def no_refresh_cooldown_from_other_tests(monkeypatch):
    """The refresh cooldown after a 429 is process-wide; each test starts without one."""
    monkeypatch.setattr("pysaka.client._REFRESH_BLOCKS", {}, raising=False)


def stream_response(body: bytes, status: int = 200):
    """A media response whose ``body`` is read through ``content.iter_chunked``."""

    async def iter_chunked(size):
        for start in range(0, len(body), size):
            yield body[start : start + size]

    resp = MagicMock()
    resp.status = status
    resp.headers = {}
    resp.content.iter_chunked = iter_chunked
    return resp


@pytest.fixture
def client():
    return Client(group=Group.HINATAZAKA46, access_token="test_token")
