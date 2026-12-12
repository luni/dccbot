"""Join, part, and nick endpoint tests."""

from unittest.mock import AsyncMock, patch

import pytest

from dccbot.app import IRCBotAPI
from dccbot.ircbot import IRCBot


@pytest.mark.asyncio
async def test_join_success(api_client):
    """Test successful join request."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a valid join request
    payload = {"server": "irc.example.com", "channel": "#test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#test"]})


@pytest.mark.asyncio
async def test_join_adds_missing_channel_prefix(api_client):
    """Ensure join request auto-prefixes channels lacking #."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    payload = {"server": "irc.example.com", "channel": "test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200

    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#test"]})


@pytest.mark.asyncio
async def test_join_adds_missing_prefix_for_multiple_channels(api_client):
    """Ensure join request normalizes all provided channels."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    payload = {"server": "irc.example.com", "channels": ["TestOne", "#TestTwo"]}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200

    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#testone", "#testtwo"]})


@pytest.mark.asyncio
async def test_join_request_missing_channel_data(api_client):
    """Test join request with missing channel."""
    client, mock_bot_manager = api_client

    # Test a join request with a missing channel
    payload = {"server": "irc.example.com"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"channel": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_join_request_missing_server_data(api_client):
    """Test join request with missing server."""
    client, mock_bot_manager = api_client

    # Test a join request with a missing server
    payload = {"channel": "test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"server": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_join_request_invalid_server_data(api_client):
    """Test join request with invalid server."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to raise an exception for an invalid server
    mock_bot_manager.get_bot.side_effect = Exception("Server not found")

    # Test a join request with an invalid server
    payload = {"server": "invalid.server", "channel": "#test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "server not found" in data["message"].lower()

    # Verify the get_bot method was called
    mock_bot_manager.get_bot.assert_called_once_with("invalid.server")


@pytest.mark.asyncio
async def test_join_request_exception_during_bot_queue_command(api_client):
    """Test join request with exception during queue_command."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Mock the queue_command method to raise an exception
    mock_bot.queue_command.side_effect = Exception("Error queuing command")

    # Test a part request with an exception during bot queue command
    payload = {"server": "irc.example.com", "channel": "#test"}
    resp = await client.post("/join", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "error queuing command" in data["message"].lower()


@pytest.mark.asyncio
async def test_join_multiple_channels(api_client):
    """Test join request with multiple channels."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a join request with multiple channels
    payload = {"server": "irc.example.com", "channels": ["#test1", "#test2"]}
    resp = await client.post("/join", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({"command": "join", "channels": ["#test1", "#test2"]})


@pytest.mark.asyncio
async def test_part_success(api_client):
    """Test successful part request."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a valid part request
    payload = {"server": "irc.example.com", "channel": "#test", "reason": "test reason"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({
        "command": "part",
        "channels": ["#test"],
        "reason": "test reason",
    })


@pytest.mark.asyncio
async def test_part_adds_missing_channel_prefix(api_client):
    """Ensure part request auto-prefixes channels lacking #."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    payload = {"server": "irc.example.com", "channel": "TeSt", "reason": "bye"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 200

    mock_bot.queue_command.assert_called_once_with({
        "command": "part",
        "channels": ["#test"],
        "reason": "bye",
    })


@pytest.mark.asyncio
async def test_part_request_missing_channel_data(api_client):
    """Test part request with missing channel."""
    client, mock_bot_manager = api_client

    # Test a part request with missing channel data
    payload = {"server": "irc.example.com"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"channel": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_part_request_missing_server_data(api_client):
    """Test part request with missing server."""
    client, mock_bot_manager = api_client

    # Test a part request with missing server data
    payload = {"channel": "#test"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data == {"json": {"server": ["Missing data for required field."]}}

    # Ensure no commands were queued
    mock_bot_manager.get_bot.assert_not_called()


@pytest.mark.asyncio
async def test_part_request_invalid_server_data(api_client):
    """Test part request with invalid server."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to raise an exception for an invalid server
    mock_bot_manager.get_bot.side_effect = Exception("Server not found")

    # Test a part request with an invalid server
    payload = {"server": "invalid.server", "channel": "#test"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "server not found" in data["message"].lower()


@pytest.mark.asyncio
async def test_part_request_exception_during_bot_queue_command(api_client):
    """Test part request with exception during queue_command."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Mock the queue_command method to raise an exception
    mock_bot.queue_command.side_effect = Exception("Error queuing command")

    # Test a part request with an exception during bot queue command
    payload = {"server": "irc.example.com", "channel": "#test"}
    resp = await client.post("/part", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "error queuing command" in data["message"].lower()


@pytest.mark.asyncio
async def test_part_multiple_channels(api_client):
    """Test part request with multiple channels."""
    client, mock_bot_manager = api_client

    # Mock the get_bot method to return a mock IRCBot
    mock_bot = AsyncMock()
    mock_bot_manager.get_bot.return_value = mock_bot

    # Test a join request with multiple channels
    payload = {"server": "irc.example.com", "channels": ["#test1", "#test2"]}
    resp = await client.post("/part", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    # Verify the command was queued
    mock_bot.queue_command.assert_called_once_with({"command": "part", "channels": ["#test1", "#test2"], "reason": None})


@pytest.mark.asyncio
async def test_nick_success(api_client):
    """Test successful nick change request."""
    client, mock_bot_manager = api_client

    mock_bot = AsyncMock()
    mock_bot_manager.bots = {"irc.example.com": mock_bot}

    payload = {"server": "irc.example.com", "nick": "NewBot9"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 200
    data = await resp.json()
    assert data == {"status": "ok"}

    mock_bot.queue_command.assert_called_once_with({"command": "nick", "nick": "NewBot9"})


@pytest.mark.asyncio
async def test_nick_request_invalid_nick(api_client):
    """Test nick request with a malformed nickname."""
    client, _ = api_client

    payload = {"server": "irc.example.com", "nick": "bad nick"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 422
    data = await resp.json()
    assert data["status"] == "error"
    assert "invalid nickname" in data["message"].lower()


@pytest.mark.asyncio
async def test_nick_request_missing_nick(api_client):
    """Test nick request with missing nick field."""
    client, _ = api_client

    payload = {"server": "irc.example.com"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 422


@pytest.mark.asyncio
async def test_nick_request_unknown_server(api_client):
    """Test nick request on a server with no connected bot."""
    client, mock_bot_manager = api_client
    mock_bot_manager.bots = {}

    payload = {"server": "irc.example.com", "nick": "NewBot9"}
    resp = await client.post("/nick", json=payload)
    assert resp.status == 400
    data = await resp.json()
    assert data["status"] == "error"
    assert "not connected" in data["message"].lower()


def test_clean_channel_list_skips_empty_and_adds_prefix():
    """Test _clean_channel_list filters empty values and prefixes '#'."""
    assert IRCBotAPI._clean_channel_list(["test", "", "  ", "#Other"]) == ["#test", "#other"]
