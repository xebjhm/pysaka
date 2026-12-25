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


@pytest.fixture
def client():
    return Client(group=Group.HINATAZAKA46, access_token="test_token")
