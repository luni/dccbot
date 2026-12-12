"""HTTP authentication tests."""

from unittest.mock import AsyncMock, patch

import pytest

from dccbot.app import IRCBotAPI
from dccbot.ircbot import IRCBot


@pytest.mark.asyncio
async def test_info_requires_bearer_token_when_configured(aiohttp_client):
    """API info endpoint rejects missing and accepts valid bearer credentials."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {"http": {"auth_token": "secret-token"}}
    mock_bot_manager.bots = {}
    mock_bot_manager.transfers = {}
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    unauthenticated = await client.get("/info")
    assert unauthenticated.status == 401
    assert unauthenticated.headers["WWW-Authenticate"] == 'Bearer realm="dccbot"'

    wrong_token = await client.get("/info", headers={"Authorization": "Bearer wrong"})
    assert wrong_token.status == 401

    authenticated = await client.get("/info", headers={"Authorization": "Bearer secret-token"})
    assert authenticated.status == 200


@pytest.mark.asyncio
async def test_control_endpoint_requires_bearer_token_when_configured(aiohttp_client):
    """Control endpoints reject unauthenticated requests before queueing work."""
    mock_bot_manager = AsyncMock()
    mock_bot_manager.config = {"http": {"auth_token": "secret-token"}}
    mock_bot_manager.get_bot.return_value = AsyncMock()
    api = IRCBotAPI(config_file="config.json", bot_manager=mock_bot_manager)
    client = await aiohttp_client(api.app)

    response = await client.post("/join", json={"server": "irc.example.com", "channel": "#test"})
    assert response.status == 401
    mock_bot_manager.get_bot.assert_not_called()
