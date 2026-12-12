"""Message endpoint tests."""

from unittest.mock import AsyncMock, patch

import pytest

from dccbot.app import IRCBotAPI
from dccbot.ircbot import IRCBot


@pytest.mark.asyncio
async def test_msg_success(api_client):
    """Test successful message request."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {}

    payload = {"server": "irc.example.com", "user": "testuser", "message": "Hello", "channel": "#test"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "ok"

    mock_bot.queue_send.assert_called_once()


@pytest.mark.asyncio
async def test_msg_missing_user(api_client):
    """Test message request with missing user."""
    client, mock_bot_manager = api_client

    payload = {"server": "irc.example.com", "message": "Hello"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 422


@pytest.mark.asyncio
async def test_msg_missing_message(api_client):
    """Test message request with missing message."""
    client, mock_bot_manager = api_client

    payload = {"server": "irc.example.com", "user": "testuser"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 422


@pytest.mark.asyncio
async def test_msg_with_xdcc_rewrite(api_client):
    """Test message request with XDCC send rewrite to ssend."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {"rewrite_to_ssend": ["#test"]}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {}

    payload = {
        "server": "irc.example.com",
        "user": "testbot",
        "message": "xdcc send #1",
        "channel": "#test",
    }
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200

    # Verify the message was rewritten
    call_args = mock_bot.queue_send.call_args[0][0]
    assert "xdcc ssend" in call_args["message"].lower()


@pytest.mark.asyncio
async def test_msg_with_xdcc_rewrite_ssend_map(api_client):
    """Test message request rewrites xdcc send when user is in ssend_map."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {"ssend_map": {"testbot": True}}

    payload = {
        "server": "irc.example.com",
        "user": "TestBot",
        "message": "xdcc send #1",
        "channel": "#test",
    }
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200

    # Verify the message was rewritten and user lowercased
    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["user"] == "testbot"
    assert "xdcc ssend" in call_args["message"].lower()


@pytest.mark.asyncio
async def test_msg_without_channel(api_client):
    """Test message request without channel sends with empty channels list."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot.server_config = {}
    mock_bot_manager.get_bot.return_value = mock_bot
    mock_bot_manager.config = {}

    payload = {"server": "irc.example.com", "user": "testuser", "message": "Hello"}
    resp = await client.post("/msg", json=payload)
    assert resp.status == 200

    call_args = mock_bot.queue_send.call_args[0][0]
    assert call_args["user"] == "testuser"
    assert call_args["channels"] == []
